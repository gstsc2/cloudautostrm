"""迅雷原文件下载契约。控制面认证，数据面使用独立的下载 UA。"""
from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

import requests

from app.core.net_safety import scrub_sensitive_text
from app.core.playback_contract import DEFAULT_XUNLEI_DOWNLOAD_UA, proxy_only_download_info
from app.extensions.adapters.base_adapter import AdapterProtocolError

logger = logging.getLogger(__name__)


def _error(reason: str, status: int | None = None) -> AdapterProtocolError:
    message = scrub_sensitive_text(f"迅雷下载 {reason}" + (" 鉴权失败" if reason == "auth_expired" else ""))
    if reason == "risk_control":
        logger.warning("%s", message)
    return AdapterProtocolError(message, reason=reason, status_code=status)


class XunleiDownloadMixin:
    def _download_api(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        from app.extensions.adapters.xunlei_adapter import API_BASE

        if not self._ensure_tokens_valid():
            if not self._access_token or self._access_token_expire <= time.time():
                raise _error("auth_expired")
            raise _error("risk_control")
        for attempt in range(2):
            previous = self._access_token
            try:
                resp = self._request_with_retry(
                    "GET", f"{API_BASE}/drive/v1/files{path}",
                    params=params, session=self._session, allow_redirects=False,
                    attempts=1, raise_on_retry_exhausted=False,
                )
            except requests.RequestException:
                raise _error("transient_or_risk") from None

            status = resp.status_code
            if status == 404:
                raise FileNotFoundError(scrub_sensitive_text("迅雷文件不存在"))
            if status == 429:
                raise _error("rate_limited", status)
            if status == 401:
                data = {"error": "unauthenticated"}
            else:
                try:
                    data = self._safe_json_dict(resp)
                except AdapterProtocolError as exc:
                    reason = "risk_control" if exc.reason == "html_risk_page" else "invalid_response"
                    raise _error(reason, status) from None
            error = str(data.get("error") or "").lower()
            if error in {"unauthenticated", "invalid_token", "tokeninvalid"}:
                if attempt == 0:
                    # 同一账号的其他请求可能已完成轮转。沿用适配器的可重入锁和跨进程双检。
                    with self._token_lock:
                        if previous != self._access_token or self._refresh_access_token():
                            continue
                raise _error("auth_expired", status)
            if error == "file_not_found":
                raise FileNotFoundError(scrub_sensitive_text("迅雷文件不存在"))
            if error == "too_many_requests":
                raise _error("rate_limited", status)
            if "captcha" in error or status == 403:
                if "captcha" in error:
                    self._captcha_token_expire = 0  # 下一次正常请求交由 _ensure_tokens_valid 刷新
                raise _error("risk_control", status)
            if status != 200 or error or data.get("error_code") or data.get("data", {}) is None:
                raise _error("invalid_response", status)
            return data
        raise _error("auth_expired")

    def get_download_info_by_fid(
        self, file_id: str, user_agent: str = "", file_size: int | None = None,
    ) -> dict[str, Any]:
        fid = str(file_id or "").strip()
        if not fid or fid in {".", ".."} or "/" in fid:
            raise _error("invalid_fid")
        data = self._download_api("/" + quote(fid, safe=""), {"usage": "FETCH"})
        url = data.get("web_content_link")
        source = "xunlei_web_content_link"
        expiry = data.get("expire")
        if not url:
            source = "xunlei_media_origin"
            medias = data.get("medias")
            if isinstance(medias, list):
                for media in medias:
                    if not isinstance(media, dict) or media.get("is_origin") is not True:
                        continue
                    link = media.get("link")
                    if isinstance(link, dict) and link.get("url"):
                        url, expiry = link["url"], link.get("expire")
                        break
        if not isinstance(url, str) or not url.strip():
            raise _error("missing_original")
        ua = str(self.config.get("download_user_agent") or "").strip() or DEFAULT_XUNLEI_DOWNLOAD_UA
        try:
            return proxy_only_download_info(
                fid=fid, url=url, size=data.get("size") or file_size or 0, ua=ua, api_source=source,
                expires_at=self.parse_remote_timestamp_s(expiry) if expiry is not None else None,
            )
        except (ValueError, TypeError, OverflowError):
            raise _error("invalid_or_expired_link") from None

    def get_download_url_by_fid(self, file_id: str, user_agent: str = "", **_kw: Any) -> str:
        return self.get_download_info_by_fid(file_id, user_agent)["url"]

    def resolve_download_by_path(self, file_path: str, user_agent: str = "") -> dict[str, Any]:
        matches = self.get_fids([file_path], for_download=True)
        if not matches or not matches[0].get("fid"):
            # 目录单页未命中不能确认文件不存在。
            raise _error("path_unresolved")
        return self.get_download_info_by_fid(matches[0]["fid"], user_agent)
