"""US-P1-06: 全仓唯一网盘类型别名归一化真相源。

供 resource_search / resource_search_providers / resource_search_builtin /
resource_share_identity / subscription_discovery / drama_share_autoupdate 统一复用，
避免 189/139/alipan/123pan/pan115 等别名在不同模块语义分裂。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

DRIVE_TYPE_ALIAS_MAP: dict[str, str] = {
    "115": "115",
    "pan115": "115",
    "cloud115": "115",
    "123": "123pan",
    "pan123": "123pan",
    "123pan": "123pan",
    "189": "cloud189",
    "tianyi": "cloud189",
    "cloud189": "cloud189",
    "139": "cloud139",
    "yidong": "cloud139",
    "mobile": "cloud139",
    "caiyun": "cloud139",
    "cloud139": "cloud139",
    "ali": "aliyun",
    "alipan": "aliyun",
    "aliyundrive": "aliyun",
    "aliyun": "aliyun",
    "bd": "baidu",
    "baidupan": "baidu",
    "baidu": "baidu",
    "quark": "quark",
    "uc": "uc",
    "xl": "xunlei",
    "xunlei": "xunlei",
    "gy": "guangya",
    "guangya": "guangya",
    "magnet": "magnet",
}

KNOWN_DRIVE_TYPES: frozenset[str] = frozenset(
    {
        "quark",
        "115",
        "123pan",
        "cloud189",
        "cloud139",
        "baidu",
        "uc",
        "aliyun",
        "xunlei",
        "guangya",
        "magnet",
    }
)

SUPPORTED_CLOUD_TYPES: set[str] = set(DRIVE_TYPE_ALIAS_MAP.keys())


def normalize_drive_type(value: str | None) -> str | None:
    """将任意网盘简称/别名归一化为全仓标准 drive_type（空值返回 None）。"""
    v = str(value or "").strip()
    if not v:
        return None
    k = v.lower()
    return DRIVE_TYPE_ALIAS_MAP.get(k, k)


def drive_type_aliases_for(value: str | None) -> set[str]:
    """返回指定网盘类型对应的全部同族别名集合（含标准值本身）。"""
    norm = normalize_drive_type(value)
    if not norm:
        return set()
    aliases = {k for k, v in DRIVE_TYPE_ALIAS_MAP.items() if v == norm}
    aliases.add(norm)
    return aliases


def detect_or_normalize_drive_type(raw_type: str | None, share_url: str | None = None) -> str | None:
    """优先归一化显式网盘标识；若未命中已知网盘，再回退按分享链接 URL 推断。"""
    norm = normalize_drive_type(raw_type)
    if norm in KNOWN_DRIVE_TYPES:
        return norm
    url = str(share_url or "").strip()
    if not url:
        return None
    if url.lower().startswith("magnet:?"):
        return "magnet"
    try:
        from app.extensions.adapters.adapter_factory import AdapterFactory

        detected = AdapterFactory.get_drive_type_by_url(url)
        norm_det = normalize_drive_type(detected)
        if norm_det in KNOWN_DRIVE_TYPES:
            return norm_det
    except Exception as exc:
        logger.debug("detect_or_normalize_drive_type fallback skipped: %s", exc)
        return None
    return None
