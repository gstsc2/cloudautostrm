"""Telegram Bot 处理器纯辅助函数与表单字段元数据常量（无状态，供各领域 Mixin 复用）。"""

from __future__ import annotations

import os
import re
from contextlib import nullcontext
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.services.resource_share_identity import collect_tmdb_suggestion_match_names
from app.services.telegram_bot.actions import MAX_BACKUP_LINKS, _extract_share_fid
from app.services.title_match import parse_title, title_matches_names


TASK_FIELDS: list[dict[str, Any]] = [
    {"key": "task_type", "label": "任务类型", "type": "enum", "options": ["drama", "offline"], "default": "drama", "editor": False},
    {"key": "taskname", "label": "任务名称", "type": "str", "default": ""},
    {"key": "shareurl", "label": "分享链接", "type": "str", "default": ""},
    {"key": "__share_links__", "label": "备用链接", "type": "action", "default": "", "display_key": "__share_links_label__", "transient": True},
    {"key": "__share_folder__", "label": "链接内目录", "type": "action", "default": "", "display_key": "__share_folder_label__", "transient": True},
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
    if item.get("__share_auto__"):
        draft["__share_auto__"] = dict(item["__share_auto__"])
    if item.get("__share_folder_path__"):
        draft["__share_folder_path__"] = item["__share_folder_path__"]
    if item.get("__tmdb_title__"):
        draft["__tmdb_title__"] = item["__tmdb_title__"]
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


_SHARE_METADATA = (
    "评分", "类型", "地区", "语言", "主演", "导演", "简介", "剧情", "链接", "投稿人", "投稿",
    "大小", "容量", "体积", "画质", "分辨率", "格式", "字幕", "音轨", "标签", "群组", "频道", "声明", "点击跳转",
)
_SHARE_TITLE_PREFIX = re.compile(r"^(?:名称|片名|剧名|资源名称|电影|剧集|标题|动漫|综艺)\s*[：:]")
_SHARE_LEADING = re.compile(r"^(?:(?![（(](?:19|20)[0-9]{2}[)）]|\[tmdbid=)[\W_])+", re.I)
_SHARE_TITLE_END = re.compile(r"[✨🌟📽🌎🗣👥📖🔗🐱🎬]|(?:评分|类型|地区|简介)\s*[：:]")
_SHARE_NOISE = re.compile(
    r"夸克(?:云盘)?|光鸭(?:云盘)?|Guangya|Quark|115|123(?:云盘|盘)?|天翼(?:云盘)?|移动(?:云盘)?|百度|阿里(?:云盘)?|迅雷(?:云盘)?|UC|网盘|"
    r"链接|分享|备用|主链|地址|点击跳转|秒传|"
    r"4K|2160p|1080p|BluRay|REMUX|HDR10|HDR|DV|Dolby|Atmos|DTSHD|DTS|MA|HEVC|H265|x265|WEBDL|AAC|FLAC",
    re.IGNORECASE,
)


def suggest_taskname_from_share_text(text: str, shareurl: str, latest_video_name: str | None = None) -> str:
    for line in str(text or "").splitlines():
        line = re.sub(r"(?:https?://|magnet:\?)\S+", " ", line, flags=re.IGNORECASE)
        if shareurl:
            line = line.replace(shareurl, " ")
        line = re.sub(r"(?:提取码|访问码|密码|pwd|password)[：:\s#-]*[A-Za-z0-9]{4,8}", " ", line, flags=re.IGNORECASE)
        line = re.sub(r"[（(](?!(?:19|20)[0-9]{2}[)）])[A-Za-z0-9]{4}[)）]", " ", line)
        line = _SHARE_LEADING.sub("", line)
        if not line or line.startswith(_SHARE_METADATA):
            continue
        line = _SHARE_LEADING.sub("", _SHARE_TITLE_PREFIX.sub("", line))
        candidate = _SHARE_TITLE_END.split(line, maxsplit=1)[0]
        candidate = re.sub(r"\s+", " ", candidate)
        candidate = re.sub(r"(?:[^\w)）\]]|_)+$", "", candidate)
        if not _TMDB_PATH_TAG.search(candidate):
            candidate = candidate.rstrip(" ]")
        compact = re.sub(r"[\W_]+", "", candidate)
        if len(candidate) >= 2 and _SHARE_NOISE.sub("", compact):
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


_TMDB_PATH_TAG = re.compile(r"\[tmdbid=(\d+)\]", re.I)
_POST_YEAR = re.compile(r"(?<![A-Za-z0-9])(?:19|20)\d{2}(?![A-Za-z0-9])")


def clean_share_title(title: str) -> str:
    return _TMDB_PATH_TAG.sub("", title).strip()


def share_identity_matches(title: str, name: str, year: Any, path: str, tmdb_id: int,
                           media_type: str = "movie", aliases=(), season_years=()) -> bool:
    from app.services.drama_content_guard import _looks_like_obfuscated_name

    if any(int(tag) != tmdb_id for tag in _TMDB_PATH_TAG.findall(f"{path} {title} {name}")):
        return False
    title = clean_share_title(title or "")
    parsed = parse_title(title)
    if year and str(year).isdigit():
        # 电影的首映和公映可能跨年。剧集年份须与首播年或对应季的播出年一致。
        for token in _POST_YEAR.findall(title):
            delta = int(token) - int(year)
            if media_type == "tv":
                if delta and (parsed.season, int(token)) not in season_years:
                    return False
            elif abs(delta) > 1:
                return False
    if not title or title == "Telegram 捕获资源":
        return True
    names = [name, *([aliases] if isinstance(aliases, str) else aliases or ())]
    if title_matches_names(title, names):
        return True
    # 保留分隔符信号（parse_title 会消去点和连字符），混排首字母须与其余汉字对齐。
    cleaned = parsed.subjects[0] if parsed.subjects else title
    if _looks_like_obfuscated_name(cleaned) or re.search(r"(?:[\u4e00-\u9fff][.-]){2}[\u4e00-\u9fff]", title):
        return True
    if re.fullmatch(r"[\u4e00-\u9fff]+[A-Za-z][\u4e00-\u9fff]+", cleaned):
        pattern = re.sub(r"[A-Za-z]", "[\u4e00-\u9fff]", cleaned)
        return any(re.fullmatch(pattern, n) for n in names if n)
    return False


def _cached_season_years(db, tmdb_id):
    from sqlalchemy import select

    from app.models.tmdb_media_cache import TMDBMediaCache
    from app.services.monitor_organize.identify import _season_years
    from app.services.tmdb_cache import _decode_row_payload

    row = db.scalar(select(TMDBMediaCache).where(
        TMDBMediaCache.tmdb_id == tmdb_id, TMDBMediaCache.media_type == "tv",
    ).order_by(TMDBMediaCache.updated_at.desc()).limit(1))
    return _season_years(_decode_row_payload(row, media_type="tv")[0]) if row else ()


def share_binding(db, title, path, *, managed, name, year, tmdb_id, media_type, aliases=(), post_title=""):
    """统一生成整组绑定字段，手选目录保持原样。"""
    if not name or type(tmdb_id) is not int or tmdb_id <= 0 or media_type not in ("movie", "tv"):
        return None
    titles = {title, post_title} - {""}
    if titles:
        with db.no_autoflush:
            names = collect_tmdb_suggestion_match_names(
                lambda: nullcontext(db), keyword=name, tmdb_id=tmdb_id, media_type=media_type,
            )
            names.extend([aliases] if isinstance(aliases, str) else aliases or ())
            seasons = _cached_season_years(db, tmdb_id) if media_type == "tv" and any(
                _POST_YEAR.search(t) for t in titles
            ) else ()
    else:
        names, seasons = [], ()
    if not all(share_identity_matches(t, name, year, path, tmdb_id, media_type, names, seasons)
               for t in titles or ("",)):
        return None
    name = clean_share_title(name)
    if not name:
        return None
    standard = f"{name} ({year})" if year and str(year) not in name else name
    if managed and not _TMDB_PATH_TAG.search(path):
        segment = re.sub(r"[/\\\x00-\x1f\x7f-\x9f]", "", standard).replace("..", "").strip(" .")
        if not segment:
            return None
        path = f"{path.rstrip('/')}/{segment} [tmdbid={tmdb_id}]"
    return dict(taskname=standard, tmdb_id=tmdb_id, tmdb_media_type=media_type, savepath=path)


def clear_share_autofill(draft: dict[str, Any]) -> None:
    """只撤回仍与上次自动填写值相同的字段，保留用户后续选择。"""
    auto = draft.pop("__share_auto__", {})
    same_binding = all(draft.get(k) == auto[k] for k in ("tmdb_id", "tmdb_media_type") if k in auto)
    for key in ("taskname", "savepath", "tmdb_id", "tmdb_media_type", "__tmdb_title__"):
        if key not in auto or draft.get(key) != auto[key]:
            continue
        if same_binding or key in ("taskname", "savepath"):
            draft[key] = None if key == "tmdb_id" else ""


def reconcile_share_autofill(draft: dict[str, Any]) -> None:
    auto = draft.get("__share_auto__") or {}
    if not auto:
        return
    if auto.get("shareurl") != draft.get("shareurl"):
        clear_share_autofill(draft)
        draft.pop("__share_folder_path__", None)
        return
    tid = auto.get("tmdb_id")
    if not tid:
        return
    if tid != draft.get("tmdb_id") or auto.get("tmdb_media_type") != draft.get("tmdb_media_type"):
        # 用户已手动重选，清除旧的自动标题和路径。
        clear_share_autofill(draft)
        return
    if any(int(tag) != tid for tag in _TMDB_PATH_TAG.findall(draft.get("savepath") or "")):
        clear_share_autofill(draft)


def task_shareurl(shareurl: str, fid: str | None = None) -> str:
    raw = str(shareurl or "").strip()
    target = str(fid or "").strip()
    if not raw:
        return raw
    if target in ("0", "root", "/"):
        target = ""
    parsed = urlsplit(raw)
    path, query, fragment = parsed.path, parsed.query, parsed.fragment
    if target and re.fullmatch(r"[A-Za-z0-9]{4,8}", fragment):
        key = "password" if AdapterRegistry.detect_drive_type(raw) == "115" else "pwd"
        if not re.search(r"(?:^|&)(?:pwd|password|receive_code)=", query, re.I):
            query = f"{query}&{key}={fragment}" if query else f"{key}={fragment}"
    is_mobile = parsed.hostname in ("yun.139.com", "caiyun.139.com", "mcloud.139.com")
    is_telecom = "cloud.189.cn" in parsed.netloc and fragment.startswith(("/t/", "/s/"))
    if is_mobile or is_telecom:
        head, _, tail = fragment.partition("?")
        pairs = [(k, v) for k, v in parse_qsl(tail if fragment else query, keep_blank_values=True) if k.lower() != "fid"]
        if target:
            pairs.append(("fid", target))
        if fragment:
            fragment = head + ("?" + urlencode(pairs) if pairs else "")
        else:
            query = urlencode(pairs)
    else:
        if "/folder/" in path or parsed.hostname in ("alipan.com", "www.alipan.com", "aliyundrive.com", "www.aliyundrive.com"):
            path = path.split("/folder/", 1)[0]
            if target:
                path += "/folder/" + target
                target = ""
        if re.search(r"(?:^|&)fid=", query, re.I):
            pairs = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k.lower() != "fid"]
            if target:
                pairs.append(("fid", target))
                target = ""
            query = urlencode(pairs)
        if fragment.startswith(("/list/share/", "/share/")):
            fragment = ""
        if target:
            fragment = "/list/share/" + target
    return urlunsplit((parsed.scheme, parsed.netloc, path, query, fragment))


def extract_task_share_fid(shareurl: str) -> str | None:
    return _extract_share_fid(shareurl)


def share_folder_label(
    shareurl: str, stack: list[dict[str, Any]] | None = None, folder_path: str | None = None,
) -> str:
    parts = []
    for item in stack or []:
        name = str((item or {}).get("name") or "").strip()
        if name and name != str(item.get("pdir_fid") or ""):
            parts.append(name)
    if parts:
        return "/" + "/".join(parts)
    if folder_path and folder_path.strip():
        return folder_path.strip()
    fid = (stack[-1] or {}).get("pdir_fid") if stack else None
    if extract_task_share_fid(shareurl) or fid not in (None, "", 0, "0", "root"):
        return "已选子目录"
    return "根目录 (/)"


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

