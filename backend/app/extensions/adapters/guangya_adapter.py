# -*- coding: utf-8 -*-
from __future__ import annotations

import html
import json
import logging
import posixpath
import re
import threading
import time
from hashlib import md5
from secrets import token_hex
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import requests

from app.extensions.adapters.adapter_pagination import truncated_listing
from ._parts_a1b.guangya import collect
from ._parts_a1b.ownership import valid_id
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter, PaginationLimitError
from app.extensions.adapters.drive_auth import DriveAuthRequired
from app.extensions.adapters.guangya_protocol import (
    _clean_text,
    _deep_get,
    _extract_data,
    _extract_items,
    _extract_items_strict,
    _extract_message,
    _has_explicit_failure,
    _is_success,
    _normalize_phone_e164,
    _parse_account_json,
    _payload_summary,
    _to_bool,
    _to_int,
    generate_did,
    generate_traceparent,
)

logger = logging.getLogger(__name__)

_CONFIG_SAVER: Optional[Callable[[dict[str, Any] | str, Optional[str]], bool]] = None


def set_config_saver(saver: Optional[Callable[[dict[str, Any] | str, Optional[str]], bool]]) -> None:
    global _CONFIG_SAVER
    _CONFIG_SAVER = saver


class GuangyaClientLite:
    API_USERRES = "https://api.guangyapan.com/nd.bizuserres.s/v1"
    API_USERRES_V2 = "https://api.guangyapan.com/userres/v1"
    API_CLOUD = "https://api.guangyapan.com/nd.bizcloudcollection.s/v1"
    API_ASSETS = "https://api.guangyapan.com/assets/v1"
    API_ACCOUNT = "https://account.guangyapan.com/v1"
    WEB_ORIGIN = "https://www.guangyapan.com"
    USER_AGENT = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/147.0.0.0 Safari/537.36"
    )
    CLIENT_ID = "aMe-8VSlkrbQXpUR"

    def __init__(
        self,
        *,
        access_token: str = "",
        refresh_token: str = "",
        device_id: str = "",
        throttle_fn: Any = None,
        request_fn: Any = None,
        on_token_refreshed: Any = None,
        on_token_reused: Any = None,
        drive_type: str = "",
        account_name_getter: Callable[[], str | None] | None = None,
    ):
        self.token = _clean_text(access_token)
        self.refresh_token_value = _clean_text(refresh_token)
        self.token_expires_at: float | None = None
        self.device_id = _clean_text(device_id) or generate_did()
        self.device_sign = f"wdi10.{self.device_id}{token_hex(16)}"
        self._throttle_fn = throttle_fn
        self._request_fn = request_fn
        self._on_token_refreshed = on_token_refreshed
        self._on_token_reused = on_token_reused
        self._drive_type = _clean_text(drive_type)
        self._account_name_getter = account_name_getter
        self._refresh_lock = threading.Lock()
        self._session = requests.Session()
        self._session.headers.update(
            {
                "accept": "application/json, text/plain, */*",
                "content-type": "application/json",
                "did": self.device_id,
                "dt": "4",
                "origin": self.WEB_ORIGIN,
                "referer": f"{self.WEB_ORIGIN}/",
                "user-agent": self.USER_AGENT,
            }
        )
        self._update_auth_header()

    def _update_auth_header(self) -> None:
        if self.token:
            self._session.headers["authorization"] = f"Bearer {self.token}"
        else:
            self._session.headers.pop("authorization", None)

    def _account_headers(self, *, with_auth: bool = False) -> dict[str, str]:
        headers = {
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "origin": self.WEB_ORIGIN,
            "referer": f"{self.WEB_ORIGIN}/",
            "user-agent": self.USER_AGENT,
            "x-client-id": self.CLIENT_ID,
            "x-client-version": "0.0.1",
            "x-device-id": self.device_id,
            "x-device-model": "chrome%2F147.0.0.0",
            "x-device-name": "PC-Chrome",
            "x-device-sign": self.device_sign,
            "x-net-work-type": "NONE",
            "x-os-version": "MacIntel",
            "x-platform-version": "1",
            "x-protocol-version": "301",
            "x-provider-name": "NONE",
            "x-sdk-version": "9.0.2",
        }
        if with_auth and self.token:
            headers["authorization"] = f"Bearer {self.token}"
        return headers

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        retry_on_401: bool = True,
        timeout: int | float = 20,
        **kwargs,
    ) -> requests.Response:
        if retry_on_401 and self.refresh_token_value and self.token_expires_at and time.time() >= self.token_expires_at:
            self.refresh_token(failed_access_token=self.token or None, proactive=True)
        merged_headers = {"traceparent": generate_traceparent()}
        if headers:
            merged_headers.update(headers)
        used_token = self.token
        if url.endswith(("/restore_share", "/create_dir", "/rename", "/move_file")):
            retry_on_401 = False
            kwargs["allow_redirects"] = False
            if self._request_fn is not None:
                kwargs["idempotent"] = False
        if self._request_fn is not None:
            response = self._request_fn(method, url, session=self._session, headers=merged_headers, timeout=timeout, **kwargs)
        else:
            if self._throttle_fn is not None:
                self._throttle_fn()
            response = self._session.request(method=method, url=url, headers=merged_headers, timeout=timeout, **kwargs)
        if response.status_code == 401 and retry_on_401 and self.refresh_token_value:
            self.refresh_token(failed_access_token=used_token)
            merged_headers["traceparent"] = generate_traceparent()
            if self._request_fn is not None:
                response = self._request_fn(method, url, session=self._session, headers=merged_headers, timeout=timeout, **kwargs)
            else:
                if self._throttle_fn is not None:
                    self._throttle_fn()
                response = self._session.request(method=method, url=url, headers=merged_headers, timeout=timeout, **kwargs)
        response.raise_for_status()
        return response

    def _request_json(self, method: str, url: str, **kwargs) -> dict[str, Any]:
        response = self._request(method, url, **kwargs)
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError((response.text or "").strip()[:240] or "响应解析失败") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("响应格式异常")
        return payload

    def login_sms_init(self, phone_number: str, captcha_token: str | None = None) -> dict[str, Any]:
        e164 = _normalize_phone_e164(phone_number)
        body: dict[str, Any] = {
            "client_id": self.CLIENT_ID,
            "action": "POST:/v1/auth/verification",
            "device_id": self.device_id,
            "meta": {"username": e164, "phone_number": e164, "VERIFICATION_PHONE": e164},
        }
        headers = self._account_headers()
        headers["authorization"] = None
        if captcha_token:
            body["captcha_token"] = captcha_token
            headers["x-captcha-token"] = captcha_token
        response = self._session.post(f"{self.API_ACCOUNT}/shield/captcha/init", headers=headers, json=body, timeout=20)
        return _parse_account_json(response, "光鸭云盘：初始化短信会话失败")

    def login_sms_send(self, phone_number: str, captcha_token: str, target: str = "ANY") -> dict[str, Any]:
        e164 = _normalize_phone_e164(phone_number)
        headers = self._account_headers()
        if captcha_token:
            headers["x-captcha-token"] = captcha_token
        headers["authorization"] = None
        response = self._session.post(
            f"{self.API_ACCOUNT}/auth/verification",
            headers=headers,
            json={"phone_number": e164, "target": target, "client_id": self.CLIENT_ID},
            timeout=20,
        )
        return _parse_account_json(response, "光鸭云盘：发送短信验证码失败")

    def login_sms_verify(self, verification_id: str, verification_code: str) -> dict[str, Any]:
        headers = self._account_headers()
        headers["authorization"] = None
        response = self._session.post(
            f"{self.API_ACCOUNT}/auth/verification/verify",
            headers=headers,
            json={"verification_id": verification_id, "verification_code": verification_code, "client_id": self.CLIENT_ID},
            timeout=20,
        )
        return _parse_account_json(response, "光鸭云盘：短信验证码校验失败")

    def login_sms_signin(
        self,
        verification_code: str,
        verification_token: str,
        username: str,
        captcha_token: str = "",
    ) -> dict[str, Any]:
        del captcha_token  # 对齐 OpenList guangyapan：/v1/auth/signin 不携带 verification 阶段的 x-captcha-token
        headers = self._account_headers()
        headers["authorization"] = None
        response = self._session.post(
            f"{self.API_ACCOUNT}/auth/signin",
            headers=headers,
            json={
                "verification_code": verification_code,
                "verification_token": verification_token,
                "username": _normalize_phone_e164(username),
                "client_id": self.CLIENT_ID,
            },
            timeout=20,
        )
        payload = _parse_account_json(response, "光鸭云盘：短信登录失败")
        access_token = _clean_text(payload.get("access_token"))
        if access_token:
            self.token = access_token
            self._update_auth_header()
            expires_in = payload.get("expires_in")
            self.token_expires_at = time.time() + float(expires_in) if expires_in else None
            self.refresh_token_value = _clean_text(payload.get("refresh_token") or self.refresh_token_value)
        return payload

    def refresh_token(
        self,
        refresh_token: str | None = None,
        *,
        failed_access_token: str | None = None,
        proactive: bool = False,
    ) -> dict[str, Any]:
        with self._refresh_lock:
            # v2.38.2 P3-3 / v2.62.0 PB-16: 并发 401 与主动过期双检锁——前序线程已刷新出新 token 或延长有效期则直接复用
            if failed_access_token and self.token and self.token != failed_access_token:
                return {"access_token": self.token, "reused": True}
            if proactive and self.token and (not self.token_expires_at or time.time() < self.token_expires_at):
                return {"access_token": self.token, "reused": True}

            def _do_refresh(latest_cfg: dict[str, Any] | None) -> dict[str, Any]:
                if isinstance(latest_cfg, dict):
                    db_at = _clean_text(latest_cfg.get("access_token"))
                    db_rt = _clean_text(latest_cfg.get("refresh_token"))
                    db_did = _clean_text(latest_cfg.get("device_id"))
                    if db_at and (
                        (failed_access_token and db_at != failed_access_token)
                        or (not failed_access_token and db_at != self.token)
                    ):
                        self.token = db_at
                        if db_rt:
                            self.refresh_token_value = db_rt
                        if db_did:
                            self.device_id = db_did
                        self.token_expires_at = None
                        self._update_auth_header()
                        if callable(self._on_token_reused):
                            try:
                                self._on_token_reused()
                            except Exception as sync_exc:
                                logger.debug("[guangya] 复用令牌后内存同步跳过: %s", sync_exc)
                        return {
                            "access_token": self.token,
                            "refresh_token": self.refresh_token_value,
                            "reused": True,
                        }
                    if db_rt and not refresh_token and db_rt != self.refresh_token_value:
                        self.refresh_token_value = db_rt
                    if latest_cfg.get("__refresh_unknown_outcome__") or latest_cfg.get("__reauth_required__"):
                        raise RuntimeError(
                            str(latest_cfg.get("__reauth_reason__") or "光鸭单次刷新令牌结果未知，已停止自动重放，请重新授权")
                        )
                    if latest_cfg.get("__lock_timeout__"):
                        raise RuntimeError("光鸭令牌刷新锁竞争超时，请稍后重试")

                token = _clean_text(refresh_token or self.refresh_token_value)
                if not token:
                    raise RuntimeError("无可用的 refresh_token")
                acc_name = self._account_name_getter() if callable(self._account_name_getter) else None
                if self._drive_type and acc_name:
                    from app.extensions.runtime.adapter_credential_store import record_refresh_dispatch

                    if not record_refresh_dispatch(self._drive_type, acc_name, token):
                        raise RuntimeError("光鸭单次刷新令牌派发留痕落库失败，已中止外发刷新请求")
                headers = self._account_headers()
                headers["x-action"] = "401"
                headers["authorization"] = None
                try:
                    response = self._session.post(
                        f"{self.API_ACCOUNT}/auth/token",
                        headers=headers,
                        json={
                            "client_id": self.CLIENT_ID,
                            "grant_type": "refresh_token",
                            "refresh_token": token,
                        },
                        timeout=20,
                    )
                    response.raise_for_status()
                    payload = response.json()
                except Exception as exc:
                    if self._drive_type and acc_name:
                        from app.extensions.runtime.adapter_credential_store import record_refresh_unknown_outcome

                        record_refresh_unknown_outcome(
                            self._drive_type,
                            acc_name,
                            token,
                            reason=f"光鸭单次刷新令牌请求异常（{type(exc).__name__}），结果未知，已停止自动重放",
                        )
                    raise
                access_token = _clean_text(payload.get("access_token"))
                if access_token:
                    self.token = access_token
                    self._update_auth_header()
                    expires_in = payload.get("expires_in")
                    self.token_expires_at = time.time() + float(expires_in) if expires_in else None
                    self.refresh_token_value = _clean_text(payload.get("refresh_token") or token)
                    if callable(self._on_token_refreshed):
                        try:
                            self._on_token_refreshed(self.token, self.refresh_token_value, self.device_id)
                        except Exception as save_exc:
                            logger.debug("[guangya] 持久化刷新令牌回调失败: %s", save_exc)
                return payload

            if self._drive_type and callable(self._account_name_getter):
                from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

                acc_name = self._account_name_getter()
                with token_refresh_lock_context(self._drive_type, acc_name) as latest_cfg:
                    return _do_refresh(latest_cfg)
            return _do_refresh(None)

    def user_info(self) -> dict[str, Any]:
        headers = self._account_headers(with_auth=True)
        if not self.token:
            headers["authorization"] = None
        response = self._session.get(f"{self.API_ACCOUNT}/user/me", headers=headers, timeout=20)
        return _parse_account_json(response, "光鸭云盘：获取用户信息失败")

    def fs_files(
        self,
        parent_id: str | int | None = None,
        *,
        page: int = 0,
        page_size: int = 50,
        order_by: int = 0,
        sort_type: int = 0,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "parentId": "" if parent_id in (None, "", "0", "/", "root") else parent_id,
            "page": page,
            "pageSize": page_size,
            "orderBy": order_by,
            "sortType": sort_type,
        }
        return self._request_json("POST", f"{self.API_USERRES_V2}/file/get_file_list", json=data)

    def fs_create_dir(self, dir_name: str, parent_id: str | int | None = None) -> dict[str, Any]:
        data = {"dirName": dir_name, "parentId": "" if parent_id in (None, "", "0", "/", "root") else parent_id}
        try:
            return self._request_json("POST", f"{self.API_USERRES}/file/create_dir", json=data)
        except requests.HTTPError as exc:
            resp = getattr(exc, "response", None)
            if resp is not None and int(getattr(resp, "status_code", 0) or 0) == 404:
                return self._request_json("POST", f"{self.API_USERRES_V2}/file/create_dir", json=data)
            raise

    def fs_move(self, file_ids: list[str], parent_id: str | int | None = None) -> dict[str, Any]:
        data = {"fileIds": file_ids, "parentId": "" if parent_id in (None, "", "0", "/", "root") else str(parent_id)}
        try:
            return self._request_json("POST", f"{self.API_USERRES}/file/move_file", json=data)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return self._request_json("POST", f"{self.API_USERRES_V2}/file/move_file", json=data)
            raise

    def fs_rename(self, file_id: str, new_name: str) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"{self.API_USERRES}/file/rename",
            json={"fileId": file_id, "newName": new_name},
        )

    def fs_delete(self, file_ids: list[str]) -> dict[str, Any]:
        raise RuntimeError("光鸭云盘无回收站，系统底层已硬性禁止远程删除云端文件")

    def fs_detail(self, file_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"{self.API_USERRES}/file/get_file_detail", json={"fileId": file_id})

    def fs_download_url(self, file_id: str) -> dict[str, Any]:
        return self._request_json("POST", f"{self.API_USERRES}/get_res_download_url", json={"fileId": file_id})

    def get_task_status(self, task_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        options = {}
        if timeout is not None:
            # 有截止时间的轮询不能让重试、重定向或刷新令牌重复消耗同一份预算。
            options.update(timeout=timeout, retry_on_401=False, allow_redirects=False)
            if self._request_fn is not None:
                options["attempts"] = 1
        return self._request_json("POST", f"{self.API_USERRES}/get_task_status", json={"taskId": task_id}, **options)

    def get_assets(self) -> dict[str, Any]:
        return self._request_json("POST", f"{self.API_ASSETS}/get_assets", json={})

    def share_restore(self, access_token: str, file_ids: list[str], parent_id: str | None = "") -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"{self.API_USERRES}/restore_share",
            json={"accessToken": access_token, "fileIds": file_ids, "parentId": parent_id or ""},
        )

    @staticmethod
    def _public_headers() -> dict[str, str]:
        return {
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "did": generate_did(),
            "dt": "4",
            "origin": GuangyaClientLite.WEB_ORIGIN,
            "referer": f"{GuangyaClientLite.WEB_ORIGIN}/",
            "traceparent": generate_traceparent(),
            "user-agent": GuangyaClientLite.USER_AGENT,
        }

    def _public_post(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        headers = self._public_headers()
        headers["authorization"] = None
        response = self._session.post(url, headers=headers, json=payload, timeout=20)
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise RuntimeError("响应格式异常")
        return body

    def share_summary(self, share_id: str) -> dict[str, Any]:
        return self._public_post(f"{self.API_USERRES}/get_share_summary", {"shareId": share_id})

    def share_access_token(self, share_id: str, code: str) -> dict[str, Any]:
        return self._public_post(f"{self.API_USERRES}/get_share_access_token", {"shareId": share_id, "code": code})

    def share_files_list(
        self,
        access_token: str,
        *,
        parent_id: str = "",
        page: int = 1,
        page_size: int = 100,
        cursor: int | str | None = None,
        order_by: int = 0,
        sort_type: int = 0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "accessToken": access_token,
            "parentId": parent_id,
            "page": page,
            "pageSize": page_size,
            "orderBy": order_by,
            "sortType": sort_type,
        }
        if cursor not in (None, "", "0"):
            payload["cursor"] = cursor
        return self._public_post(f"{self.API_USERRES}/get_share_page_files_list", payload)


def _detect_guangya_throttle_tier(dl_url: str) -> str:
    try:
        qs = parse_qs(urlparse(str(dl_url or "")).query, keep_blank_values=False)
        ms_vals = qs.get("ms") or []
        if ms_vals and str(ms_vals[0]).strip() == "1024":
            return "ms=1024"
    except Exception as exc:
        logger.debug("[guangya] parse ms query failed: %s", exc)
    return ""


class GuangyaAdapter(BaseCloudDriveAdapter):
    DRIVE_TYPE = "guangya"
    DRIVE_NAME = "光鸭云盘"
    CONFIG_FORMAT = "kv"
    supports_direct_link: bool = True
    supports_move: bool = True
    delete_semantics: str = "permanent"
    supports_soft_delete: bool = True
    supports_permanent_delete: bool = False
    default_config = {
        "phone_number": "",
        "access_token": "",
        "refresh_token": "",
        "device_id": "",
        "lsdir_cache_path": "",
        "static_lsdir_cache_path": "",
        "strm_scan_path": "",
        "strm_output_subdir": "",
    }
    config_fields = [
        {
            "key": "phone_number",
            "label": "手机号",
            "description": "用于短信登录，格式如 +86 13800138000。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "+86 13800138000",
        },
        {
            "key": "access_token",
            "label": "Access Token",
            "description": "已有登录态时可直接填写；若过期会尝试结合 refresh_token 自动刷新。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "access_token",
        },
        {
            "key": "refresh_token",
            "label": "Refresh Token",
            "description": "建议与 access_token 一起填写；短信登录成功后也会自动更新。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "refresh_token",
        },
        {
            "key": "device_id",
            "label": "Device ID",
            "description": "可选；不填则自动生成并持久化。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "自动生成",
        },
        {
            "key": "lsdir_cache_path",
            "label": "缓存路径",
            "description": "目录缓存刷新与网盘同步默认范围使用的根目录（网盘内路径）。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/",
        },
        {
            "key": "static_lsdir_cache_path",
            "label": "静态缓存路径",
            "description": "只做一次首扫并生成目录缓存的静态目录，适合完结类资源；仅在首次成功扫描或修改此配置后重扫，若位于缓存路径子树内会被普通扫描自动忽略。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/电影库",
        },
        {
            "key": "strm_scan_path",
            "label": "STRM 扫描路径",
            "description": "STRM/CAS 使用的扫描根目录（网盘内路径）；支持英文逗号分隔多路径，为空时默认与缓存路径一致。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/影视,/动漫",
        },
        {
            "key": "strm_output_subdir",
            "label": "STRM 输出子目录（可选）",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "留空按全局布局；如填 video 或 123/video",
            "description": "在本地 STRM 根目录（/strm）下为本账号额外套一层相对子目录（例如网盘只扫 /video，这里填 video，本地落盘为 /strm/video/4K/...），不影响网盘直链路径。",
        },
    ]

    def __init__(
        self,
        cookie: str = "",
        index: int = 0,
        config: dict | None = None,
        account_name: str = "",
        no_login: bool = False,
    ):
        super().__init__(cookie, index, config=config, no_login=no_login)
        self._explicit_account_name = _clean_text(account_name)
        self._account_name = self._explicit_account_name or f"光鸭用户{self.index}"
        self._auth_state: dict[str, Any] | None = None
        self._client = GuangyaClientLite(
            access_token=_clean_text(self.config.get("access_token")),
            refresh_token=_clean_text(self.config.get("refresh_token")),
            device_id=_clean_text(self.config.get("device_id")),
            throttle_fn=self._throttle_request,
            request_fn=self._request_with_retry,
            on_token_refreshed=self._persist_rotated_tokens,
            on_token_reused=self._sync_runtime_config,
            drive_type=self.DRIVE_TYPE,
            account_name_getter=lambda: _clean_text(getattr(self, "account_name", "")) or self._explicit_account_name or None,
        )
        self._apply_proxy_to_session(self._client._session)
        self.config["device_id"] = self._client.device_id

    def _persist_rotated_tokens(self, access_token: str, refresh_token: str, device_id: str) -> None:
        self.config["access_token"] = access_token
        if refresh_token:
            self.config["refresh_token"] = refresh_token
        if device_id:
            self.config["device_id"] = device_id
        if _CONFIG_SAVER is not None:
            _CONFIG_SAVER(
                dict(self.config),
                _clean_text(getattr(self, "account_name", "")) or self._explicit_account_name or None,
            )
        self.cookie = self.serialize_config(self.config)

    def _sync_runtime_config(self) -> None:
        self.config["access_token"] = self._client.token
        self.config["refresh_token"] = self._client.refresh_token_value
        self._apply_proxy_to_session(self._client._session)
        self.config["device_id"] = self._client.device_id
        self.cookie = self.serialize_config(self.config)

    def export_runtime_config(self) -> dict[str, Any]:
        self._sync_runtime_config()
        return dict(self.config)

    def _mask_mobile(self, mobile: str) -> str:
        digits = re.sub(r"\D+", "", mobile or "")
        if len(digits) < 7:
            return mobile
        return f"{digits[:3]}****{digits[-4:]}"

    def _normalize_root_parent_id(self, fid: str | None) -> str | None:
        return None if _clean_text(fid) in {"", "0", "/", "root"} else _clean_text(fid)

    def _normalize_output_fid(self, fid: Any) -> str:
        return _clean_text(fid)

    def _pick_item_id(self, item: dict[str, Any]) -> str:
        raw = _deep_get(item, "fid", "fileId", "id", "resId")
        if raw is None:
            raw = _deep_get(_extract_data(item), "fid", "fileId", "id", "resId")
        return _clean_text(raw) if valid_id(raw) else ""

    def _pick_parent_id(self, item: dict[str, Any]) -> str:
        value = _deep_get(item, "parentId", "pdir_fid", "parent_id")
        if value is None:
            value = _deep_get(_extract_data(item), "parentId", "pdir_fid", "parent_id")
        return self._normalize_output_fid(value)

    def _pick_name(self, item: dict[str, Any]) -> str:
        value = _deep_get(item, "file_name", "fileName", "name", "title")
        if value is None:
            value = _deep_get(_extract_data(item), "file_name", "fileName", "name", "title")
        return _clean_text(value)

    def _pick_size(self, item: dict[str, Any]) -> int:
        value = _deep_get(item, "size", "fileSize", "file_size")
        if value is None:
            value = _deep_get(_extract_data(item), "size", "fileSize", "file_size")
        return _to_int(value, 0)

    def _pick_updated_at(self, item: dict[str, Any]) -> int:
        value = _deep_get(
            item,
            "updated_at",
            "updateTime",
            "updatedAt",
            "lastOpTime",
            "uTime",
            "u_time",
            "utime",
            "mtime",
            "createTime",
            "createdAt",
            "ctime",
        )
        if value is None:
            value = _deep_get(
                _extract_data(item),
                "updated_at",
                "updateTime",
                "updatedAt",
                "lastOpTime",
                "uTime",
                "u_time",
                "utime",
                "mtime",
                "createTime",
                "createdAt",
                "ctime",
            )
        if value is None:
            return 0
        if isinstance(value, (int, float)):
            return int(value)
        text = _clean_text(value)
        if text.isdigit():
            return int(text)
        return 0

    @staticmethod
    def _pick_content_hash(item: dict[str, Any]) -> str:
        # 自有目录保持上游原生标识，只有分享文件需要按算法验证后再输出。
        keys = ("content_hash", "contentHash", "md5", "fileMd5", "sha1", "fileSha1", "sha256", "hash", "etag")
        value = _deep_get(item, *keys)
        if value is None:
            value = _deep_get(item.get("data"), *keys)
        return "" if isinstance(value, (dict, list)) else _clean_text(value).lower()

    @staticmethod
    def _share_digests(item: dict[str, Any]) -> dict[str, str]:
        digests = {}
        algorithms = {32: "md5", 40: "sha1", 64: "sha256"}
        sources = (item, item.get("data"))
        for key, expected in (
            ("md5", "md5"), ("fileMd5", "md5"), ("sha1", "sha1"), ("fileSha1", "sha1"),
            ("sha256", "sha256"), ("fileSha256", "sha256"),
            ("content_hash", None), ("contentHash", None), ("hash", None), ("etag", None),
        ):
            for source in sources:
                value = source.get(key) if isinstance(source, dict) else None
                if not isinstance(value, str):
                    continue
                digest = value.strip().lower()
                algorithm = algorithms.get(len(digest))
                if algorithm and expected in (None, algorithm) and re.fullmatch(r"[0-9a-f]+", digest):
                    digests.setdefault(algorithm, digest)
                    digests.setdefault("content_hash", digest)
        return digests

    def _pick_is_dir(self, item: dict[str, Any]) -> bool:
        candidates = [
            _deep_get(item, "dir", "isDir", "isFolder", "folder"),
            _deep_get(_extract_data(item), "dir", "isDir", "isFolder", "folder"),
        ]
        for value in candidates:
            if value is not None:
                return _to_bool(value)
        file_type = _deep_get(item, "fileType", "type")
        if file_type is None:
            file_type = _deep_get(_extract_data(item), "fileType", "type")
        if str(file_type).strip().lower() in {"0", "dir", "folder", "directory"}:
            return True
        res_type = _deep_get(item, "resType")
        if res_type is None:
            res_type = _deep_get(_extract_data(item), "resType")
        return str(res_type).strip().lower() in {"2", "dir", "folder", "directory"}

    def _extract_access_token(self, payload: Any) -> str:
        data = _extract_data(payload)
        if isinstance(data, str):
            return _clean_text(data)
        if isinstance(data, dict):
            token = _deep_get(data, "access_token", "accessToken", "token")
            if token:
                return _clean_text(token)
        if isinstance(payload, str):
            return _clean_text(payload)
        if isinstance(payload, dict):
            token = _deep_get(payload, "access_token", "accessToken", "token")
            if token:
                return _clean_text(token)
        return ""

    def _extract_task_id(self, payload: Any) -> str:
        data = _extract_data(payload)
        if isinstance(data, dict):
            value = _deep_get(data, "taskId", "task_id", "id")
            if value:
                return _clean_text(value)
        if isinstance(payload, dict):
            value = _deep_get(payload, "taskId", "task_id", "id")
            if value:
                return _clean_text(value)
        return ""

    def _raise_if_failed(self, payload: dict[str, Any], default_message: str) -> None:
        if _is_success(payload):
            return
        raise RuntimeError(_extract_message(payload, default_message))

    def _list_fs_items(self, parent_id: str | None, *, max_items: int = 0) -> list[dict[str, Any]]:
        return collect(self, parent_id, limit=max_items)

    def _list_share_items(self, access_token: str, parent_id: str = "") -> list[dict[str, Any]]:
        return collect(self, parent_id, access_token=access_token)

    def _ensure_login(self) -> None:
        if self.is_active and self._client.token:
            return
        info = self.init()
        if not info:
            raise RuntimeError("未登录或 Token 无效")

    def _try_user_info(self) -> dict[str, Any] | None:
        if not self._client.token:
            return None
        try:
            payload = self._client.user_info()
        except Exception as exc:
            logger.info("[guangya] user_info failed: %s", exc)
            return None
        if isinstance(payload, dict) and _clean_text(payload.get("sub")):
            return payload
        if not _is_success(payload):
            return None
        data = _extract_data(payload)
        return data if isinstance(data, dict) else payload

    def _refresh_and_get_user_info(self) -> dict[str, Any] | None:
        if not self._client.refresh_token_value:
            return None
        try:
            refresh_payload = self._client.refresh_token()
            if not _is_success(refresh_payload) and not self._client.token:
                return None
        except Exception as exc:
            logger.info("[guangya] refresh_token failed: %s", exc)
            return None
        return self._try_user_info()

    def _validate_token_via_fs(self) -> bool:
        """`user_info` 当前可能不可用，回退到个人盘列表接口做轻量探活。"""
        if not self._client.token:
            return False
        try:
            payload = self._client.fs_files(parent_id=None, page=0, page_size=1)
        except Exception as exc:
            logger.info("[guangya] fs_files validation failed: %s", exc)
            return False
        if _is_success(payload):
            return True
        if _has_explicit_failure(payload):
            logger.info("[guangya] fs_files validation explicit failure: %s", _payload_summary(payload))
            return False
        data = _extract_data(payload)
        if isinstance(data, dict):
            if _extract_items(payload):
                return True
            if any(key in data for key in ("list", "items", "records", "rows", "fileList", "files", "page", "pageSize", "total", "hasMore")):
                return True
        if isinstance(data, list):
            return True
        logger.info("[guangya] fs_files validation unknown payload: %s", _payload_summary(payload))
        return False

    def init(self) -> Any:
        # 匿名分享模式下不要探测用户态接口，避免公开预览场景被账号态失败干扰。
        if self.no_login:
            return False
        info = self._try_user_info()
        if info is None:
            info = self._refresh_and_get_user_info()
        if info:
            self.is_active = True
            self.nickname = _clean_text(_deep_get(info, "nickname", "nickName", "username", "phoneNumber")) or self._account_name
            self._sync_runtime_config()
            return info
        if self._validate_token_via_fs():
            self.is_active = True
            self.nickname = _clean_text(self.config.get("phone_number")) or self._account_name
            self._sync_runtime_config()
            return {"nickname": self.nickname, "phoneNumber": _clean_text(self.config.get("phone_number"))}
        phone_number = _clean_text(self.config.get("phone_number"))
        if not phone_number:
            return False
        init_result = self._client.login_sms_init(phone_number)
        captcha_token = _clean_text(_deep_get(init_result, "captcha_token", "captchaToken"))
        if not captcha_token:
            challenge_url = _clean_text(_deep_get(init_result, "url", "captcha_url"))
            detail = "需要先完成人机验证" + (f": {challenge_url}" if challenge_url else "")
            raise RuntimeError(detail)
        self._auth_state = {
            "method": "sms",
            "phone_number": phone_number,
            "captcha_token": captcha_token,
            "target": "ANY",
        }
        raise DriveAuthRequired(
            method="sms",
            message="光鸭云盘登录需要短信验证",
            payload={
                "mobile": self._mask_mobile(phone_number),
                "show_name": self._account_name,
            },
            adapter=self,
        )

    def start_sms_login(self, phone: str = "") -> Dict[str, Any]:
        """发起光鸭云盘手机号短信验证码登录会话（不依赖 init()/no_login，适配新建与重登）。"""
        target_phone = _clean_text(phone or self.config.get("phone_number"))
        if not target_phone:
            raise RuntimeError("请先填写光鸭云盘绑定的手机号")
        self.config["phone_number"] = target_phone
        # 清空旧令牌，避免被误判为已登录或带上失效 Bearer 头
        self._client.token = ""
        self._client.refresh_token_value = ""
        self._client.token_expires_at = None
        self._client._update_auth_header()
        init_result = self._client.login_sms_init(target_phone)
        captcha_token = _clean_text(_deep_get(init_result, "captcha_token", "captchaToken"))
        if not captcha_token:
            challenge_url = _clean_text(_deep_get(init_result, "url", "captcha_url"))
            detail = "需要先完成人机验证" + (f": {challenge_url}" if challenge_url else "")
            raise RuntimeError(detail)
        self._auth_state = {
            "method": "sms",
            "phone_number": target_phone,
            "captcha_token": captcha_token,
            "target": "ANY",
        }
        return {
            "mobile": self._mask_mobile(target_phone),
            "raw_phone": target_phone,
            "show_name": self._account_name,
            "cooldown_seconds": 60,
            "editable_phone": True,
            "hint": "输入光鸭云盘绑定手机号，点击获取短信验证码即可直接登录。",
        }

    def send_sms(self, phone: str = "") -> Dict[str, Any]:
        override_phone = _clean_text(phone)
        if override_phone and (
            not self._auth_state
            or self._auth_state.get("method") != "sms"
            or _clean_text(self._auth_state.get("phone_number")) != override_phone
        ):
            self.start_sms_login(phone=override_phone)
        if not self._auth_state or self._auth_state.get("method") != "sms":
            raise RuntimeError("短信会话已失效，请重新检测账号")
        phone_number = _clean_text(self._auth_state.get("phone_number"))
        captcha_token = _clean_text(self._auth_state.get("captcha_token"))
        if not phone_number or not captcha_token:
            raise RuntimeError("短信会话缺少必要参数，请重新检测账号")
        try:
            payload = self._client.login_sms_send(phone_number, captcha_token, target=_clean_text(self._auth_state.get("target")) or "ANY")
        except RuntimeError as exc:
            if "captcha" in str(exc).lower():
                init_res = self._client.login_sms_init(phone_number, captcha_token=captcha_token)
                new_ct = _clean_text(_deep_get(init_res, "captcha_token", "captchaToken"))
                if new_ct:
                    self._auth_state["captcha_token"] = new_ct
                    payload = self._client.login_sms_send(phone_number, new_ct, target=_clean_text(self._auth_state.get("target")) or "ANY")
                else:
                    raise
            else:
                raise
        verification_id = _clean_text(_deep_get(payload, "verification_id", "verificationId"))
        if not verification_id:
            raise RuntimeError(_extract_message(payload, "发送短信验证码失败"))
        self._auth_state["verification_id"] = verification_id
        return payload

    def submit_sms(self, sms_code: str) -> Any:
        if not self._auth_state or self._auth_state.get("method") != "sms":
            raise RuntimeError("短信会话已失效，请重新检测账号")
        phone_number = _clean_text(self._auth_state.get("phone_number"))
        captcha_token = _clean_text(self._auth_state.get("captcha_token"))
        verification_id = _clean_text(self._auth_state.get("verification_id"))
        if not phone_number or not captcha_token or not verification_id:
            raise RuntimeError("短信会话不完整，请重新发送验证码")
        verify_payload = self._client.login_sms_verify(verification_id, _clean_text(sms_code))
        verification_token = _clean_text(_deep_get(verify_payload, "verification_token", "verificationToken"))
        if not verification_token:
            raise RuntimeError(_extract_message(verify_payload, "短信验证码校验失败"))
        signin_payload = self._client.login_sms_signin(_clean_text(sms_code), verification_token, phone_number, captcha_token)
        access_token = _clean_text(signin_payload.get("access_token"))
        if not access_token:
            raise RuntimeError(_extract_message(signin_payload, "光鸭云盘登录失败"))
        self.config["phone_number"] = phone_number
        self._sync_runtime_config()
        info = self._try_user_info() or {"nickname": self._account_name, "phoneNumber": phone_number}
        self.is_active = True
        self.nickname = _clean_text(_deep_get(info, "nickname", "nickName", "username", "phoneNumber")) or self._account_name
        self._auth_state = None
        return info

    def get_account_info(self) -> Any:
        self._ensure_login()
        return self._try_user_info() or {"phoneNumber": _clean_text(self.config.get("phone_number"))}

    def get_download_info_by_fid(self, file_id: str, user_agent: str = "", file_size: int | None = None) -> Dict[str, Any]:
        """v2.31.0 / v2.37.17: 获取光鸭云盘文件下载直链与必需头（官方 nd.bizuserres.s/v1/get_res_download_url，供 /dl2/guangya/ 流式反代使用）。"""
        self._ensure_login()
        fid = _clean_text(file_id)
        if not fid:
            raise RuntimeError("file_id 不能为空")
        payload = self._client.fs_download_url(fid)
        data = _extract_data(payload)
        dl_url = ""
        if isinstance(data, str) and data.strip().startswith(("http://", "https://")):
            dl_url = data.strip()
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            dl_url = _clean_text(_deep_get(data[0], "downloadUrl", "download_url", "signedURL", "signedUrl", "url"))
        elif isinstance(data, dict):
            items = data.get("list") or data.get("items") or data.get("files") or []
            if isinstance(items, list) and items and isinstance(items[0], dict):
                dl_url = _clean_text(_deep_get(items[0], "downloadUrl", "download_url", "signedURL", "signedUrl", "url"))
            if not dl_url:
                dl_url = _clean_text(_deep_get(data, "downloadUrl", "download_url", "signedURL", "signedUrl", "url"))
        if not dl_url:
            err_msg = _extract_message(payload, "")
            code = payload.get("code") if isinstance(payload, dict) else None
            if err_msg:
                raise RuntimeError(f"光鸭云盘：{err_msg}")
            raise RuntimeError(f"光鸭云盘未返回有效下载直链（fid={fid}, code={code}）")
        headers: Dict[str, str] = {
            "User-Agent": str(self._client.USER_AGENT),
            "Referer": f"{self._client.WEB_ORIGIN}/",
        }
        resolved_size = int(file_size or 0)
        if resolved_size <= 0 and isinstance(data, dict):
            resolved_size = _to_int(_deep_get(data, "fileSize", "size"), 0)
        return {
            "fid": fid,
            "url": dl_url,
            "size": resolved_size,
            "headers": headers,
            "throttle_tier": _detect_guangya_throttle_tier(dl_url),
            "direct_link": True, "redirect_safe": True, "advisory_headers": headers,
        }

    def resolve_download_by_path(self, file_path: str, user_agent: str = "") -> Dict[str, Any]:
        """v2.31.0: 按路径定位光鸭文件并返回下载直链与会话头。"""
        self._ensure_login()
        normalized = re.sub(r"/{2,}", "/", f"/{str(file_path or '').strip()}").rstrip("/")
        if normalized in ("", "/"):
            raise RuntimeError("目标路径为根目录，非可播放文件")
        segments = [seg for seg in normalized.split("/") if seg]
        parent_fid = "0"
        target_item: Optional[Dict[str, Any]] = None
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            listing = self.ls_dir(parent_fid)
            if not isinstance(listing, dict) or listing.get("code") not in (None, 0, "0"):
                raise RuntimeError(str((listing or {}).get("message") or "光鸭列目录失败"))
            items = ((listing.get("data") or {}).get("list") or [])
            matched = next((it for it in items if str(it.get("file_name") or "") == seg), None)
            if matched is None:
                raise RuntimeError(f"路径不存在：{normalized}")
            if not is_last:
                if not matched.get("dir"):
                    raise RuntimeError(f"路径段是文件非目录：{seg}")
                parent_fid = str(matched.get("fid") or "0")
            else:
                if matched.get("dir"):
                    raise RuntimeError(f"目标路径为目录：{normalized}")
                target_item = matched
        if not target_item:
            raise RuntimeError(f"路径不存在：{normalized}")
        return self.get_download_info_by_fid(
            str(target_item.get("fid") or ""),
            user_agent=user_agent,
            file_size=_to_int(target_item.get("size"), 0) or None,
        )

    def get_account_config(self) -> Dict[str, Any]:
        self._ensure_login()
        info = self._try_user_info() or {"phoneNumber": _clean_text(self.config.get("phone_number"))}
        assets_payload: dict[str, Any] = {}
        assets_data: dict[str, Any] = {}
        try:
            assets_payload = self._client.get_assets()
            data = _extract_data(assets_payload)
            if isinstance(data, dict):
                assets_data = data
        except Exception as exc:
            logger.info("[guangya] get_assets failed: %s", exc)

        nickname = _clean_text(_deep_get(info, "nickname", "nickName", "username", "phoneNumber")) or self.nickname or self._account_name
        self.nickname = nickname
        username = _clean_text(_deep_get(info, "username", "phoneNumber", "phone", "mobile")) or _clean_text(self.config.get("phone_number")) or nickname
        used_space = None
        total_space = None
        try:
            if assets_data.get("usedSpaceSize") is not None:
                used_space = int(assets_data.get("usedSpaceSize") or 0)
        except Exception:
            used_space = None
        try:
            if assets_data.get("totalSpaceSize") is not None:
                total_space = int(assets_data.get("totalSpaceSize") or 0)
        except Exception:
            total_space = None
        # 光鸭空盘时接口省略 usedSpaceSize 字段；若 total_space 已获取且 used_space 缺省，默认归零展示 0 B / Total
        if total_space is not None and total_space > 0 and used_space is None:
            used_space = 0

        member_type = ""
        if _to_int(assets_data.get("svipStatus"), 0) > 0:
            member_type = "SVIP"
        elif _to_int(assets_data.get("vipStatus"), 0) > 0:
            member_type = "VIP"

        member_status = {
            "vip_status": _to_int(assets_data.get("vipStatus"), 0),
            "svip_status": _to_int(assets_data.get("svipStatus"), 0),
            "vip_left_time": assets_data.get("vipLeftTime"),
            "vip_expire_time": assets_data.get("vipExpireTime"),
            "system_time": assets_data.get("systemTime"),
        }
        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": nickname,
            "username": username,
            "used_space": used_space,
            "total_space": total_space,
            "member_type": member_type,
            "member_status": member_status,
            "raw": {
                "account_info": info or None,
                "assets_info": assets_data or assets_payload or None,
            },
        }

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """解析光鸭云盘分享链接（委托单一真相源 extract_share_url_for_adapter）。"""
        from app.services.resource_share_identity import extract_share_url_for_adapter

        share_id, passcode, pdir_fid, paths = extract_share_url_for_adapter(
            url, drive_type="guangya", default_pdir_fid="0"
        )
        return share_id, passcode, self._normalize_output_fid(pdir_fid), paths

    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        if not pwd_id:
            return {"status": 400, "message": "分享链接无效", "data": {}}
        summary_payload = self._client.share_summary(pwd_id)
        if not _is_success(summary_payload):
            return {"status": 404, "message": _extract_message(summary_payload, "分享不存在或已失效"), "data": {}}
        access_payload = self._client.share_access_token(pwd_id, passcode or "")
        access_token = self._extract_access_token(access_payload)
        if not access_token:
            message = _extract_message(access_payload, "提取码错误或分享不可访问")
            return {"status": 403 if passcode else 400, "message": message, "data": {}}
        stoken = json.dumps({"share_id": pwd_id, "access_token": access_token, "code": passcode or ""}, ensure_ascii=False)
        return {"status": 200, "message": "success", "data": {"stoken": stoken}}

    def _parse_stoken(self, stoken: str, pwd_id: str, passcode: str = "") -> dict[str, Any]:
        try:
            payload = json.loads(stoken) if stoken else {}
        except json.JSONDecodeError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        access_token = _clean_text(payload.get("access_token"))
        if not access_token:
            token_payload = self.get_stoken(pwd_id, passcode)
            stoken_text = _clean_text(_deep_get((token_payload or {}).get("data") or {}, "stoken"))
            if stoken_text:
                try:
                    nested = json.loads(stoken_text)
                except json.JSONDecodeError:
                    nested = {}
                if isinstance(nested, dict):
                    payload.update({k: v for k, v in nested.items() if v is not None})
                    access_token = _clean_text(payload.get("access_token"))
        return payload

    def get_detail(
        self,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        _fetch_share: int = 0,
        fetch_share_full_path: int = 0,
    ) -> Dict:
        if not pwd_id:
            return {"code": 1, "message": "分享链接无效", "data": {"list": []}}
        token_payload = self._parse_stoken(stoken, pwd_id)
        access_token = _clean_text(token_payload.get("access_token"))
        if not access_token:
            return {"code": 1, "message": "分享访问令牌获取失败", "data": {"list": []}}
        parent_id = "" if _clean_text(pdir_fid) in {"", "0", "/", "root"} else _clean_text(pdir_fid)
        try:
            raw_items = self._list_share_items(access_token, parent_id=parent_id)
        except Exception as exc:
            return {"code": 1, "truncated": True, "message": str(exc), "data": {"list": []}}
        data_list: list[dict[str, Any]] = []
        for item in raw_items:
            row = self._directory_item(item, share=True)
            row["share_fid_token"] = json.dumps(
                {"pid": self._pick_parent_id(item), "dir": int(row["dir"]), "name": row["file_name"]},
                ensure_ascii=False,
            )
            data_list.append(row)
        data: dict[str, Any] = {"list": data_list, "full_path": []}
        if parent_id:
            data["resolved_pdir_fid"] = self._normalize_output_fid(parent_id)
        return {"code": 0, "message": "success", "data": data}

    def _directory_item(self, item, *, share=False):
        is_dir = self._pick_is_dir(item)
        row = {
            "fid": self._pick_item_id(item),
            "file_name": self._pick_name(item),
            "dir": is_dir,
            "size": self._pick_size(item),
            "updated_at": self._pick_updated_at(item),
            "share_fid_token": "",
        }
        if not share:
            row["content_hash"] = "" if is_dir else self._pick_content_hash(item)
        elif not is_dir:
            row.update(self._share_digests(item))
        return row

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        from app.extensions.runtime.drive_op import ProtocolDriftError

        try:
            self._ensure_login()
            limit = max_items + 1 if max_items > 0 else 0
            raw_items = self._list_fs_items(self._normalize_root_parent_id(pdir_fid), max_items=limit)
            partial = bool(limit and len(raw_items) >= limit)
            items = [self._directory_item(row) for row in (raw_items[:max_items] if partial else raw_items)]
            return {"code": 0, "message": "success", "truncated": partial, "data": {"list": items}}
        except PaginationLimitError:
            return truncated_listing()
        except ProtocolDriftError as drift_exc:
            return {
                "truncated": True,
                "code": 1,
                "protocol_drift": True,
                "protocol_drift_reason": drift_exc.reason or "missing_items",
                "message": f"protocol_drift: {drift_exc}",
                "data": {"list": []},
            }
        except Exception as exc:
            return {"code": 1, "message": str(exc), "data": {"list": []}}

    def _find_child_folder(self, parent_id: str | None, folder_name: str) -> dict[str, Any] | None:
        for item in self._list_fs_items(parent_id):
            if not self._pick_is_dir(item):
                continue
            if self._pick_name(item) == folder_name:
                return item
        return None

    def _extract_created_dir_id(self, payload: Any) -> str:
        """从 create_dir 响应中优先提取 data.fileId / fid / id（对齐 OpenList createDirResp）。"""
        data = _extract_data(payload)
        if isinstance(data, dict):
            value = _deep_get(data, "fileId", "file_id", "fid", "resId", "id")
            if value:
                return _clean_text(value)
        if isinstance(payload, dict):
            value = _deep_get(payload, "fileId", "file_id", "fid", "resId")
            if value:
                return _clean_text(value)
        return ""

    @staticmethod
    def _is_dir_already_exists_payload(payload: Any) -> bool:
        if not isinstance(payload, dict):
            return False
        code = payload.get("code")
        if str(code or "").strip() == "159":
            return True
        msg = _extract_message(payload, "").lower()
        return any(tok in msg for tok in ("已存在", "同名", "already exist", "exist"))

    def mkdir(self, dir_path: str) -> Dict:
        if not _clean_text(dir_path):
            return {"code": 1, "message": "目录不能为空", "data": {}}
        try:
            self._ensure_login()
            normalized = re.sub(r"/{2,}", "/", f"/{_clean_text(dir_path)}")
            if normalized == "/":
                return {"code": 0, "message": "success", "data": {"fid": "0"}}
            parts = [part for part in normalized.split("/") if part]
            parent_id: str | None = None
            for part in parts:
                existing = self._find_child_folder(parent_id, part)
                if existing is not None:
                    parent_id = self._pick_item_id(existing)
                    if not parent_id:
                        raise ValueError("无法核实光鸭上级目录")
                    continue
                payload = self._client.fs_create_dir(part, parent_id=parent_id)
                if not _is_success(payload) and not self._is_dir_already_exists_payload(payload):
                    self._raise_if_failed(payload, "创建目录失败")
                new_id = self._extract_created_dir_id(payload)
                if not new_id:
                    existing = self._find_child_folder(parent_id, part)
                    if existing is None:
                        raise RuntimeError("创建目录后未找到目标目录")
                    new_id = self._pick_item_id(existing)
                if not valid_id(new_id):
                    raise ValueError("光鸭未返回有效的目录编号")
                parent_id = new_id
            return {"code": 0, "message": "success", "data": {"fid": self._normalize_output_fid(parent_id)}}
        except Exception as exc:
            return {"code": 1, "message": str(exc), "data": {}}

    def rename(self, fid: str, file_name: str) -> Dict:
        try:
            self._ensure_login()
            if not valid_id(fid):
                raise ValueError("无法确认要改名的文件")
            payload = self._client.fs_rename(_clean_text(fid), _clean_text(file_name))
            self._raise_if_failed(payload, "重命名失败")
            return {"code": 0, "message": "success", "data": {}}
        except Exception as exc:
            return {"code": 1, "message": str(exc), "data": {}}

    def _check_move_response(self, payload: dict[str, Any]) -> None:
        self._raise_if_failed(payload, "光鸭移动文件失败")
        if self._task_is_failed(payload):
            reason = _extract_message(_extract_data(payload))
            raise RuntimeError(f"光鸭移动任务失败：{reason}" if reason else "光鸭移动任务失败")

    def _wait_for_move(self, task_id: str) -> None:
        deadline = time.monotonic() + 30
        for attempt in range(32):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                status = self._client.get_task_status(task_id, timeout=min(20, remaining))
            except requests.Timeout:
                logger.debug("光鸭移动状态查询超时，按剩余预算重试")
                status = None
            if status is not None:
                self._check_move_response(status)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if status is not None and self._task_is_done(status):
                return
            time.sleep(min(0.25 * (attempt + 1), 1.0, remaining))
        raise RuntimeError(f"光鸭移动任务超时未完成（task_id={task_id}）")

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        moved: list[str] = []
        try:
            if not isinstance(fids, list) or not fids or not all(valid_id(fid) for fid in fids):
                raise ValueError("请选择有效的移动文件")
            if to_pdir_fid not in ("", "0", "/", "root") and not valid_id(to_pdir_fid):
                raise ValueError("请选择有效的目标目录")
            target = self._normalize_root_parent_id(to_pdir_fid) or ""
            self._ensure_login()
            for start in range(0, len(fids), 50):
                chunk = [_clean_text(fid) for fid in fids[start:start + 50]]
                payload = self._client.fs_move(chunk, target)
                self._check_move_response(payload)
                task_id = self._extract_task_id(payload)
                if task_id:
                    self._wait_for_move(task_id)
                elif not self._task_is_done(payload):
                    raise RuntimeError("光鸭未返回移动任务编号，无法确认移动完成")
                moved.extend(chunk)
            return {"code": 0, "message": "success", "data": {"count": len(fids)}}
        except Exception as exc:
            progress = {}
            if moved:
                progress = {"moved_fids": moved, "failed_fids": [_clean_text(fid) for fid in fids[len(moved):]]}
            return {"code": 1, "message": str(exc), "data": progress}

    def delete(self, filelist: List[str]) -> Dict:
        raise RuntimeError("光鸭云盘无回收站，系统底层已硬性禁止远程删除云端文件")

    def lookup_savepath_fid(self, savepath: str) -> str | None:
        """Strictly resolve a directory path; return None only when absence is positively confirmed."""
        raw = _clean_text(savepath).replace("\\", "/")
        if not raw:
            raise RuntimeError("保存目录路径无效")
        self._ensure_login()
        if raw in {"0", "/"}:
            return "0"
        normalized = posixpath.normpath("/" + raw.lstrip("/"))
        if normalized == "/":
            return "0"

        parent_id = "0"
        incomplete_keys = (
            "truncated",
            "_has_more",
            "has_more",
            "has_next",
            "hasMore",
            "sampled",
            "early_stopped",
            "next_cursor",
            "next_marker",
            "error_code",
        )
        for part in [item for item in normalized.split("/") if item]:
            listing = self.ls_dir(parent_id)
            if not isinstance(listing, dict):
                raise RuntimeError("查询光鸭保存目录失败：响应格式异常")
            code = listing.get("code")
            if isinstance(code, bool) or code not in (0, "0") or listing.get("status") not in (200, "200", None):
                reason = _clean_text(listing.get("message") or listing.get("msg")) or f"code={code}"
                raise RuntimeError(f"查询光鸭保存目录失败：{reason}")
            if listing.get("protocol_drift"):
                reason = _clean_text(listing.get("message") or listing.get("protocol_drift_reason")) or "protocol_drift"
                raise RuntimeError(f"查询光鸭保存目录失败：{reason}")
            data = listing.get("data")
            meta = listing.get("metadata")
            if not isinstance(data, dict) or (meta is not None and not isinstance(meta, dict)):
                raise RuntimeError("查询光鸭保存目录失败：目录数据不完整")
            items = data.get("list")
            if not isinstance(items, list):
                raise RuntimeError("查询光鸭保存目录失败：目录列表缺失")
            boxes = (listing, data, meta or {})
            for box in boxes:
                if any(box.get(key) not in (None, "", False, "0", "false") for key in incomplete_keys):
                    raise RuntimeError("查询光鸭保存目录失败：目录分页不完整")
                for total_key in ("_total", "total"):
                    total = box.get(total_key)
                    if total is not None and (isinstance(total, bool) or not str(total).isdigit() or int(total) != len(items)):
                        raise RuntimeError("查询光鸭保存目录失败：目录条目数不完整")

            matched_dirs: list[dict[str, Any]] = []
            matched_file = False
            for row in items:
                if not isinstance(row, dict):
                    raise RuntimeError("查询光鸭保存目录失败：目录条目格式异常")
                name = row.get("file_name")
                is_dir = row.get("dir")
                if not isinstance(name, str) or not name.strip() or not isinstance(is_dir, bool):
                    raise RuntimeError("查询光鸭保存目录失败：目录条目信息不完整")
                if name != part:
                    continue
                if is_dir:
                    matched_dirs.append(row)
                else:
                    matched_file = True
            if len(matched_dirs) > 1:
                raise RuntimeError(f"查询光鸭保存目录失败：存在同名目录 {part}")
            if not matched_dirs:
                if matched_file:
                    raise RuntimeError(f"保存路径对应的是文件而非目录：{part}")
                return None
            next_fid = _clean_text(matched_dirs[0].get("fid"))
            if not valid_id(next_fid):
                raise RuntimeError("查询光鸭保存目录失败：目录标识无效")
            parent_id = next_fid
        return parent_id

    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        try:
            self._ensure_login()
        except Exception as exc:
            logger.debug("[guangya] get_fids ensure_login failed: %s", exc)
            return []
        results: list[dict[str, str]] = []
        for path in file_paths:
            normalized = re.sub(r"/{2,}", "/", f"/{_clean_text(path)}")
            if normalized == "/":
                results.append({"file_path": "/", "fid": "0"})
                continue
            parent_id: str | None = None
            ok = True
            for part in [item for item in normalized.split("/") if item]:
                try:
                    child = self._find_child_folder(parent_id, part)
                except Exception as exc:
                    logger.warning("无法确认光鸭目录（%s）", type(exc).__name__)
                    return []
                if child is None:
                    ok = False
                    break
                parent_id = self._pick_item_id(child)
                if not parent_id:
                    ok = False
                    break
            if ok and parent_id:
                results.append({"file_path": normalized, "fid": parent_id})
        return results

    @staticmethod
    def _task_state(payload: dict[str, Any]) -> str:
        data_obj = _extract_data(payload)
        if "data" in payload and (_has_explicit_failure(payload) or payload.get("success") is False or payload.get("ok") is False):
            return "failed"
        status = _deep_get(data_obj, "status", "taskStatus", "state")
        if status is None:
            status = _deep_get(payload, "taskStatus", "state")
        status_text = "" if status is None else str(status).strip().lower()
        messages = " ".join(
            str(obj[key]) for obj in (payload, data_obj) if isinstance(obj, dict)
            for key in ("message", "msg", "errorMessage", "error_message", "detail") if obj.get(key)
        ).lower()
        if status_text in {"5", "-1", "fail", "failed", "error"} or re.search(r"失败|错误|fail|error", messages):
            return "failed"
        # 外层 success 只确认请求成功。即使返回终态，消息明确否认完成时也必须继续轮询。
        if status_text not in {"2", "done", "success", "succeeded", "completed", "finished"}:
            return "pending"
        if re.search(r"[未没不].{0,8}完成|进行中|处理中|等待|排队|pending|running|processing|"
                     r"queued|waiting|in progress|incomplete|unfinished|not\s+(?:yet\s+)?(?:done|finished|completed?)", messages):
            return "pending"
        return "done"

    def _task_is_done(self, payload: dict[str, Any]) -> bool:
        return self._task_state(payload) == "done"

    def _task_is_failed(self, payload: dict[str, Any]) -> bool:
        return self._task_state(payload) == "failed"

    def save_file(
        self,
        fid_list: List[str],
        fid_token_list: List[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: List[str] | None = None,
    ) -> Dict:
        try:
            self._ensure_login()
            cleaned_fids = [_clean_text(fid) for fid in fid_list if _clean_text(fid)]
            if not cleaned_fids or not all(valid_id(fid) for fid in fid_list) or not _clean_text(to_pdir_fid):
                raise ValueError("请选择有效的转存文件和目标目录")
            token_payload = self._parse_stoken(stoken, pwd_id)
            access_token = _clean_text(token_payload.get("access_token"))
            if not access_token:
                return {"code": 1, "message": "分享访问令牌获取失败", "data": {}}
            dest_fid = self._normalize_output_fid(to_pdir_fid)
            before_items = None
            if file_names:
                before_items = self.snapshot_dest_dir_items(dest_fid, max_items=1000)
            payload = self._client.share_restore(access_token, cleaned_fids, parent_id="" if dest_fid == "0" else dest_fid)
            self._raise_if_failed(payload, "转存失败")
            task_id = self._extract_task_id(payload)
            if task_id:
                task_done = False
                for _ in range(20):
                    status_payload = self._client.get_task_status(task_id)
                    if self._task_is_failed(status_payload):
                        raise RuntimeError(_extract_message(status_payload, "转存任务失败"))
                    if self._task_is_done(status_payload):
                        task_done = True
                        break
                    time.sleep(1)
                if not task_done:
                    raise RuntimeError(f"光鸭异步转存任务超时未完成（task_id={task_id}）")
            aligned = self.align_saved_fids_from_dir(dest_fid, file_names, before_items=before_items, max_items=1000, timeout_seconds=30, interval_seconds=1, accept_partial_best=True)
            return {"code": 0, "message": "success", "data": {"task_id": task_id or f"guangya_sync_{int(time.time())}", "save_as_top_fids": aligned, "_sync": True}}
        except Exception as exc:
            return {"code": 1, "message": str(exc), "data": {}}

    supports_create_share: bool = True

    def create_share(self, fids: List[str], *, expire_days: int = 1, password: str = "") -> Dict[str, Any]:
        from app.extensions.adapters.drive_share_ops import guangya_create_share
        return guangya_create_share(self, fids, expire_days=expire_days, password=password)

    def delete_share(self, share_id: str) -> Dict[str, Any]:
        from app.extensions.adapters.drive_share_ops import guangya_delete_share
        return guangya_delete_share(self, share_id)

    def query_task(self, task_id: str) -> Dict:
        try:
            if not _clean_text(task_id) or _clean_text(task_id).startswith("guangya_sync_"):
                return {"code": 0, "message": "ok", "data": {"status": 2, "save_as": {"save_as_top_fids": []}}}
            self._ensure_login()
            payload = self._client.get_task_status(_clean_text(task_id))
            if self._task_is_failed(payload):
                return {"code": 1, "message": _extract_message(payload, "转存任务失败"), "data": {"save_as": {"save_as_top_fids": []}}}
            status = 2 if self._task_is_done(payload) else 1
            return {"code": 0, "message": "ok", "data": {"status": status, "save_as": {"save_as_top_fids": []}}}
        except Exception as exc:
            return {"code": 1, "message": str(exc), "data": {"save_as": {"save_as_top_fids": []}}}
