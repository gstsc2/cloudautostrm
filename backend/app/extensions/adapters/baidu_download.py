"""百度网盘 filemetas 下载。BDUSS 仅用于百度会话，不向 CDN 转发。"""
from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from app.core.net_safety import is_same_origin, scrub_sensitive_text, validate_outbound_url
from app.core.playback_contract import DEFAULT_BAIDU_DOWNLOAD_UA, proxy_only_download_info
from app.extensions.adapters.base_adapter import AdapterProtocolError

logger = logging.getLogger(__name__)


def _error(reason: str, status: int | None = None) -> AdapterProtocolError:
    message = scrub_sensitive_text(f"百度下载 {reason}" + (" 鉴权失败" if reason == "auth_expired" else ""))
    if reason == "risk_control":
        logger.warning("%s", message)
    return AdapterProtocolError(message, reason=reason, status_code=status)


def _check_status(status: int, code: Any = 0) -> None:
    errno = str(code)
    if status == 401 or errno in {"-6", "110", "111"}:
        raise _error("auth_expired", status)
    if status == 429 or errno in {"-65", "31034", "9013"}:
        raise _error("rate_limited", status)
    if errno in {"-62", "31326"} or status == 403:
        raise _error("risk_control", status)
    if status == 404 or errno in {"-9", "31066"}:
        raise FileNotFoundError(scrub_sensitive_text("百度文件不存在"))
    if status >= 400 or errno != "0":
        raise _error("transient_or_risk", status)


def _validated_url(raw: str) -> str:
    parsed = urlsplit(raw)
    if parsed.username is not None or parsed.scheme != "https":
        raise _error("invalid_link")
    try:
        return validate_outbound_url(raw, allow_private_networks=False, allow_loopback=False, resolve_dns=True)
    except ValueError:
        raise _error("blocked_link") from None


class BaiduDownloadMixin:
    def _download_api(self, method: str, endpoint: str, params: dict[str, str]) -> dict[str, Any]:
        resp = self._request_with_retry(
            method, endpoint, session=self._session, attempts=1, raise_on_retry_exhausted=False,
            params={**params, "app_id": self._get_app_id(endpoint)},
            headers=self._get_headers(endpoint), allow_redirects=False,
        )
        status = resp.status_code
        if status in {401, 403, 404, 429}:
            _check_status(status)
        try:
            data = self._safe_json_dict(resp)
        except AdapterProtocolError as exc:
            reason = "risk_control" if exc.reason == "html_risk_page" else "invalid_response"
            raise _error(reason, status) from None
        _check_status(status, data.get("errno", data.get("error_code", 0)))
        if status != 200 or data.get("data", {}) is None:
            raise _error("invalid_response", status)
        return data

    def _download_filemeta(self, path: str) -> dict[str, Any]:
        from app.extensions.adapters.baidu_adapter import PAN_BAIDU_COM

        data = self._download_api("GET", f"{PAN_BAIDU_COM}/api/filemetas", {
            "target": json.dumps([path], ensure_ascii=False), "dlink": "1", "web": "5", "origin": "dlna",
        })
        rows = data.get("info")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise _error("invalid_response", 200)
        item = rows[0]
        _check_status(200, item.get("errno", item.get("error_code", 0)))
        if not isinstance(item.get("dlink"), str) or not item["dlink"].strip():
            raise _error("missing_dlink", 200)
        return item

    def _download_location(self, dlink: str) -> str:
        from app.extensions.adapters.baidu_adapter import PAN_BAIDU_COM

        url = _validated_url(dlink)
        same_origin = is_same_origin(PAN_BAIDU_COM, url)
        # 切换源时使用无账号 Cookie 的会话。只探测一个字节，禁止自动跳转。
        with self._request_with_account_proxy(
            "GET", url, session=self._session if same_origin else None,
            headers={"User-Agent": DEFAULT_BAIDU_DOWNLOAD_UA, "Range": "bytes=0-0", "Accept-Encoding": "identity"},
            stream=True, allow_redirects=False, timeout=15,
        ) as resp:
            status = resp.status_code
            if status in {301, 302, 303, 307, 308} and resp.headers.get("Location"):
                return _validated_url(urljoin(url, resp.headers["Location"]))
            if status == 429:
                raise _error("rate_limited", status)
            mime = resp.headers.get("Content-Type", "").lower()
            if "html" in mime or status == 403:
                raise _error("risk_control", status)
            # 带 Cookie 取得的 200 不证明 CDN 可匿名访问。过期 CDN 404 也不代表源文件不存在。
            if (not same_origin and status in {200, 206}
                    and mime.startswith(("video/", "audio/", "application/octet-stream"))):
                return url
            raise _error("invalid_link_response", status)

    def get_download_info_by_fid(
        self, file_id: str, user_agent: str = "", file_size: int | None = None,
    ) -> dict[str, Any]:
        if not self._bduss or self._session is None:
            raise _error("auth_expired")
        fid = str(file_id or "").strip()
        if not fid.startswith("/") and not fid.isdecimal():
            raise _error("invalid_fid")
        try:
            path = fid if fid.startswith("/") else self._resolve_fid_to_path(fid, for_download=True)
        except requests.RequestException:
            raise _error("transient_or_risk") from None
        except (FileNotFoundError, ValueError, TypeError, AttributeError):
            # 既有目录遍历有深度上限，遍历未命中不能视为上游确认删除。
            raise _error("path_unresolved") from None
        if not isinstance(path, str) or not path.startswith("/") or path == "/":
            raise _error("invalid_path")
        try:
            item = self._download_filemeta(path)
            url = self._download_location(item["dlink"])
            expiry = item.get("expire")
            return proxy_only_download_info(
                fid=fid, url=url, size=item.get("size") or file_size or 0,
                ua=DEFAULT_BAIDU_DOWNLOAD_UA, api_source="baidu_filemetas_dlink",
                expires_at=self.parse_remote_timestamp_s(expiry) if expiry is not None else None,
            )
        except requests.RequestException:
            raise _error("transient_or_risk") from None
        except (ValueError, TypeError, OverflowError):
            raise _error("invalid_or_expired_link") from None

    def get_download_url_by_fid(self, file_id: str, user_agent: str = "", **_kw: Any) -> str:
        return self.get_download_info_by_fid(file_id, user_agent)["url"]

    def resolve_download_by_path(self, file_path: str, user_agent: str = "") -> dict[str, Any]:
        return self.get_download_info_by_fid("/" + file_path.lstrip("/"), user_agent)
