"""R2-91: 统一规范 FastAPI JSON 响应中的 naive UTC ISO-8601 时间字符串，追加 `Z` 后缀避免前端误按本地时区解析（早 8 小时）。"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

from fastapi.responses import JSONResponse

# 仅匹配形如 "2026-11-28T05:59:08" 或 "2026-11-28T05:59:08.123456" 且不带 Z / ±HH:MM 的裸 ISO 时间串
_NAIVE_ISO_DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?$")


def ensure_utc_iso(dt: datetime | str | None) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        text = dt.strip()
        if not text:
            return text
        if _NAIVE_ISO_DT_RE.match(text):
            return f"{text}Z"
        return text
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_naive_utc_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        if len(obj) >= 19 and len(obj) <= 26 and "T" in obj and _NAIVE_ISO_DT_RE.match(obj):
            return f"{obj}Z"
        return obj
    if isinstance(obj, dict):
        changed = False
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            nv = normalize_naive_utc_strings(v)
            if nv is not v:
                changed = True
            out[k] = nv
        return out if changed else obj
    if isinstance(obj, list):
        changed = False
        out_list: list[Any] = []
        for item in obj:
            ni = normalize_naive_utc_strings(item)
            if ni is not item:
                changed = True
            out_list.append(ni)
        return out_list if changed else obj
    return obj


class UTCJSONResponse(JSONResponse):
    """默认响应类：在序列化为 JSON 字节前为所有无时区后缀的 UTC ISO 时间补齐 `Z`。"""

    def render(self, content: Any) -> bytes:
        return super().render(normalize_naive_utc_strings(content))
