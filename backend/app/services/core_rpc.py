"""HTTP response decoding for the internal Core client."""
import logging
from typing import Any, NoReturn

import requests

from app.core.errors import ApiError

logger = logging.getLogger(__name__)


def _raise_from_core_response(resp: requests.Response, *, feature: str) -> NoReturn:
    data: dict[str, Any] = {}
    try:
        parsed = resp.json() if resp.content else {}
        if isinstance(parsed, dict):
            data = parsed
    except (TypeError, ValueError) as exc:
        logger.debug("core_client parse error response failed feature=%s err=%s", feature, exc)
    default_code = "CORE_ENGINE_UNAVAILABLE" if resp.status_code >= 500 else "INTERNAL_ERROR"
    err_code = str(data.get("code") or default_code).strip() or default_code
    err_msg = str(data.get("message") or f"{feature}失败（核心边车返回 HTTP {resp.status_code}）").strip()
    raise ApiError(
        code=err_code,
        message=err_msg,
        http_status=int(resp.status_code),
        detail=data.get("detail"),
    )


def _extract_health_error(data: dict[str, Any]) -> str:
    rp = data.get("reverse_proxy") if isinstance(data.get("reverse_proxy"), dict) else {}
    rp_err = str(rp.get("last_error") or "").strip()
    if data.get("dl2_enabled") is False:
        return "DL2_ENABLED=0"
    if rp_err:
        return f"反代异常：{rp_err[:100]}"
    if rp.get("enabled"):
        return str(rp.get("note") or "可选反代监听异常")[:100]
    return "unhealthy"
