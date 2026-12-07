"""Telegram Bot 处理器纯辅助函数与表单字段元数据常量（无状态，供各领域 Mixin 复用）。"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.services.telegram_bot.actions import MAX_BACKUP_LINKS


TASK_FIELDS: list[dict[str, Any]] = [
    {"key": "task_type", "label": "任务类型", "type": "enum", "options": ["drama"], "default": "drama", "editor": False},
    {"key": "taskname", "label": "任务名称", "type": "str", "default": ""},
    {"key": "shareurl", "label": "分享链接", "type": "str", "default": ""},
    {"key": "__share_links__", "label": "备用链接", "type": "action", "default": "", "display_key": "__share_links_label__", "transient": True},
    {"key": "__share_folder__", "label": "分享目录", "type": "action", "default": "", "display_key": "__share_folder_label__", "transient": True},
    {"key": "savepath", "label": "保存路径", "type": "str", "default": ""},
    {"key": "account_name", "label": "执行账号", "type": "str", "default": ""},
    {"key": "__magic_rule__", "label": "内置规则", "type": "action", "default": "", "display_key": "__magic_rule_label__", "transient": True},
    {"key": "pattern", "label": "匹配规则", "type": "str", "default": ""},
    {"key": "replace", "label": "替换规则", "type": "str", "default": ""},
    {"key": "update_subdir", "label": "子目录模板", "type": "str", "default": ""},
    {"key": "__tmdb_bind__", "label": "TMDB 关联", "type": "action", "default": "", "display_key": "__tmdb_label__", "transient": True},
    {"key": "tmdb_id", "label": "TMDB ID", "type": "int", "default": None, "editor": False},
    {"key": "tmdb_media_type", "label": "TMDB 类型", "type": "enum", "options": ["", "tv", "movie"], "default": "", "editor": False},
    {"key": "sync_task_uids", "label": "关联同步任务", "type": "list", "default": [], "display_key": "sync_task_names"},
    {"key": "enabled", "label": "启用任务", "type": "bool", "default": True, "editor": False},
    {"key": "ignore_extension", "label": "忽略扩展名", "type": "bool", "default": False},
    {"key": "startfid", "label": "起始文件", "type": "str", "default": "", "display_key": "__startfid_label__"},
]

SYNC_FIELDS: list[dict[str, Any]] = [
    {"key": "name", "label": "同步名称", "type": "str", "default": ""},
    {"key": "enabled", "label": "启用同步", "type": "bool", "default": True, "editor": False},
    {"key": "source.type", "label": "源类型", "type": "enum", "options": ["local", "openlist", "netdisk"], "default": "local"},
    {"key": "source.__account__", "label": "源账号", "type": "action", "default": "", "display_key": "source.account_name", "transient": True},
    {"key": "source.account_id", "label": "源账号ID", "type": "int", "default": None, "editor": False},
    {"key": "source.path", "label": "源路径", "type": "str", "default": ""},
    {"key": "target.type", "label": "目标类型", "type": "enum", "options": ["local", "openlist", "netdisk"], "default": "openlist"},
    {"key": "target.__account__", "label": "目标账号", "type": "action", "default": "", "display_key": "target.account_name", "transient": True},
    {"key": "target.account_id", "label": "目标账号ID", "type": "int", "default": None, "editor": False},
    {"key": "target.path", "label": "目标路径", "type": "str", "default": ""},
    {"key": "mode", "label": "同步模式", "type": "enum", "options": ["one_way", "two_way"], "default": "one_way"},
    {"key": "strategy.overwrite", "label": "允许覆盖", "type": "bool", "default": False},
    {"key": "strategy.one_way_delete_extras", "label": "单向删除多余文件", "type": "bool", "default": False},
    {"key": "strategy.force_refresh", "label": "强制刷新目录", "type": "bool", "default": False},
    {"key": "strategy.concurrency", "label": "并发数", "type": "int", "default": 4},
    {"key": "strategy.request_interval_seconds", "label": "请求间隔秒数", "type": "float", "default": 0.0},
    {"key": "strategy.openlist_copy_batch_size", "label": "OpenList 批量拷贝数", "type": "int", "default": 200},
    {"key": "drama_task_uids", "label": "关联追剧任务", "type": "list", "default": [], "display_key": "drama_task_names"},
]

ACCOUNT_FIELDS: list[dict[str, Any]] = [
    {"key": "name", "label": "账号名称", "type": "str", "default": ""},
    {"key": "drive_type", "label": "网盘类型", "type": "enum_dynamic", "options_key": "drive_types", "default": ""},
    {"key": "cookie", "label": "Cookie", "type": "str", "default": ""},
    {"key": "config", "label": "配置 JSON", "type": "json", "default": {}},
    {"key": "enabled", "label": "启用账号", "type": "bool", "default": True, "editor": False},
    {"key": "is_default", "label": "默认账号", "type": "bool", "default": False, "editor": False},
    {"key": "capacity_warning_threshold", "label": "容量告警阈值", "type": "int", "default": 85},
]

SETTING_FIELD_MAP: dict[str, dict[str, dict[str, Any]]] = {
    "task_scheduler": {
        "enabled": {"label": "启用任务调度", "type": "bool"},
        "crontab": {"label": "Cron 表达式", "type": "str"},
        "timezone": {"label": "时区", "type": "str"},
    },
    "probe_scheduler": {
        "enabled": {"label": "启用账号探测", "type": "bool"},
        "crontab": {"label": "Cron 表达式", "type": "str"},
        "timezone": {"label": "时区", "type": "str"},
        "enabled_only": {"label": "仅探测启用账号", "type": "bool"},
        "sign_in_enabled": {"label": "探测后同时自动签到", "type": "bool"},
    },
    "tmdb": {
        "api_key": {"label": "TMDB API Key", "type": "str"},
        "has_api_key": {"label": "已配置 API Key", "type": "bool", "editor": False},
        "language": {"label": "元数据语言", "type": "str"},
        "poster_language": {"label": "海报语言", "type": "str"},
        "disable_guessit_tmdb_fallback_rename": {"label": "关闭 Guessit 回退重命名", "type": "bool"},
        "guessit_tmdb_tv_rename_template": {"label": "剧集重命名模板", "type": "str"},
        "guessit_tmdb_movie_rename_template": {"label": "电影重命名模板", "type": "str"},
    },
    "openlist": {
        "url": {"label": "OpenList 地址", "type": "str"},
        "token": {"label": "访问令牌", "type": "str"},
        "has_token": {"label": "已配置访问令牌", "type": "bool", "editor": False},
    },
}

RESOURCE_SOURCE_FIELD_MAP: dict[str, dict[str, dict[str, Any]]] = {
    "enabled": {"label": "启用", "type": "bool"},
    "server": {"label": "服务地址", "type": "str"},
    "username": {"label": "用户名", "type": "str"},
    "password": {"label": "密码", "type": "str"},
    "token": {"label": "访问令牌", "type": "str"},
}

NOTIFICATION_FIELD_MAP: dict[str, dict[str, Any]] = {
    "HITOKOTO": {"label": "一言文案", "type": "bool"},
    "TG_BOT_TOKEN": {"label": "Telegram Bot Token", "type": "str"},
    "TG_USER_ID": {"label": "Telegram 用户 ID", "type": "str"},
    "TG_API_HOST": {"label": "Telegram API 地址", "type": "str"},
    "TG_PROXY_AUTH": {"label": "Telegram 代理认证", "type": "str"},
    "TG_PROXY_HOST": {"label": "Telegram 代理地址", "type": "str"},
    "TG_PROXY_PORT": {"label": "Telegram 代理端口", "type": "str"},
    "SMTP_SERVER": {"label": "SMTP 服务器", "type": "str"},
    "SMTP_SSL": {"label": "SMTP SSL", "type": "bool"},
    "SMTP_EMAIL": {"label": "SMTP 发件邮箱", "type": "str"},
    "SMTP_PASSWORD": {"label": "SMTP 密码", "type": "str"},
    "SMTP_NAME": {"label": "SMTP 发件名称", "type": "str"},
    "SMTP_EMAIL_TO": {"label": "SMTP 收件邮箱", "type": "str"},
    "SMTP_NAME_TO": {"label": "SMTP 收件名称", "type": "str"},
    "WEBHOOK_URL": {"label": "Webhook 地址", "type": "str"},
    "WEBHOOK_METHOD": {"label": "Webhook 方法", "type": "str"},
    "WEBHOOK_HEADERS": {"label": "Webhook 请求头", "type": "str"},
    "WEBHOOK_BODY": {"label": "Webhook 请求体", "type": "str"},
    "WEBHOOK_CONTENT_TYPE": {"label": "Webhook Content-Type", "type": "str"},
}


def field_meta(fields: list[dict[str, Any]], key: str) -> dict[str, Any]:
    for item in fields:
        if item["key"] == key:
            return item
    raise KeyError(key)


def editor_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [x for x in fields if x.get("editor", True) is not False]


def pretty_setting_key(key: str) -> str:
    parts = [part for part in str(key).replace(".", " ").split() if part]
    tokens: list[str] = []
    preserve = {"tg", "tmdb", "smtp", "url", "api", "id", "qq"}
    for part in parts:
        for token in str(part).split("_"):
            raw = token.strip()
            if not raw:
                continue
            if raw.lower() in preserve:
                tokens.append(raw.upper())
            elif raw.isupper():
                tokens.append(raw)
            else:
                tokens.append(raw.replace("-", " ").title())
    return " ".join(tokens) or key


def infer_setting_type(current: Any, field: str) -> str:
    if isinstance(current, bool):
        return "bool"
    if isinstance(current, int) and not isinstance(current, bool):
        return "int"
    if isinstance(current, float):
        return "float"
    lowered = str(field or "").lower()
    if lowered.startswith("has_") or lowered.endswith("_enabled") or lowered == "enabled":
        return "bool"
    return "str"


def setting_field_meta(domain: str, field: str, current: Any) -> dict[str, Any]:
    if domain == "notifications":
        meta = dict(NOTIFICATION_FIELD_MAP.get(field, {}))
    else:
        meta = dict(SETTING_FIELD_MAP.get(domain, {}).get(field, {}))
    meta.setdefault("key", field)
    meta.setdefault("label", pretty_setting_key(field))
    meta.setdefault("type", infer_setting_type(current, field))
    return meta


def resource_source_fields(values: dict[str, Any]) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for item in values.get("sources") or []:
        source_key = str(item.get("key") or "").strip()
        if not source_key:
            continue
        source_name = source_key.upper() if source_key.islower() else source_key
        for inner_key, meta in RESOURCE_SOURCE_FIELD_MAP.items():
            if inner_key not in item:
                continue
            fields.append(
                {
                    "key": f"{source_key}.{inner_key}",
                    "label": f"{source_name} · {meta.get('label')}",
                    "type": meta.get("type") or infer_setting_type(item.get(inner_key), inner_key),
                }
            )
    return fields


def setting_fields(actions: TelegramBotActions, domain: str, values: dict[str, Any], *, page: int = 1) -> tuple[list[dict[str, Any]], int | None, int | None]:
    if domain == "resource_sources":
        return resource_source_fields(values), None, None
    if domain == "notifications":
        keys = actions.raw_notification_keys()
        page_size = 12
        start = max(0, (page - 1) * page_size)
        fields = [setting_field_meta(domain, key, values.get(key)) for key in keys[start : start + page_size]]
        return editor_fields(fields), len(keys), page_size
    fields: list[dict[str, Any]] = []
    for key, value in values.items():
        fields.append(setting_field_meta(domain, str(key), value))
    return editor_fields(fields), None, None


def setting_display_values(domain: str, values: dict[str, Any]) -> dict[str, Any]:
    if domain != "resource_sources":
        return dict(values or {})
    display: dict[str, Any] = {}
    for item in values.get("sources") or []:
        source_key = str(item.get("key") or "").strip()
        if not source_key:
            continue
        display[source_key] = {}
        for inner_key, inner_value in item.items():
            if inner_key == "key":
                continue
            display[source_key][str(inner_key)] = inner_value
    return display


def set_nested(target: dict[str, Any], path: str, value: Any) -> None:
    parts = [p for p in str(path).split(".") if p]
    node = target
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def get_nested(target: dict[str, Any], path: str) -> Any:
    node: Any = target
    for part in [p for p in str(path).split(".") if p]:
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def flatten_seed(fields: list[dict[str, Any]], source: dict[str, Any] | None = None) -> dict[str, Any]:
    draft: dict[str, Any] = {}
    source = source or {}
    for item in fields:
        value = get_nested(source, item["key"])
        if value is None:
            value = item.get("default")
        set_nested(draft, item["key"], value)
        display_key = str(item.get("display_key") or "")
        if display_key:
            display_value = get_nested(source, display_key)
            if display_value is None:
                display_value = []
            set_nested(draft, display_key, display_value)
    return draft


def collapse_payload(fields: list[dict[str, Any]], draft: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for item in fields:
        if item.get("transient"):
            continue
        key = item["key"]
        value = get_nested(draft, key)
        if item["type"] == "str" and value == "":
            value = None
        if item["type"] == "enum" and value == "":
            value = None
        set_nested(payload, key, value)
    return payload


def new_backup_link(url: str, *, status: str = "unknown", reason: Any = None, last_checked_at: Any = None) -> dict[str, Any]:
    return {
        "url": str(url or "").strip(),
        "status": str(status or "unknown"),
        "reason": str(reason or "").strip() or None,
        "last_checked_at": last_checked_at or None,
    }


def draft_backup_links(draft: dict[str, Any]) -> list[dict[str, Any]]:
    """草稿内的备用链接行（不含主链接）：返回可直接改动的拷贝。"""
    rows: list[dict[str, Any]] = []
    for item in get_nested(draft, "__backup_links__") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        rows.append(new_backup_link(url, status=item.get("status"), reason=item.get("reason"), last_checked_at=item.get("last_checked_at")))
    return rows


def set_draft_backup_links(draft: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    set_nested(draft, "__backup_links__", list(rows or [])[:MAX_BACKUP_LINKS])


def draft_share_urls(draft: dict[str, Any]) -> list[str]:
    """草稿的完整链接列表：主链接在首位，顺序即转存优先级。"""
    urls = [str(get_nested(draft, "shareurl") or "").strip()]
    urls += [str(x.get("url") or "").strip() for x in draft_backup_links(draft)]
    return list(dict.fromkeys(x for x in urls if x))


def same_drive_type(main_url: str, url: str) -> bool:
    main = str(main_url or "").strip()
    if not main:
        return True
    main_drive_type = AdapterRegistry.detect_drive_type(main)
    drive_type = AdapterRegistry.detect_drive_type(str(url or "").strip())
    if main_drive_type is None or drive_type is None:
        return False
    return str(main_drive_type) == str(drive_type)


def seed_task_draft(fields: list[dict[str, Any]], source: dict[str, Any] | None = None) -> dict[str, Any]:
    """任务草稿种子：在平铺str/bool 字段之外，额外回显多链接与主链接校验状态。"""
    draft = flatten_seed(fields, source)
    item = dict(source or {})
    active = str(get_nested(draft, "shareurl") or "").strip()
    links = [x for x in (item.get("shareurls") or []) if isinstance(x, dict) and str(x.get("url") or "").strip()]
    active_row = next((x for x in links if str(x.get("url") or "").strip() == active), None)
    set_nested(draft, "__main_link_status__", str((active_row or {}).get("status") or "unknown"))
    set_nested(draft, "__main_link_reason__", (active_row or {}).get("reason") or None)
    # 主链接已换盘时直接丢弃异盘历史链接，否则保存时会被同盘校验直接拒绝
    set_draft_backup_links(
        draft,
        [
            new_backup_link(
                str(x.get("url") or "").strip(),
                status=x.get("status"),
                reason=x.get("reason"),
                last_checked_at=x.get("last_checked_at"),
            )
            for x in links
            if str(x.get("url") or "").strip() != active and same_drive_type(active, str(x.get("url") or ""))
        ],
    )
    return draft


def prune_draft_backup_links(draft: dict[str, Any]) -> int:
    """主链接变更后清理重复与异盘备用链接，返回丢弃数量。"""
    main = str(get_nested(draft, "shareurl") or "").strip()
    rows = draft_backup_links(draft)
    kept = [x for x in rows if x["url"] != main and same_drive_type(main, x["url"])]
    set_draft_backup_links(draft, kept)
    return len(rows) - len(kept)


def share_links_label(draft: dict[str, Any]) -> str:
    rows = draft_backup_links(draft)
    if not rows:
        return "无备用链接"
    ok = len([x for x in rows if x["status"] == "ok"])
    invalid = len([x for x in rows if x["status"] == "invalid"])
    return f"{len(rows)} 条 · 可用 {ok} · 失效 {invalid}"


def parse_scalar(text: str, field_type: str) -> Any:
    raw = str(text or "").strip()
    if field_type == "str":
        return raw
    if field_type == "int":
        if not raw:
            return None
        return int(raw)
    if field_type == "float":
        if not raw:
            return None
        return float(raw)
    if field_type == "bool":
        return raw.lower() in {"1", "true", "yes", "y", "on", "是", "启用"}
    if field_type == "list":
        if not raw:
            return []
        return [x for x in [i.strip() for i in raw.replace("\n", ",").split(",")] if x]
    if field_type == "json":
        if not raw:
            return {}
        import json

        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("JSON 必须是对象")
        return value
    return raw


def field_prompt(meta: dict[str, Any]) -> str:
    label = str(meta.get("label") or meta.get("key") or "字段")
    field_type = str(meta.get("type") or "str")
    if field_type == "list":
        return f"请输入 {label}，多个值用逗号或换行分隔。留空可清空。"
    if field_type == "json":
        return f"请输入 {label}，内容必须是 JSON 对象。留空可清空。"
    if field_type == "int":
        return f"请输入 {label}，需要是整数。留空可清空。"
    if field_type == "float":
        return f"请输入 {label}，需要是数字。留空可清空。"
    return f"请输入 {label}。留空可清空。"


def editor_title(kind: str, target_id: int | None = None) -> str:
    if kind == "task":
        return f"编辑任务 #{target_id}" if target_id else "新建任务"
    if kind == "sync":
        return f"编辑同步 #{target_id}" if target_id else "新建同步任务"
    return f"编辑账号 #{target_id}" if target_id else "新建账号"


def sync_task_name_list(options: list[dict[str, Any]], uids: list[str]) -> list[str]:
    name_map = {str(item.get("uid") or ""): str(item.get("name") or item.get("uid") or "") for item in options}
    return [name_map.get(str(uid), str(uid)) for uid in uids if str(uid).strip()]


def drama_task_name_list(options: list[dict[str, Any]], uids: list[str]) -> list[str]:
    name_map = {str(item.get("task_uid") or ""): str(item.get("taskname") or item.get("task_uid") or "") for item in options}
    return [name_map.get(str(uid), str(uid)) for uid in uids if str(uid).strip()]


def local_parent_path(path: str) -> str:
    normalized = str(path or "").strip().replace("\\", "/").strip("/")
    if not normalized:
        return ""
    if "/" not in normalized:
        return ""
    return normalized.rsplit("/", 1)[0]


def remote_parent_path(path: str) -> str:
    normalized = str(path or "").strip() or "/"
    normalized = "/" + "/".join([p for p in normalized.split("/") if p])
    if normalized == "/":
        return "/"
    parts = [p for p in normalized.split("/") if p]
    if len(parts) <= 1:
        return "/"
    return "/" + "/".join(parts[:-1])


def normalize_task_save_subdir(value: str, *, strict: bool = True) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("子目录名不能为空")
    if strict and ("/" in raw or "\\" in raw):
        raise ValueError("子目录名只支持单级目录，不要包含 / 或 \\")
    cleaned = raw.replace("\\", " ").replace("/", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        raise ValueError("子目录名不能为空")
    if cleaned in {".", ".."}:
        raise ValueError("子目录名不合法")
    return cleaned[:120]


def join_remote_subdir(path: str, subdir: str) -> str:
    base = str(path or "").strip() or "/"
    base = "/" + "/".join([p for p in base.split("/") if p])
    name = normalize_task_save_subdir(subdir, strict=False)
    return f"{base.rstrip('/')}/{name}" if base != "/" else f"/{name}"


def suggest_taskname_from_share_text(text: str, shareurl: str, latest_video_name: str | None = None) -> str:
    candidate = str(text or "").strip()
    if shareurl:
        candidate = candidate.replace(str(shareurl).strip(), " ")
    candidate = re.sub(r"https?://[^\s]+", " ", candidate)
    candidate = re.sub(r"(提取码|访问码|密码|pwd|password)[：:\s#-]*[A-Za-z0-9]{4,8}", " ", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"[（(][A-Za-z0-9]{4}[)）]", " ", candidate)
    candidate = re.sub(r"\s+", " ", candidate).strip(" -_|,，:：")
    if len(candidate) >= 2:
        return candidate[:120]
    latest_name = str(latest_video_name or "").strip()
    if latest_name:
        fallback, _ext = os.path.splitext(latest_name)
        return (fallback or latest_name)[:120]
    return ""


def preferred_task_id_from_session(scene: str, context: dict[str, Any]) -> int | None:
    if scene in {"task_detail", "task_editor"}:
        return int(context.get("task_id") or context.get("target_id") or 0) or None
    if scene in {"search", "search_results", "tmdb_results"}:
        return int(context.get("replace_task_id") or 0) or None
    return None


def short_link_text(value: str, limit: int = 56) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def task_shareurl(shareurl: str, fid: str | None = None) -> str:
    raw = str(shareurl or "").strip()
    target_fid = str(fid or "").strip()
    if not raw:
        return raw
    if "yun.139.com" in raw or "caiyun.139.com" in raw:
        head, sep, frag = raw.partition("#")
        if sep:
            frag_path, frag_query = (frag.split("?", 1) + [""])[:2]
            pairs = [p for p in frag_query.split("&") if p and not p.startswith("fid=")]
            if target_fid and target_fid not in ("0", "root"):
                pairs.append(f"fid={target_fid}")
            next_frag = frag_path if not pairs else f"{frag_path}?{'&'.join(pairs)}"
            return f"{head}#{next_frag}".strip()
        head = re.sub(r"([?&])fid=[^&#]*", r"\1", head)
        head = re.sub(r"[?&]+$", "", head)
        head = re.sub(r"\?&", "?", head)
        if target_fid and target_fid not in ("0", "root"):
            head = f"{head}{'&' if '?' in head else '?'}fid={target_fid}"
        return head.strip()
    if not target_fid or target_fid == "0":
        match = re.search(r".*s/[a-zA-Z0-9\-_]+(\?[^#]*)?", raw)
        return str(match.group(0) if match else raw.split("#")[0]).strip()
    if target_fid in raw:
        match = re.search(rf".*/{re.escape(target_fid)}[^/]*", raw)
        if match:
            return str(match.group(0) or "").strip() or raw
    return f"{raw.split('#')[0]}#/list/share/{target_fid}"


def extract_task_share_fid(shareurl: str) -> str | None:
    raw = str(shareurl or "").strip()
    if not raw:
        return None
    match_query = re.search(r"(?:\?|&)fid=([^&#]+)", raw)
    if match_query:
        fid = str(match_query.group(1) or "").strip()
        if fid and fid not in ("0", "root"):
            return fid
    match_hash = re.search(r"#/list/share/([a-zA-Z0-9]{6,64})", raw)
    if match_hash:
        return str(match_hash.group(1) or "").strip() or None
    match_tail = re.search(r"/([a-fA-F0-9]{32})-?[^/]*$", raw)
    if match_tail:
        return str(match_tail.group(1) or "").strip() or None
    return None


def share_folder_label(shareurl: str, stack: list[dict[str, Any]] | None = None) -> str:
    parts = [str((item or {}).get("name") or "").strip() for item in (stack or []) if str((item or {}).get("name") or "").strip()]
    path = "/" + "/".join(parts) if parts else "/"
    fid = str(((stack or [])[-1] or {}).get("pdir_fid") or "").strip() if stack else str(extract_task_share_fid(shareurl) or "").strip()
    return f"{path} · {fid}" if fid else f"根目录 ({path})"


def startfid_label_from_item(item: dict[str, Any] | None) -> str:
    payload = dict(item or {})
    name = str(payload.get("file_name") or payload.get("name") or "").strip()
    fid = str(payload.get("fid") or "").strip()
    if name and fid:
        return f"{name} · {fid}"
    if name:
        return name
    return fid or "-"


def tmdb_binding_label(draft: dict[str, Any]) -> str:
    tmdb_id_raw = get_nested(draft, "tmdb_id")
    media_type = str(get_nested(draft, "tmdb_media_type") or "").strip()
    try:
        tmdb_id = int(tmdb_id_raw or 0)
    except Exception:
        tmdb_id = 0
    if tmdb_id <= 0 or not media_type:
        return "未绑定"
    title = str(get_nested(draft, "__tmdb_title__") or "").strip()
    if title:
        return f"{title} [{media_type} #{tmdb_id}]"
    return f"{media_type} #{tmdb_id}"


def magic_rule_brief(item: dict[str, Any]) -> str:
    key = str(item.get("key") or "").strip()
    label = str(item.get("label") or "").strip()
    return f"{label}（{key}）" if label else key


def magic_rule_binding_label(draft: dict[str, Any]) -> str:
    current = str(get_nested(draft, "__magic_rule_label__") or "").strip()
    if current:
        return current
    pattern = str(get_nested(draft, "pattern") or "").strip()
    replace = str(get_nested(draft, "replace") or "").strip()
    if not pattern and not replace:
        return "未选择"
    if pattern.startswith("$"):
        return pattern
    return "手动填写"


def display_datetime(value: Any) -> str:
    if value in (None, ""):
        return "-"
    raw = str(value).strip()
    if not raw:
        return "-"
    number: float | None = None
    try:
        number = float(raw)
    except (ValueError, TypeError):
        number = None
    if number is not None and number > 0:
        try:
            ts = number / 1000.0 if number > 1e12 else number
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError, OverflowError, OSError):
            return raw
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return raw


def is_video_preview_item(item: dict[str, Any]) -> bool:
    name = str(item.get("file_name") or item.get("name") or "").strip().lower()
    return bool(re.search(r"\.(mp4|mkv|mov|m4v|avi|mpeg|ts|flv|wmv|webm|cas)$", name))

