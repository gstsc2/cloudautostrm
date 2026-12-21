"""通知发送服务（含 F-071 渠道失败 3 次指数退避重试、可配置去重 TTL、夜间静默聚合队列与 F-042 事件模板渲染）。"""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.net_safety import mask_secrets, scrub_sensitive_text
from app.core.settings import get_settings
from app.services.notifications import legacy_notify
from app.services.notifications.display import display_label, display_message, display_summary
from app.services.notifications.settings import get_runtime_notification_config
from app.services.system_config_store import read_config_raw

logger = logging.getLogger(__name__)

NOTIFY_TEMPLATES_KEY = "notification_templates"

# v2.41.4: 早期版本默认精简模板签名 —— 若用户库中仍为原封不动的旧默认串，自动平滑升级到富文本默认模板（绝不覆盖用户手动修改过的模板）
_LEGACY_DEFAULT_SIGNATURES: dict[str, tuple[str, str]] = {
    "drama_saved": ("🎬 追剧更新通知", "{task_name} 新增转存 {count} 个文件"),
    "organize_done": ("📦 媒体整理完成", "{task_name} 成功 {applied} / 跳过 {skipped} / 冗余 {redundant}"),
    "task_done": ("🎬 追剧更新：{task_name}", "{task_name} 完成转存，新增 {count} 个文件"),
}

_LEGACY_V2414_TASK_DONE_BODY = (
    "{task_name} 新增转存 {count} 个文件"
    "{% if total_size %}（{total_size}）{% endif %}"
    "{% if save_path %}\n目录：{save_path}{% endif %}"
    "{% if reason %}\n{reason}{% endif %}"
)

DEFAULT_NOTIFY_TEMPLATES: dict[str, Any] = {
    "quiet_hours_enabled": False,
    "quiet_start": "23:00",
    "quiet_end": "07:00",
    "aggregate_window_s": 0,
    "daily_digest_enabled": True,
    "daily_digest_time": "21:30",
    "events": {
        **legacy_notify.PLAYBACK_RISK_TEMPLATES,
        "pt_download_started": {
            "enabled": True, "label": "PT 开始下载", "title": "📥 PT 开始下载：{task_name}", "body": "{reason}",
        },
        "pt_download_completed": {
            "enabled": True, "label": "PT 下载完成", "title": "✅ PT 下载完成：{task_name}", "body": "{reason}",
        },
        "pt_torrent_error": {
            "enabled": True, "label": "PT 下载异常", "title": "🚨 PT 红种/Tracker 异常：{task_name}", "body": "{reason}",
        },
        "pt_disk_space_low": {
            "enabled": True, "label": "PT 磁盘空间不足", "title": "⚠️ PT 下载磁盘空间预警", "body": "{reason}",
        },
        "drama_saved": {
            "enabled": True,
            "label": "追剧转存更新成功",
            "title": "🎬 {title_year}{% if season_episode %} {season_episode}{% endif %} 已转存更新",
            "body": (
                "{% if vote_average %}评分：{vote_average} · {% endif %}"
                "{% if media_type_label %}类型：{media_type_label}{% endif %}"
                "{% if category %} · 分类：{category}{% endif %}\n"
                "{% if storage_label %}网盘：{storage_label} · {% endif %}"
                "本次新增：{count} 个文件{% if total_size %}（{total_size}）{% endif %}\n"
                "{% if save_path %}目录：{save_path}\n{% endif %}"
                "{% if file_list_preview %}集目：{file_list_preview}{% endif %}"
            ),
        },
        "task_done": {
            "enabled": True,
            "label": "追剧任务完成汇总",
            "title": "{% if summary_title %}{summary_title}{% endif %}{% if task_title_fallback %}🎬 追剧更新：{task_name}{% endif %}",
            "body": (
                "{% if summary_body %}{summary_body}{% endif %}"
                "{% if task_body_fallback %}{task_name} 新增转存 {count} 个文件{% endif %}"
                "{% if total_size %}（{total_size}）{% endif %}"
                "{% if save_path %}\n目录：{save_path}{% endif %}"
                "{% if detail_reason %}\n{detail_reason}{% endif %}"
            ),
        },
        "task_partial": {"enabled": True, "label": "追剧任务部分完成/异常", "title": "⚠️ 追剧任务异常：{task_name}", "body": "{task_name} 状态 {status}：{reason}"},
        "organize_done": {
            "enabled": True,
            "label": "媒体整理入库成功",
            "title": "📦 {title_year}{% if season_episode %} {season_episode}{% endif %} 已整理入库",
            "body": (
                "{% if vote_average %}评分：{vote_average} · {% endif %}"
                "{% if media_type_label %}类型：{media_type_label}{% endif %}"
                "{% if category %} · 分类：{category}{% endif %}"
                "{% if quality %} · 画质：{quality}{% endif %}\n"
                "{% if storage_label %}存储：{storage_label} · {% endif %}"
                "共 {applied} 个文件{% if total_size %}（{total_size}）{% endif %}"
                "{% if skipped %} · 跳过 {skipped}{% endif %}"
                "{% if redundant %} · 冗余 {redundant}{% endif %}\n"
                "{% if works_summary %}明细：{works_summary}\n{% endif %}"
                "{% if post_summary %}后处理：\n{post_summary}\n{% endif %}"
                "{% if err_msg %}以下文件需处理：{err_msg}{% endif %}"
            ),
        },
        "organize_failed": {"enabled": True, "label": "监控整理失败", "title": "❌ 媒体整理失败：{task_name}", "body": "{task_name} 整理失败：{reason}"},
        "organize_needs_confirm": {
            "enabled": True,
            "label": "监控整理待人工确认",
            "title": "⚠️ {task_name} 有 {count} 个文件待人工确认",
            "body": (
                "{% if storage_label %}存储：{storage_label} · {% endif %}"
                "本次无自动入库文件，有 {count} 个文件需人工确认\n"
                "{% if err_msg %}待确认文件：{err_msg}\n{% endif %}"
                "请前往「整理记录 → 待确认 → 去校对确认」处理"
            ),
        },
        "sub_added": {
            "enabled": True,
            "label": "新增追剧/订阅",
            "title": "📌 {title_year}{% if season_fmt %} {season_fmt}{% endif %} 已加入追更",
            "body": (
                "{% if vote_average %}评分：{vote_average} · {% endif %}"
                "{% if media_type_label %}类型：{media_type_label}{% endif %}"
                "{% if storage_label %} · 网盘：{storage_label}{% endif %}"
                "{% if save_path %}\n目录：{save_path}{% endif %}"
            ),
        },
        "sub_completed": {
            "enabled": True,
            "label": "追剧/订阅完结",
            "title": "✅ {title_year}{% if season_fmt %} {season_fmt}{% endif %} 已完结",
            "body": (
                "{% if vote_average %}评分：{vote_average}{% endif %}"
                "{% if total_episodes %} · 共转存 {total_episodes} 集{% endif %}"
                "{% if username %} · 来自用户：{username}{% endif %}\n"
                "{% if actors %}演员：{actors}\n{% endif %}"
                "{% if overview %}简介：{overview}{% endif %}"
            ),
        },
        "library_health_weekly": {"enabled": True, "label": "媒体库健康周报", "title": "📊 {task_name}", "body": "{reason}"},
        "daily_subscription_digest": {"enabled": True, "label": "每日订阅与入库日报", "title": "{task_name}", "body": "{reason}"},
        "reconcile_partial": {"enabled": True, "label": "三方对账异常", "title": "⚠️ 三方对账异常", "body": "{reason}"},
        "strm_broken": {"enabled": True, "label": "STRM 死链巡检告警", "title": "🔗 STRM 巡检发现坏链", "body": "巡检 {checked} 个文件，发现 {broken} 个异常链接"},
        "account_offline": {"enabled": True, "label": "网盘账号失效", "title": "🔑 网盘凭据异常", "body": "账号 {account_name} 探测失败，请及时重新扫码"},
        "backup_failed": {"enabled": True, "label": "自动备份失败", "title": "⚠️ 自动备份失败", "body": "{reason}"},
        "edge_node_offline": {"enabled": True, "label": "边缘网关节点离线/恢复", "title": "{task_name}", "body": "{reason}"},
        "edge_webhook_failed": {"enabled": True, "label": "边缘网关 Webhook 连续失败", "title": "{task_name}", "body": "{reason}"},
    },
}

_DEDUP_LOCK = threading.Lock()
_RECENT_EVENTS: dict[str, float] = {}
_DEFAULT_DEDUP_TTL_SECONDS = 120.0
_RETRY_BACKOFF_SECONDS = (0.4, 1.2)  # 首次 + 2 次重试 = 共 3 次尝试

# F-071: 静默期暂存内存队列（零迁移，最多 50 条）
_PENDING_LOCK = threading.Lock()
_PENDING: list[dict[str, Any]] = []
_HAS_QUIET_PENDING = False
_MAX_PENDING_ITEMS = 50


def clear_notify_dedup_cache() -> None:
    with _DEDUP_LOCK:
        _RECENT_EVENTS.clear()


def clear_pending_notifications() -> None:
    global _HAS_QUIET_PENDING
    with _PENDING_LOCK:
        _PENDING.clear()
        _HAS_QUIET_PENDING = False


def has_quiet_pending_notifications() -> bool:
    with _PENDING_LOCK:
        return bool(_HAS_QUIET_PENDING and _PENDING)


def get_pending_notifications_count() -> int:
    with _PENDING_LOCK:
        return len(_PENDING)


def _get_dedup_ttl_seconds() -> float:
    try:
        raw = getattr(get_settings(), "notify_dedup_ttl_s", _DEFAULT_DEDUP_TTL_SECONDS)
        val = float(raw)
        return max(0.0, val)
    except (TypeError, ValueError):
        return _DEFAULT_DEDUP_TTL_SECONDS


def load_notify_templates(db: Session) -> dict[str, Any]:
    """F-042: 读取 SystemConfig(notification_templates) 并与默认事件矩阵合并。"""
    merged = json.loads(json.dumps(DEFAULT_NOTIFY_TEMPLATES, ensure_ascii=False))
    try:
        saved = read_config_raw(db, NOTIFY_TEMPLATES_KEY)
    except Exception as exc:
        logger.debug("读取 notification_templates 配置失败，回退默认模板: %s", exc)
        saved = None
    if isinstance(saved, dict):
        try:
            for k in (
                "quiet_hours_enabled",
                "quiet_start",
                "quiet_end",
                "aggregate_window_s",
                "daily_digest_enabled",
                "daily_digest_time",
            ):
                if k in saved:
                    merged[k] = saved[k]
            if isinstance(saved.get("events"), dict):
                events = dict(merged["events"])
                for ek, ev in saved["events"].items():
                    if isinstance(ev, dict):
                        default_ev = events.get(ek) or {}
                        legacy_sig = _LEGACY_DEFAULT_SIGNATURES.get(ek)
                        if (
                            (
                                legacy_sig is not None
                                and str(ev.get("title") or "").strip() == legacy_sig[0]
                                and str(ev.get("body") or "").strip() == legacy_sig[1]
                            )
                            or (
                                ek == "task_done"
                                and str(ev.get("title") or "").strip() == "🎬 追剧更新：{task_name}"
                                and str(ev.get("body") or "").strip() == _LEGACY_V2414_TASK_DONE_BODY
                            )
                        ):
                            # 存量库中仍是未改过的旧版精简默认模板：平滑升级到新版富文本模板（保留用户开关状态）
                            upgraded = dict(default_ev)
                            if "enabled" in ev:
                                upgraded["enabled"] = bool(ev.get("enabled"))
                            events[ek] = upgraded
                        else:
                            events[ek] = {**default_ev, **ev}
                merged["events"] = events
        except Exception as exc:
            logger.debug("解析通知模板配置失败，回退默认配置: %s", exc)
    return merged


def _build_render_ctx(ctx: dict[str, Any] | None, *, default_title: str = "", default_content: str = "") -> dict[str, Any]:
    raw = dict(ctx or {})
    now_str = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    task_name = str(raw.get("task_name") or raw.get("workflow_name") or raw.get("name") or default_title or "")
    reason = str(raw.get("reason") or raw.get("error") or raw.get("message") or default_content or "")
    account = str(raw.get("account") or raw.get("account_name") or "")
    summary_title = str(raw.get("summary_title") or "")
    summary_body = display_message(raw.get("summary_body")) if raw.get("summary_body") else ""
    safe: dict[str, Any] = {
        "task_name": task_name,
        "summary_title": summary_title,
        "task_title_fallback": "" if summary_title else "1",
        "summary_body": summary_body,
        "task_body_fallback": "" if summary_body else "1",
        "detail_reason": "" if summary_body else display_message(reason),
        "workflow_name": str(raw.get("workflow_name") or task_name),
        "title_year": str(raw.get("title_year") or task_name),
        "season_episode": str(raw.get("season_episode") or ""),
        "season_fmt": str(raw.get("season_fmt") or ""),
        "vote_average": str(raw.get("vote_average") or ""),
        "media_type_label": str(raw.get("media_type_label") or raw.get("type") or ""),
        "type": str(raw.get("type") or raw.get("media_type_label") or ""),
        "category": str(raw.get("category") or ""),
        "quality": str(raw.get("quality") or raw.get("resource_term") or ""),
        "resource_term": str(raw.get("resource_term") or raw.get("quality") or ""),
        "file_count": raw.get("file_count", raw.get("applied", raw.get("count", 0))),
        "total_size": str(raw.get("total_size") or ""),
        "storage_label": str(raw.get("storage_label") or account),
        "save_path": str(raw.get("save_path") or ""),
        "works_summary": str(raw.get("works_summary") or ""),
        "file_list_preview": str(raw.get("file_list_preview") or ""),
        "post_summary": display_message(raw.get("post_summary")),
        "err_msg": str(raw.get("err_msg") or ""),
        "actors": str(raw.get("actors") or ""),
        "overview": str(raw.get("overview") or ""),
        "total_episodes": raw.get("total_episodes", ""),
        "username": str(raw.get("username") or ""),
        "episode": str(raw.get("episode") or ""),
        "count": raw.get("count", 0),
        "status": display_label(raw.get("status")),
        "reason": display_message(reason),
        "error": display_message(raw.get("error") or reason),
        "time": str(raw.get("time") or now_str),
        "account": account,
        "account_name": str(raw.get("account_name") or account),
        "applied": raw.get("applied", 0),
        "skipped": raw.get("skipped", 0),
        "redundant": raw.get("redundant", 0),
        "checked": raw.get("checked", 0),
        "broken": raw.get("broken", 0),
    }
    for k, v in raw.items():
        if k not in safe and v is not None:
            safe[k] = v
    for key in ("mode", "stage", "skipped"):
        if isinstance(safe.get(key), str):
            safe[key] = display_label(safe[key])
    if isinstance(safe["skipped"], bool):
        safe["skipped"] = "已跳过" if safe["skipped"] else ""
    for key in ("message", "summary"):
        if isinstance(safe.get(key), str):
            safe[key] = display_message(safe[key])
    return safe


KNOWN_NOTIFY_TEMPLATE_VARS: frozenset[str] = frozenset(
    {
        "task_name",
        "summary_title",
        "task_title_fallback",
        "summary_body",
        "task_body_fallback",
        "detail_reason",
        "workflow_name",
        "title_year",
        "season_episode",
        "season_fmt",
        "vote_average",
        "media_type_label",
        "type",
        "category",
        "quality",
        "resource_term",
        "file_count",
        "total_size",
        "storage_label",
        "save_path",
        "works_summary",
        "file_list_preview",
        "post_summary",
        "err_msg",
        "actors",
        "overview",
        "total_episodes",
        "username",
        "episode",
        "count",
        "status",
        "reason",
        "error",
        "time",
        "account",
        "account_name",
        "applied",
        "skipped",
        "redundant",
        "checked",
        "broken",
        "message",
        "summary",
        "drive_type",
        "freeze_seconds",
        "failure_rate_pct",
        "sample_total",
        "failed_count",
        "action_advice",
        "node_name",
        "name",
    }
)

_IF_BLOCK_RE = re.compile(r"\{%\s*if\s+([A-Za-z_][A-Za-z0-9_]*)\s*%\}(.*?)\{%\s*endif\s*%\}", re.S)
_MUSTACHE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _is_truthy_tpl_val(val: Any) -> bool:
    if val is None or val is False:
        return False
    if isinstance(val, (int, float)):
        return val != 0
    return bool(str(val).strip())


def _eval_conditional_blocks(text: str, safe_ctx: dict[str, Any]) -> str:
    """安全沙盒化解析轻量 `{% if var %}...{% endif %}` 与 `{{ var }}`（无 eval / 零 SSTI 风险）。"""
    out = text
    # 最多展开 4 层，防异常嵌套
    for _ in range(4):
        nxt = _IF_BLOCK_RE.sub(
            lambda m: m.group(2) if _is_truthy_tpl_val(safe_ctx.get(m.group(1))) else "",
            out,
        )
        if nxt == out:
            break
        out = nxt
    # 把 {{ var }} 规范成 {var} 统一走白名单校验与渲染
    out = _MUSTACHE_VAR_RE.sub(r"{\1}", out)
    return out


_SIMPLE_VAR_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ANY_BRACE_EXPR_RE = re.compile(r"\{([^{}]*)\}")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def find_unknown_template_vars(tpl: str, *, allowed_vars: frozenset[str] | set[str] | None = None) -> list[str]:
    """F-093 / v2.41.0: 严格校验通知模板占位符（仅允许纯标识符 {var} / {{ var }} / {% if var %}，拒绝属性遍历与格式化注入）。"""
    text = str(tpl or "")
    if not text:
        return []
    allowed = allowed_vars if allowed_vars is not None else KNOWN_NOTIFY_TEMPLATE_VARS
    unknown: list[str] = []
    # 1. 检查 {% if var %} 条件变量名
    for m in _IF_BLOCK_RE.finditer(text):
        v = m.group(1).strip()
        if v and v not in allowed and v not in unknown:
            unknown.append(v)
    # 2. 剥离 {% if ... %} / {% endif %} 并转换 {{ var }} → {var}
    normalized = _IF_BLOCK_RE.sub(lambda m: m.group(2), text)
    normalized = _MUSTACHE_VAR_RE.sub(r"{\1}", normalized)
    # 3. 逐一检查所有 {...} 表达式：拒绝含 `.` / `[` / `!` / `:` 等格式化语法及未登记变量
    for m in _ANY_BRACE_EXPR_RE.finditer(normalized):
        raw_expr = m.group(1).strip()
        if not raw_expr:
            if "{}" not in unknown:
                unknown.append("{}")
            continue
        if (
            any(ch in raw_expr for ch in (".", "[", "]", "!", ":"))
            or not _SAFE_IDENT_RE.match(raw_expr)
        ):
            if raw_expr not in unknown:
                unknown.append(raw_expr)
            continue
        if raw_expr not in allowed and raw_expr not in unknown:
            unknown.append(raw_expr)
    return unknown


def _safe_render_template(tpl: str, safe_ctx: dict[str, Any]) -> str:
    """纯字面量正则替换渲染（彻底废除 str.format，杜绝属性遍历与超宽填充内存 DoS）。"""
    text = str(tpl or "")
    if not text:
        return ""
    unknown = find_unknown_template_vars(text, allowed_vars=set(safe_ctx.keys()) | set(KNOWN_NOTIFY_TEMPLATE_VARS))
    if unknown:
        logger.warning("F-093 通知模板包含非法或未知变量 %s，已触发回退防原样输出 tpl=%r", unknown, text[:120])
        return ""
    try:
        expanded = _eval_conditional_blocks(text, safe_ctx)
        rendered = _SIMPLE_VAR_RE.sub(
            lambda m: "" if safe_ctx.get(m.group(1)) is None else str(safe_ctx.get(m.group(1), "")),
            expanded,
        )
        # 清理条件块折叠后留下的多余空行或首尾孤立分隔符（保留行首无缩进的「· 」列表项前缀）
        cleaned_lines: list[str] = []
        for raw_line in rendered.splitlines():
            if raw_line.startswith("· "):
                item = "· " + raw_line[2:].strip(" ·\t")
                if item != "· ":
                    cleaned_lines.append(item)
            else:
                item = raw_line.strip(" ·\t")
                if item:
                    cleaned_lines.append(item)
        return "\n".join(cleaned_lines)
    except Exception as exc:
        logger.warning("F-093 通知模板变量渲染失败，回退默认文本 tpl=%r err=%s", text[:120], exc)
        return ""


def render_event_message(
    db: Session,
    event_key: str,
    ctx: dict[str, Any] | None = None,
    *,
    default_title: str = "",
    default_content: str = "",
    ignore_disabled: bool = False,
    templates: dict[str, Any] | None = None,
) -> tuple[str, str] | None:
    """F-042 / F-093: 按保存的事件模板渲染 (title, content)。
    - 事件被禁用且 ignore_disabled=False 时返回 None；
    - 未配置该事件时回退调用方传入的 (default_title, default_content)；
    - 渲染遇未知变量或格式错误时记 debug 并回退 (default_title, default_content)，绝不把原始 {xxx} 发出。
    """
    key = str(event_key or "").strip()
    default_content = display_summary(default_content)
    if not key:
        return (default_title, default_content)
    tpl_cfg = templates if isinstance(templates, dict) else load_notify_templates(db)
    events = tpl_cfg.get("events") if isinstance(tpl_cfg.get("events"), dict) else {}
    ev = events.get(key)
    if not isinstance(ev, dict):
        return (default_title, default_content)
    if not ignore_disabled and ev.get("enabled") is False:
        return None
    safe_ctx = _build_render_ctx(ctx, default_title=default_title, default_content=default_content)
    raw_title = str(ev.get("title") or "").strip()
    raw_body = str(ev.get("body") or "").strip()
    rendered_title = (_safe_render_template(raw_title, safe_ctx) or "").strip() if raw_title else ""
    rendered_body = (_safe_render_template(raw_body, safe_ctx) or "").strip() if raw_body else ""
    # 避免当账号名已包含网盘名（如 `123 网盘`）时拼出重复的 `123 网盘 · 123 网盘`
    dt_label = str(safe_ctx.get("drive_type") or "").strip()
    acct_label = str(safe_ctx.get("account_name") or "").strip()
    if dt_label and acct_label and (
        f"{dt_label} 网盘".lower() in acct_label.lower()
        or f"{dt_label}网盘".lower() in acct_label.lower()
    ):
        dup_prefix = f"{dt_label} 网盘 · {acct_label}"
        rendered_body = rendered_body.replace(dup_prefix, acct_label)
        rendered_title = rendered_title.replace(dup_prefix, acct_label)
    return (rendered_title or default_title, rendered_body or default_content)


def _get_channel_enabled_map(config: dict[str, Any]) -> dict[str, bool]:
    raw = (config or {}).get("__channel_enabled")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, bool] = {}
    for key, value in raw.items():
        if isinstance(key, str):
            result[key] = bool(value)
    return result


def _is_in_quiet_hours(
    config: dict[str, Any],
    now_dt: datetime | None = None,
    *,
    templates: dict[str, Any] | None = None,
) -> bool:
    start_s = "23:00"
    end_s = "07:00"
    enabled = False
    if isinstance(templates, dict) and "quiet_hours_enabled" in templates:
        enabled = bool(templates.get("quiet_hours_enabled"))
        start_s = str(templates.get("quiet_start") or "23:00").strip()
        end_s = str(templates.get("quiet_end") or "07:00").strip()
    else:
        tpl = (config or {}).get("__templates")
        if isinstance(tpl, dict):
            qh = tpl.get("quiet_hours")
            if isinstance(qh, dict):
                enabled = bool(qh.get("enabled"))
                start_s = str(qh.get("start") or "23:00").strip()
                end_s = str(qh.get("end") or "07:00").strip()
    if not enabled:
        return False
    try:
        sh, sm = [int(x) for x in start_s.split(":", 1)]
        eh, em = [int(x) for x in end_s.split(":", 1)]
    except (ValueError, TypeError) as exc:
        logger.debug("静默时段解析失败 start=%r end=%r err=%s", start_s, end_s, exc)
        return False
    cur = now_dt or datetime.now(ZoneInfo("Asia/Shanghai"))
    cur_m = cur.hour * 60 + cur.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def _should_dedup(
    title: str, content: str, *, targets: list[str] | None = None, ttl_seconds: float | None = None,
) -> bool:
    ttl = _get_dedup_ttl_seconds() if ttl_seconds is None else float(ttl_seconds)
    if ttl <= 0:
        return False
    key = json.dumps((targets, title, content), ensure_ascii=False)
    digest = hashlib.sha256(key.encode("utf-8", errors="ignore")).hexdigest()
    now = time.monotonic()
    with _DEDUP_LOCK:
        expired = [k for k, ts in _RECENT_EVENTS.items() if now - ts >= ttl]
        for k in expired:
            _RECENT_EVENTS.pop(k, None)
        last = _RECENT_EVENTS.get(digest)
        if last is not None and (now - last) < ttl:
            return True
        _RECENT_EVENTS[digest] = now
    return False


def _send_with_retry(
    title: str,
    content: str,
    *,
    merged: dict[str, Any],
    channels: list[str] | None,
    max_attempts: int = 3,
) -> list[dict[str, Any]]:
    """F-071: 仅对失败渠道做最多 3 次退避重试，已成功渠道不重复发送。"""
    results = legacy_notify.send(title, content, ignore_default_config=True, channels=channels, **merged)
    if not isinstance(results, list) or not results or max_attempts <= 1:
        return results if isinstance(results, list) else []

    by_channel: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, r in enumerate(results):
        if not isinstance(r, dict):
            continue
        ch = str(r.get("channel") or f"ch_{idx}")
        by_channel[ch] = dict(r)
        order.append(ch)

    for attempt in range(1, max_attempts):
        failed_channels = [ch for ch in order if not bool(by_channel[ch].get("ok"))]
        if not failed_channels:
            break
        wait_s = _RETRY_BACKOFF_SECONDS[min(attempt - 1, len(_RETRY_BACKOFF_SECONDS) - 1)]
        time.sleep(wait_s)
        retry_res = legacy_notify.send(title, content, ignore_default_config=True, channels=failed_channels, **merged)
        for r in retry_res or []:
            if not isinstance(r, dict):
                continue
            ch = str(r.get("channel") or "")
            if ch in by_channel:
                updated = dict(r)
                updated["attempts"] = attempt + 1
                by_channel[ch] = updated

    return [by_channel[ch] for ch in order]


def _mask_notify_urls(text: str) -> str:
    """R2-105 / v2.38.0: 脱敏通知错误中的内网 host、路径令牌（如 /bot<token>/、webhook key）与查询参数凭据。"""

    def _mask_path(path: str) -> str:
        if not path:
            return ""
        # 掩码 /bot<id>:<token>/... 以及 webhook/hook/send 后的密钥段和长随机令牌段
        masked = re.sub(r"/bot[^/\s]+", "/bot***", path, flags=re.I)
        masked = re.sub(r"(/(?:hook|webhook|send|key|token|notify)/)[^/\s]+", r"\1***", masked, flags=re.I)
        masked = re.sub(r"/[A-Za-z0-9_-]{24,}", "/***", masked)
        return masked

    def _repl(m: re.Match[str]) -> str:
        raw = m.group(0)
        try:
            p = urlparse(raw)
            port_part = f":{p.port}" if p.port else ""
            path_part = _mask_path(p.path or "")
            query_part = "?***" if p.query else ""
            return f"{p.scheme}://***{port_part}{path_part}{query_part}"
        except Exception:
            return "***"

    masked = re.sub(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>)\]]+", _repl, text)
    masked = re.sub(r"host=['\"][^'\"]+['\"]", "host='***'", masked)
    return mask_secrets(masked)


def _humanize_notify_error(raw_error: str | None) -> tuple[str | None, str | None]:
    """R2-105: 将通知底层 requests/网络异常转为中文人话并脱敏，原始调试串放 detail_debug。"""
    if not raw_error:
        return None, None
    raw = str(raw_error).strip()
    if not raw:
        return None, None
    masked_debug = _mask_notify_urls(raw)[:500]
    low = raw.lower()
    if "connection refused" in low or "failed to establish a new connection" in low:
        return "目标地址拒绝连接（服务未启动或端口不对）", masked_debug
    if "timed out" in low or "timeout" in low:
        return "连接目标通知服务超时", masked_debug
    if "name or service not known" in low or "getaddrinfo failed" in low or "temporary failure in name resolution" in low:
        return "目标通知服务域名无法解析", masked_debug
    if "ssl" in low or "certificate" in low:
        return "TLS/SSL 证书校验失败", masked_debug
    if "401" in low or "403" in low:
        return "通知服务鉴权失败（401/403，请检查 Token 或密钥）", masked_debug
    if "404" in low:
        return "通知接口路径不存在（HTTP 404）", masked_debug
    if "502" in low or "503" in low or "504" in low:
        return "通知服务上游不可用（HTTP 5xx）", masked_debug
    return _mask_notify_urls(raw)[:200], masked_debug


def send_test(
    title: str,
    content: str,
    *,
    config: dict[str, Any],
    channels: list[str] | None = None,
) -> list[dict[str, Any]]:
    merged = dict(legacy_notify.DEFAULT_PUSH_CONFIG)
    merged.update(config or {})
    results = _send_with_retry(title, content, merged=merged, channels=channels, max_attempts=2)
    sanitized: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        if not row.get("ok") and row.get("error"):
            human_err, dbg = _humanize_notify_error(str(row.get("error")))
            row["error"] = human_err
            if dbg:
                row["detail_debug"] = dbg
        sanitized.append(row)
    return sanitized


def _webpush_enabled(config: dict[str, Any]) -> bool:
    enabled = {legacy_notify.normalize_channel_id(k): v for k, v in _get_channel_enabled_map(config).items()}
    return enabled.get("webpush", True)


def _enabled_targets(config: dict[str, Any]) -> list[str]:
    targets = legacy_notify.list_enabled_channel_ids(config)
    if _webpush_enabled(config):
        targets.append("webpush")
    return targets


def _routed_channels(
    config: dict[str, Any], category: str, channels: list[str] | None,
) -> list[str] | None:
    if channels is None and not config.get("__channel_event_routes"):
        return None
    requested = None if channels is None else {legacy_notify.normalize_channel_id(c) for c in channels}
    return [
        cid for cid in _enabled_targets(config)
        if (requested is None or cid in requested) and legacy_notify.channel_accepts_category(config, cid, category)
    ]


def _worker_webpush(db: Session, title: str, content: str, url: str) -> dict[str, Any]:
    """Release the dedicated worker connection before contacting any browser endpoint."""
    from sqlalchemy import select, update
    from app.models.push_subscription import PushSubscription
    from app.services import webpush

    targets = db.execute(select(PushSubscription.id, PushSubscription.endpoint, PushSubscription.p256dh,
                                PushSubscription.auth).where(PushSubscription.enabled.is_(True))).all()
    vapid = webpush.get_or_create_vapid_config(db) if targets else {}
    db.commit()
    payload = json.dumps(dict(title=title[:120], body=content[:400], url=url or "/",
                              icon="/icon-192x192.png", tag="cloudautostrm-push"), ensure_ascii=False)
    results = []
    for sub in targets:
        info = dict(endpoint=sub.endpoint, keys=dict(p256dh=sub.p256dh, auth=sub.auth))
        try:
            webpush._call_pywebpush(subscription_info=info, data_json=payload,
                                    vapid_private_key=vapid["private_key_pem"], vapid_claims={"sub": vapid["subject"]})
            results.append((sub, True, False))
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            logger.debug("Web Push failed for subscription %s (%s)", sub.id, type(exc).__name__)
            results.append((sub, False, status in (404, 410)))
    for sub, ok, expired in results:
        values = dict(last_ok_at=datetime.now(ZoneInfo("UTC")), fail_count=0) if ok else dict(fail_count=PushSubscription.fail_count + 1)
        if expired:
            values["enabled"] = False
        db.execute(update(PushSubscription).where(PushSubscription.id == sub.id,
                   PushSubscription.endpoint == sub.endpoint, PushSubscription.auth == sub.auth).values(**values))
    sent = sum(ok for _, ok, _ in results)
    return dict(channel="webpush", ok=bool(sent or not targets), total=len(targets), sent=sent,
                failed=len(targets) - sent, disabled=sum(expired for _, _, expired in results))


def _deliver(
    db: Session, title: str, content: str, merged: dict[str, Any], targets: list[str] | None,
    *, explicit: bool = False, url: str = "/",
) -> list[dict[str, Any]]:
    # Only a dedicated notification worker owns its transaction. Never commit a caller's business session.
    if db.info.get("notification_worker"):
        db.commit()
    # legacy_notify.send 将空列表视为广播，过滤后没有目标时必须跳过调用。
    legacy = None if targets is None else [cid for cid in targets if cid != "webpush"]
    results = []
    if legacy is None or legacy:
        results = _send_with_retry(title, content, merged=merged, channels=legacy, max_attempts=3)
    want_webpush = _webpush_enabled(merged) if targets is None else "webpush" in targets
    if want_webpush:
        try:
            from app.services import webpush

            send_push = _worker_webpush if db.info.get("notification_worker") else webpush.send_webpush_to_all
            wp_res = send_push(db, title, content, url=url)
            if explicit or int(wp_res.get("total") or 0) > 0:
                results.append(wp_res)
        except Exception as wp_exc:
            error = mask_secrets(scrub_sensitive_text(str(wp_exc), max_len=160))
            logger.warning("Web Push 通知发送异常: %s", error)
            results.append({"channel": "webpush", "ok": False, "error": error})
    return results


def _enqueue_pending_notification(
    *, title: str, content: str, event_key: str | None, at: datetime,
    category: str | None = None, channels: list[str] | None = None,
) -> None:
    global _HAS_QUIET_PENDING
    with _PENDING_LOCK:
        if len(_PENDING) >= _MAX_PENDING_ITEMS:
            dropped = _PENDING.pop(0)
            logger.debug("静默期聚合队列已满（%d 条），丢弃最旧通知：%s", _MAX_PENDING_ITEMS, str(dropped.get("title") or "")[:60])
        _PENDING.append(
            {
                "title": str(title or "").strip(),
                "content": str(content or "").strip(),
                "event_key": str(event_key or "") or None,
                "category": category or legacy_notify.resolve_event_category(event_key),
                "channels": None if channels is None else {legacy_notify.normalize_channel_id(c) for c in channels},
                "at": at,
            }
        )
        _HAS_QUIET_PENDING = True


def _quiet_batches(config: dict[str, Any], batch: list[dict[str, Any]]):
    """仅合并可见记录完全相同的渠道，标题中的条数也只统计该渠道可见的记录。"""
    if not config.get("__channel_event_routes") and all(e.get("channels") is None for e in batch):
        yield None, range(len(batch))
        return
    groups: dict[tuple[int, ...], list[str]] = {}
    for cid in _enabled_targets(config):
        indices = tuple(
            i for i, e in enumerate(batch)
            if (e.get("channels") is None or cid in e["channels"])
            and legacy_notify.channel_accepts_category(config, cid, e["category"])
        )
        if indices:
            groups.setdefault(indices, []).append(cid)
    for indices, targets in groups.items():
        yield targets, indices


def _quiet_summary(batch: list[dict[str, Any]]) -> tuple[str, str]:
    lines = []
    for entry in batch:
        at_dt = entry.get("at")
        hm = at_dt.strftime("%H:%M") if isinstance(at_dt, datetime) else "--:--"
        title = str(entry.get("title") or "通知").strip()
        body = " ".join(str(entry.get("content") or "").splitlines()).strip()[:80]
        lines.append(f"[{hm}] {title} - {body}")
    return f"夜间合并通知（{len(batch)} 条）", "\n".join(lines)


def flush_pending_notifications(
    db: Session,
    *,
    now_dt: datetime | None = None,
    force: bool = False,
) -> int:
    """F-071: 静默期结束后将暂存通知合并为一条发出，返回合并发出的条数。"""
    global _HAS_QUIET_PENDING
    with _PENDING_LOCK:
        if not _PENDING:
            _HAS_QUIET_PENDING = False
            return 0
    config = get_runtime_notification_config(db)
    templates = load_notify_templates(db)
    if not force and _is_in_quiet_hours(config, now_dt=now_dt, templates=templates):
        return 0

    with _PENDING_LOCK:
        if not _PENDING:
            _HAS_QUIET_PENDING = False
            return 0
        batch = list(_PENDING)
        _PENDING.clear()
        _HAS_QUIET_PENDING = False

    try:
        from app.core.outbound import load_outbound_proxy_config

        load_outbound_proxy_config(db)
    except Exception as exc:
        logger.debug("warmup outbound proxy before flush_pending_notifications failed: %s", exc)
    merged = dict(legacy_notify.DEFAULT_PUSH_CONFIG)
    merged.update(config or {})
    flushed = set()
    for targets, indices in _quiet_batches(config, batch):
        title, content = _quiet_summary([batch[i] for i in indices])
        try:
            results = _deliver(db, title, content, merged, targets, url="/logs")
            flushed.update(indices)
            ok_cnt = sum(1 for r in results if isinstance(r, dict) and r.get("ok"))
            _write_notify_op_log(
                db,
                action="flush_aggregate",
                status="success" if (not results or ok_cnt > 0) else "failed",
                target_name=title[:128],
                summary=f"{title}（成功 {ok_cnt}/{len(results)} 渠道）",
            )
        except Exception:
            logger.warning("夜间合并通知发送异常", exc_info=True)
    return len(flushed)


def _write_notify_op_log(
    db: Session,
    *,
    action: str,
    status: str,
    target_id: str | None = None,
    target_name: str = "",
    summary: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="notify",
            action=action,
            status=status,
            trigger="runtime",
            target_type="notification",
            target_id=target_id,
            target_name=str(target_name or "")[:128],
            summary=str(summary or "")[:400],
            detail=detail,
        )
    except Exception:
        logger.debug("写入通知运行日志失败", exc_info=True)


_WINDOW_AGG_LOCK = threading.Lock()
_WINDOW_AGG_BUCKETS: dict[tuple[str, str], list[dict[str, Any]]] = {}
_WINDOW_AGG_TIMERS: dict[tuple[str, str], threading.Timer] = {}


def _extract_work_key(title: str, ctx: dict[str, Any] | None) -> str:
    if isinstance(ctx, dict):
        for k in ("work_key", "tmdb_id", "task_name", "title_year", "save_path"):
            v = str(ctx.get(k) or "").strip()
            if v:
                return v[:96]
    return str(title or "default").strip()[:96] or "default"


def get_window_aggregated_count() -> int:
    with _WINDOW_AGG_LOCK:
        return sum(len(v) for v in _WINDOW_AGG_BUCKETS.values())


def clear_window_aggregated_notifications() -> None:
    with _WINDOW_AGG_LOCK:
        timers = list(_WINDOW_AGG_TIMERS.values())
        _WINDOW_AGG_TIMERS.clear()
        _WINDOW_AGG_BUCKETS.clear()
    for t in timers:
        try:
            t.cancel()
        except Exception as exc:
            logger.debug("cancel notify aggregate timer ignored: %s", exc)


def _window_batches(batches):
    for (ev_key, work_key), items in batches:
        # 同一事件和作品也可能带有不同的工作流类别覆盖。
        default = legacy_notify.resolve_event_category(ev_key)
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            groups.setdefault(item.get("category") or default, []).append(item)
        for category, group in groups.items():
            yield ev_key, work_key, category, group


def flush_window_aggregated_notifications(
    db: Session,
    *,
    bucket_key: tuple[str, str] | None = None,
    force: bool = False,
) -> int:
    """v2.66.0: 全天候按 `(event_key, work_key)` 将窗口期内多条通知合并为 1 条结构化摘要发出。"""
    with _WINDOW_AGG_LOCK:
        keys = [bucket_key] if bucket_key is not None else list(_WINDOW_AGG_BUCKETS)
        batches: list[tuple[tuple[str, str], list[dict[str, Any]]]] = []
        for k in keys:
            items = _WINDOW_AGG_BUCKETS.pop(k, None)
            t = _WINDOW_AGG_TIMERS.pop(k, None)
            if t is not None and force:
                try:
                    t.cancel()
                except Exception as exc:
                    logger.debug("cancel agg timer on flush ignored: %s", exc)
            if items:
                batches.append((k, items))
    if not batches:
        return 0
    config = get_runtime_notification_config(db)
    merged = dict(legacy_notify.DEFAULT_PUSH_CONFIG)
    merged.update(config or {})
    total_flushed = 0
    for ev_key, work_key, category, items in _window_batches(batches):
        targets = _routed_channels(config, category, None)
        if targets == []:
            continue
        if len(items) == 1:
            title = str(items[0]["title"])
            content = str(items[0]["content"])
        else:
            title = f"{items[0]['title']}（合并 {len(items)} 条）"
            lines = [f"• {str(it['content']).splitlines()[0][:140]}" for it in items]
            content = "\n".join(lines)
        try:
            _deliver(db, title, content, merged, targets)
            _write_notify_op_log(
                db,
                action="window_aggregate_flush",
                status="success",
                target_id=ev_key or None,
                target_name=title[:128],
                summary=f"全天候窗口聚合发出 work={work_key} count={len(items)}",
            )
            total_flushed += len(items)
        except Exception as exc:
            logger.warning("全天候窗口聚合通知发送异常 key=%s err=%s", (ev_key, work_key), exc)
    return total_flushed


def send_runtime(
    db: Session,
    title: str,
    content: str,
    *,
    channels: list[str] | None = None,
    event_key: str | None = None,
    ctx: dict[str, Any] | None = None,
    bypass_dedup: bool = False,
    bypass_quiet_hours: bool = False,
    bypass_aggregate: bool = False,
    now_dt: datetime | None = None,
    tg_reply_markup: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    templates = load_notify_templates(db)

    eff_title = str(title or "").strip()
    eff_content = str(content or "").strip()
    if event_key:
        rendered = render_event_message(
            db,
            event_key,
            ctx=ctx,
            default_title=eff_title,
            default_content=eff_content,
            templates=templates,
        )
        if rendered is None:
            logger.info("通知事件已关闭，跳过发送 event_key=%s", event_key)
            _write_notify_op_log(
                db,
                action="send",
                status="skipped",
                target_id=str(event_key)[:128],
                target_name=eff_title or str(event_key),
                summary=f"通知事件 {event_key} 已禁用，已跳过发送",
            )
            return []
        eff_title, eff_content = rendered
    else:
        eff_content = display_summary(eff_content)
    if not eff_content:
        return []
    config = get_runtime_notification_config(db)
    category = legacy_notify.resolve_event_category(event_key, ctx)

    agg_window = max(0, int(templates.get("aggregate_window_s") or 0))
    if not bypass_quiet_hours:
        if _is_in_quiet_hours(config, now_dt=now_dt, templates=templates):
            if agg_window > 0:
                at_dt = now_dt or datetime.now(ZoneInfo("Asia/Shanghai"))
                _enqueue_pending_notification(
                    title=eff_title,
                    content=eff_content,
                    event_key=event_key,
                    category=category,
                    channels=channels,
                    at=at_dt,
                )
                logger.info("通知处于静默聚合窗口（%ds），已暂存待合并：%s", agg_window, eff_title[:60])
                _write_notify_op_log(
                    db,
                    action="quiet_queued",
                    status="skipped",
                    target_id=str(event_key or "") or None,
                    target_name=eff_title,
                    summary=f"静默期暂存待聚合：{eff_title[:60]}（当前队列 {get_pending_notifications_count()} 条）",
                )
                return []
            logger.info("通知处于夜间免打扰时段，已静默跳过：%s", eff_title[:60])
            return []
        # 已离开静默期且有暂存队列时顺手 flush 合并发出
        if get_pending_notifications_count() > 0:
            flush_pending_notifications(db, now_dt=now_dt)

    # v2.66.0: 修复 aggregate_window_s（如 15-30s）仅在静默期生效的缺陷——全天候按 (event_key, work_key) 合并摘要
    if agg_window > 0 and not bypass_aggregate and channels is None and not tg_reply_markup:
        from sqlalchemy.pool import StaticPool

        bkey = (str(event_key or "generic"), _extract_work_key(eff_title, ctx))
        bind_for_timer = db.get_bind()
        is_static_pool = isinstance(getattr(bind_for_timer, "pool", None), StaticPool)

        def _timer_flush(key_ref: tuple[str, str] = bkey, eng_ref: Any = bind_for_timer) -> None:
            from sqlalchemy.orm import sessionmaker
            from app.db.session import SessionLocal

            sf = sessionmaker(bind=eng_ref, autoflush=False, autocommit=False) if eng_ref is not None else SessionLocal
            try:
                with sf() as fdb:
                    flush_window_aggregated_notifications(fdb, bucket_key=key_ref, force=False)
                    fdb.commit()
            except Exception as flush_exc:
                logger.debug("window aggregate timer flush failed key=%s err=%s", key_ref, flush_exc)

        with _WINDOW_AGG_LOCK:
            bucket = _WINDOW_AGG_BUCKETS.setdefault(bkey, [])
            bucket.append({"title": eff_title, "content": eff_content, "category": category})
            # StaticPool 内存库严禁启动跨线程后台 Timer（防 Linux CI 下 C 层 SIGSEGV 或跨用例污染）
            if (not is_static_pool) and (bkey not in _WINDOW_AGG_TIMERS):
                tm = threading.Timer(float(agg_window), _timer_flush)
                tm.daemon = True
                _WINDOW_AGG_TIMERS[bkey] = tm
                tm.start()
        return [{"channel": "aggregate_window", "ok": True, "queued": True, "window_s": agg_window, "bucket_key": list(bkey)}]

    targets = _routed_channels(config, category, channels)
    if targets == []:
        return []
    if not bypass_dedup and _should_dedup(eff_title, eff_content, targets=targets):
        logger.info("重复通知已自动去重跳过：%s", eff_title[:60])
        return []

    try:
        from app.core.outbound import load_outbound_proxy_config

        load_outbound_proxy_config(db)
    except Exception as exc:
        logger.debug("warmup outbound proxy before send_runtime failed: %s", exc)
    merged = dict(legacy_notify.DEFAULT_PUSH_CONFIG)
    merged.update(config or {})
    if isinstance(tg_reply_markup, dict) and tg_reply_markup:
        merged["TG_REPLY_MARKUP"] = tg_reply_markup
    try:
        results = _deliver(db, eff_title, eff_content, merged, targets, explicit=channels is not None)
        ok_channels = [str(r.get("channel") or "unknown") for r in results if isinstance(r, dict) and r.get("ok")]
        fail_channels = [
            f"{r.get('channel') or 'unknown'}({str(r.get('error') or 'err')[:80]})"
            for r in results
            if isinstance(r, dict) and not r.get("ok")
        ]
        ok_cnt = len(ok_channels)
        _write_notify_op_log(
            db,
            action="send",
            status="success" if (not results or ok_cnt > 0) else "failed",
            target_id=str(event_key or "") or None,
            target_name=eff_title,
            summary=f"通知发送：{eff_title[:60]}（成功 {ok_cnt}/{len(results)} 渠道）",
            detail={
                "ok_count": ok_cnt,
                "total": len(results),
                "ok_channels": ok_channels,
                "failed": fail_channels,
            },
        )
        return results
    except Exception:
        logger.warning("通知发送异常：%s", eff_title[:60], exc_info=True)
        return []


MAX_ASYNC_NOTIFY_QUEUE = 64


def send_runtime_async(
    title: str,
    content: str,
    *,
    channels: list[str] | None = None,
    event_key: str | None = None,
    ctx: dict[str, Any] | None = None,
    bypass_dedup: bool = False,
    bypass_quiet_hours: bool = False,
    bind: Any = None,
    job_name: str | None = None,
    tg_reply_markup: dict[str, Any] | None = None,
) -> bool:
    """将非交互式后台任务结果通知投入有界异步派发队列（BackgroundJobManager `notify_dispatch`）。

    仅接收纯标量/可序列化参数，严禁跨线程传递 ORM 实例或调用方 DB Session；
    工作线程内部开启独立短会话调用 `send_runtime()`，主任务毫秒级返回，避免慢通道拖垮 SQLite 写锁或任务收尾。
    """
    from sqlalchemy.orm import Session as _SASession
    from sqlalchemy.pool import StaticPool as _StaticPool
    from app.db.session import SessionLocal
    from app.services.background_jobs import background_job_manager

    title_str = str(title or "")
    content_str = str(content or "")
    channels_copy = list(channels) if channels is not None else None
    ctx_copy = dict(ctx) if isinstance(ctx, dict) else None
    markup_copy = dict(tg_reply_markup) if isinstance(tg_reply_markup, dict) else None
    ev_key = str(event_key or "").strip() or None
    label = str(job_name or f"通知:{ev_key or title_str[:32]}")[:120]

    def _worker(_ctx: Any) -> dict[str, Any]:
        sess = _SASession(bind=bind) if bind is not None else SessionLocal()
        try:
            res = send_runtime(
                sess,
                title_str,
                content_str,
                channels=channels_copy,
                event_key=ev_key,
                ctx=ctx_copy,
                bypass_dedup=bool(bypass_dedup),
                bypass_quiet_hours=bool(bypass_quiet_hours),
                tg_reply_markup=markup_copy,
            )
            sess.commit()
            return {"ok": True, "count": len(res or [])}
        except Exception as exc:
            try:
                sess.rollback()
            except Exception as rb_exc:
                logger.debug("async notify rollback skipped: %s", rb_exc)
            logger.warning("异步通知派发异常 title=%s err=%s", title_str[:60], exc)
            return {"ok": False, "error": str(exc)[:200]}
        finally:
            sess.close()

    # 单连接内存 SQLite (StaticPool) 严禁跨线程共享底层 C sqlite3* 句柄，否则与主线程 dispose() 并发会引发 C 层 SIGSEGV
    bind_engine = getattr(bind, "engine", bind) if bind is not None else None
    if bind_engine is not None and isinstance(getattr(bind_engine, "pool", None), _StaticPool):
        _worker(None)
        return True

    try:
        snap = background_job_manager.submit(
            "notify_dispatch",
            _worker,
            name=label,
            max_concurrency=1,
            max_pending=MAX_ASYNC_NOTIFY_QUEUE,
            timeout_seconds=180.0,
            stoppable=False,
            persist_oplog=False,
        )
        if snap.get("dropped"):
            logger.warning(
                "异步通知队列已满（>=%s），已丢弃通知 title=%s event_key=%s",
                MAX_ASYNC_NOTIFY_QUEUE,
                title_str[:60],
                ev_key or "-",
            )
            return False
        return True
    except RuntimeError as exc:
        logger.debug("异步通知派发跳过（作业引擎关闭中）title=%s err=%s", title_str[:60], exc)
        return False
