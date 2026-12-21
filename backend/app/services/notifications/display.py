"""通知与任务摘要共用的展示文案。只在拼接文本时使用，保留原始结果供程序判断。"""

from __future__ import annotations

import re
from typing import Any


_LABELS = {
    "no_strm_changes": "无 STRM 变动",
    "no_changed_dirs": "无变动目录",
    "no_dirty_dirs": "无变动目录",
    "no_applied_changes": "无实际入库变动",
    "no_changes": "无新增变动",
    "no_enabled_target": "未配置启用的媒体库",
    "no_channel": "未配置通知渠道",
    "no_targets": "未配置媒体库目标",
    "disabled": "未启用",
    "error": "执行出错",
    "unchanged_issues_cooldown": "相同异常在冷却期内",
    "strm_disabled": "未启用 STRM",
    "no_prefix_url": "未配置 STRM 播放地址前缀",
    "config_unavailable": "无法读取配置",
    "cache_stale": "目录缓存可能尚未更新",
    "tv_only_no_cookie": "缺少网页登录凭据",
    "no_tmdb_api_key": "未配置 TMDB 密钥",
    "already_running": "任务正在运行",
    "strm_sync_running": "STRM 正在同步",
    "sync_already_running": "同步任务正在运行",
    "incremental_ops_busy": "正在处理增量变动",
    "workflow_takeover": "工作流已接管",
    "no_candidates": "未找到可用资源",
    "task_not_found": "未找到任务",
    "circuit_open": "暂时无法连接到资源站",
    "no_better_candidate": "未找到更合适的资源",
    "fetch_timeout": "获取资源超时",
    "search_budget_exceeded": "搜索超时",
    "preview_incomplete": "未能完整预览分享目录，已保留原链接",
    "skip_downgrade": "新资源画质较低",
    "skip_content_mismatch": "资源内容不匹配",
    "same_shareurl": "与当前分享链接相同",
    "dry_run": "仅预览",
    "plan": "仅预览",
    "apply": "正式执行",
    "auto": "自动模式",
    "independent": "独立模式",
    "full": "全量同步",
    "incremental": "增量同步",
    "one_way": "单向同步",
    "two_way": "双向同步",
    "success": "成功",
    "partial": "部分完成",
    "failed": "失败",
    "running": "运行中",
    "aborted": "已中止",
    "stopped": "已停止",
    "cancelled": "已取消",
    "canceled": "已取消",
    "skipped": "已跳过",
    "pending": "等待中",
    "queued": "排队中",
    "needs_confirm": "待确认",
    "active": "正常",
    "inactive": "不可用",
    "new": "等待扫码",
    "waiting": "等待中",
    "scanned": "已扫码，等待确认",
    "confirmed": "已确认",
    "expired": "已过期",
    "invalid": "已失效",
    "ok": "正常",
    "downloading": "下载中",
    "paused": "已暂停",
    "completed": "已完成",
    "start": "开始",
    "scan": "扫描目录",
    "diff": "对比文件",
    "copying": "复制文件",
    "rescan": "重新扫描",
    "refresh": "刷新媒体库",
    "sync_plugin_task_before": "同步前运行插件",
    "sync_plugin_run": "运行同步插件",
    "sync_plugin_task_after": "同步后运行插件",
    "sync_plugin_error": "同步插件出错",
    "done": "已完成",
}

# 兼容上游已拼好的摘要，只匹配特定提示后的原因，避免改写片名、路径或链接里的英文。
_REASON_TEXT = re.compile(
    r"(跳过|暂未搜到可用分享链接|动态搜源暂未命中可用链接)[ \t]*[（(][ \t]*([A-Za-z][A-Za-z0-9_]*)[ \t]*[）)]"
)
_CODE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")
_STAGE_PREFIX_RE = re.compile(r"(?:^|(?<=\s)|(?<=[：:；;，,]))(?:阶段|stage)\s*=\s*[A-Za-z0-9_.-]+\s*[:：]\s*", re.IGNORECASE)
_VENDOR_CODE_PAREN_RE = re.compile(
    r"\s*[（(]\s*(?:[A-Za-z0-9_]*code|errno|status|http(?:_status)?|ret|err)\s*=\s*[-A-Za-z0-9_.]+\s*[）)]",
    re.IGNORECASE,
)
_HTTP_STATUS_RE = re.compile(r"\bHTTP\s*(\d{3})\b", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"'）】》]+", re.IGNORECASE)
_SHARE_EXPIRED_CODES = frozenset({"41004", "41008", "41010", "41011", "31001", "41002", "41003"})


def fold_long_url(url: str, max_len: int = 70) -> str:
    """折叠超长原始链接（默认上限 70 字符），避免手机通知刷屏。"""
    text = str(url or "").strip()
    if len(text) <= max_len or max_len < 20:
        return text
    tail_len = max(8, min(14, max_len // 5))
    head_len = max_len - tail_len - 1
    return f"{text[:head_len]}…{text[-tail_len:]}"


def fold_urls_in_text(text: str, max_len: int = 70) -> str:
    """折叠正文里嵌入的超长链接，保持其余内容不变。"""
    raw = str(text or "")
    if "http://" not in raw and "https://" not in raw:
        return raw
    return _URL_RE.sub(lambda m: fold_long_url(m.group(0), max_len=max_len), raw)


def _humanize_single_line(line: str) -> str:
    raw = str(line or "")
    stripped = raw.strip()
    if not stripped:
        return raw
    if stripped.startswith(("✅", "✨", "⏳", "└──", "├──", "• http://", "• https://", "http://", "https://")):
        return raw

    has_stage = bool(_STAGE_PREFIX_RE.search(stripped))
    vendor_codes = re.findall(
        r"(?:[A-Za-z0-9_]*code|errno|status|http(?:_status)?|ret|err)\s*=\s*([-A-Za-z0-9_.]+)",
        stripped,
        flags=re.IGNORECASE,
    )
    http_match = _HTTP_STATUS_RE.search(stripped)
    http_code = int(http_match.group(1)) if http_match else 0

    cleaned = _STAGE_PREFIX_RE.sub("", stripped)
    cleaned = _VENDOR_CODE_PAREN_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ：:;；,，")

    lowered = stripped.lower()
    is_tech_error = bool(has_stage or vendor_codes or http_code or "timed out" in lowered or "timeout" in lowered)
    if not is_tech_error:
        return raw

    if any(c in _SHARE_EXPIRED_CODES for c in vendor_codes) or http_code == 404 or any(
        k in lowered for k in ("not found", "share not exist", "分享不存在", "已取消", "已失效", "已过期", "违规")
    ):
        return "分享已被取消或链接已失效"
    if http_code in (401, 403) or any(
        k in lowered for k in ("unauthorized", "forbidden", "未登录", "cookie", "登录已过期", "登录失效")
    ):
        return "网盘登录状态已失效或无权访问"
    if http_code == 429 or any(k in lowered for k in ("too many requests", "rate limit", "限流", "频率")):
        return "网盘请求过于频繁，已触发限流"
    if http_code in (500, 502, 503, 504) or any(
        k in lowered for k in ("bad gateway", "service unavailable", "gateway timeout", "internal server error")
    ):
        return "网盘服务器暂时异常，稍后会自动重试"
    if any(k in lowered for k in ("timed out", "timeout", "连接超时", "读取超时")):
        return "请求网盘超时，稍后会自动重试"
    if any(k in lowered for k in ("提取码", "passcode", "extract_code", "pwd")):
        return "分享提取码错误或已变更"

    cleaned = _HTTP_STATUS_RE.sub("", cleaned).strip(" ：:;；,，-")
    if not cleaned or _CODE.fullmatch(cleaned):
        return "网盘接口返回异常"
    return cleaned


def humanize_notify_reason(value: Any) -> str:
    """清洗底层阶段名、HTTP 裸码与网盘错误码为纯大白话；普通片名、路径与多行结构保持原样。"""
    raw = "" if value is None else str(value)
    if not raw.strip():
        return raw.strip()
    if "\n" in raw:
        return "\n".join(_humanize_single_line(line) for line in raw.splitlines())
    return _humanize_single_line(raw)


def display_label(value: Any, fallback: str = "未知") -> str:
    """模式、状态和阶段都是枚举。已翻译的文字及数字直接保留。"""
    text = "" if value is None else str(value).strip()
    if _CODE.fullmatch(text):
        return _LABELS.get(text.lower(), fallback)
    return text


def display_summary(text: str) -> str:
    if _CODE.fullmatch(text.strip()):
        return _LABELS.get(text.strip().lower(), text)
    text = _REASON_TEXT.sub(lambda m: f"{m[1]}（{display_label(m[2], '未说明原因')}）", text)
    return humanize_notify_reason(text)


def display_message(value: Any) -> str:
    """说明可能是整段原文，也可能是一个原因码。"""
    text = "" if value is None else str(value)
    if "_" in text and _CODE.fullmatch(text.strip()):
        return display_label(text, "未说明原因")
    return display_summary(text)


def post_skip_text(result: dict[str, Any]) -> str:
    """区分整步跳过、布尔标记加原因、NFO 跳过文件数和旧版刷库返回值。"""
    skipped = result.get("skipped")
    message = result.get("message")
    if skipped is True or skipped == "skipped":
        code = result.get("reason") or message
    elif isinstance(skipped, str) and skipped.strip() and not skipped.strip().isdigit():
        code = skipped
    elif message in ("no_enabled_target", "no_targets"):
        code = message
    else:
        return ""
    if not code or code == "skipped":
        return "跳过"
    label = display_label(code, "")
    if not label:
        label = display_label(message, "") or "未说明原因"
    return f"跳过（{label}）"
