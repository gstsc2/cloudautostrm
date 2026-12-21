# -*- coding: utf-8 -*-
import base64
import html
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse, unquote
from xml.etree import ElementTree as ET

import requests

from .listing_page import page_request
from ._parts_a1b import tianyi
from app.extensions.adapters.base_adapter import (
    AdapterProtocolError,
    BaseCloudDriveAdapter,
    parse_remote_timestamp_s,
)
from app.extensions.adapters.drive_auth import DriveAuthRequired
from app.extensions.adapters.preview_budget import count_detail_request

logger = logging.getLogger(__name__)
_global_config_saver = None


def set_config_saver(config_path: Any):
    global _global_config_saver
    if callable(config_path):
        _global_config_saver = config_path


def _entry_id(entry: dict, *keys: str) -> str:
    # 天翼同步盘的数字 ID 为 0，不能用 or 回退。
    return next((str(entry[key]) for key in keys if entry.get(key) not in (None, "")), "")


class Cloud189CaptchaRequired(Exception):
    def __init__(self, captcha_token: str, image_bytes: bytes, context: Dict[str, str]):
        super().__init__("captcha required")
        self.captcha_token = captcha_token
        self.image_bytes = image_bytes
        self.context = context


class Cloud189SecondValidRequired(Exception):
    def __init__(self, message: str, context: Dict[str, Any]):
        super().__init__(message)
        self.context = context


class Cloud189Adapter(BaseCloudDriveAdapter):
    DRIVE_TYPE = "cloud189"
    DRIVE_NAME = "天翼云盘"
    CONFIG_FORMAT = "kv"
    supports_move: bool = True
    # R2-151 / R2-149: 天翼 open DELETE 批量接口为物理删除（不进网盘回收站）
    delete_semantics: str = "permanent"
    supports_recycle: bool = False
    default_config = {
        "username": "",
        "password": "",
        "ssoncookie": "",
        "family_id": "",
        "lsdir_cache_path": "",
        "static_lsdir_cache_path": "",
        "strm_scan_path": "",
        "strm_output_subdir": "",
        "protocol": "pc",
        "name": "",
        "debug": False,
    }
    config_fields = [
        {
            "key": "username",
            "label": "用户名",
            "description": "天翼云盘登录用户名。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "password",
            "label": "密码",
            "description": "天翼云盘登录密码；如已填写 ssoncookie 可留空。",
            "input_type": "password",
            "required": False,
            "secret": True,
            "placeholder": "",
        },
        {
            "key": "ssoncookie",
            "label": "SSO Cookie",
            "description": "已获取到的登录态；支持 ssoncookie 或 SSON。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "ssoncookie",
        },
        {
            "key": "family_id",
            "label": "家庭云 ID",
            "description": "可选；配置后同家庭组多账号可共享家庭云空间，CAS 灾备与 302 播放优先使用家庭云。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "lsdir_cache_path",
            "label": "缓存路径",
            "description": "目录缓存刷新与网盘同步默认范围使用的根目录（网盘内路径）。",
            "input_type": "text",
            "required": True,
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
        {
            "key": "protocol",
            "label": "协议",
            "description": "请求协议，默认 pc。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "pc",
        },
        {
            "key": "name",
            "label": "账户别名",
            "description": "可选，用于区分多个天翼云盘账户。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "debug",
            "label": "调试模式",
            "description": "开启后输出更多调试日志。",
            "input_type": "switch",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
    ]

    HOST_URL = "https://cloud.189.cn"
    AUTH_URL = "https://open.e.189.cn/api/logbox/oauth2/"
    API_URL = "https://api.cloud.189.cn"
    OPEN_PC_CLIENT_TYPE = "TELEPC"
    OPEN_VERSION = "6.2"
    OPEN_CHANNEL_ID = "web_cloud.189.cn"

    PC_APP_ID = 8025431004
    PC_CLIENT_TYPE = 10020
    PC_RETURN_URL = "https://cloud.189.cn/main.action"

    RSA_KEY = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDY7mpaUysvgQkbp0iIn2ezoUyh
i1zPFn0HCXloLFWT7uoNkqtrphpQ/63LEcPz1VYzmDuDIf3iGxQKzeoHTiVMSmW6
FlhDeqVOG094hFJvZeK4OzA6HVwzwnEW5vIZ7d+u61RV1bsFxmB68+8JXs3ycGcE
4anY+YzZJcyOcEGKVQIDAQAB
-----END PUBLIC KEY-----"""

    _B64MAP = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    _BI_RM = list("0123456789abcdefghijklmnopqrstuvwxyz")

    WEB_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    )

    def __init__(
        self,
        cookie: str = "",
        index: int = 0,
        config: dict | None = None,
        account_name: str = "",
        no_login: bool = False,
    ):
        super().__init__(cookie, index, config=config, no_login=no_login)
        self._cookie_kv = {str(k): v for k, v in self.config.items()}
        self._user_name = self._cookie_kv.get("username") or self._cookie_kv.get("mobile") or ""
        self._password = self._cookie_kv.get("password") or self._cookie_kv.get("passWord") or ""
        self._ssoncookie = self._cookie_kv.get("ssoncookie") or self._cookie_kv.get("SSON") or ""
        self._family_id = (self._cookie_kv.get("family_id") or self._cookie_kv.get("familyId") or "").strip()
        raw_space = str(self._cookie_kv.get("storage_space") or "personal").strip().lower()
        self._storage_space = raw_space
        self._protocol = (self._cookie_kv.get("protocol") or "pc").strip().lower()
        self._account_name = self._cookie_kv.get("name") or account_name or f"cloud189用户{self.index}"
        self._debug = (
            str(self._cookie_kv.get("debug", "")).strip().lower() in ("1", "true", "yes", "on")
            or os.environ.get("CLOUD_AUTO_SAVE_CLOUD189_DEBUG", "").strip() == "1"
        )

        self._session = self._apply_proxy_to_session(requests.Session())
        self._session.headers.update(
            {
                "User-Agent": self.WEB_USER_AGENT,
                "Referer": "https://open.e.189.cn/",
                "Accept": "application/json;charset=UTF-8",
            }
        )
        if self._debug:
            logger.setLevel(logging.DEBUG)

        self._last_share_code = ""
        self._auth_state: Dict[str, Any] | None = None

    def _request(
        self,
        method: str,
        url: str,
        *,
        raise_status: bool = True,
        timeout: int | float = 15,
        allow_redirects: bool | None = None,
        **kwargs,
    ) -> requests.Response:
        if allow_redirects is not None:
            kwargs["allow_redirects"] = allow_redirects
        if url.endswith(("createBatchTask.action", "moveFile.action")):
            kwargs["idempotent"] = False
        self._throttle_request()
        resp = self._request_with_retry(method, url, session=self._session, timeout=timeout, **kwargs)
        if raise_status:
            resp.raise_for_status()
        return resp

    def _request_json(self, method: str, url: str, **kwargs) -> Any:
        resp = self._request(method, url, **kwargs)
        payload = self._safe_json_dict(resp, context="cloud189")
        if url.endswith("/family/file/listFiles.action"):
            folders, files = self._folder_and_file_lists(payload.get("fileListAO"))
            if any(not isinstance(row, dict) or row.get("id") in (None, "") or not row.get("name") for row in folders + files):
                raise AdapterProtocolError("天翼家庭云文件清单不完整")
        return payload

    def _request_text(self, method: str, url: str, **kwargs) -> str:
        resp = self._request(method, url, **kwargs)
        return resp.text or ""

    def _mask_mobile(self, mobile: str) -> str:
        s = str(mobile or "").strip()
        if len(s) < 7:
            return s
        return f"{s[:3]}****{s[-4:]}"

    def _tail(self, value: str, n: int = 6) -> str:
        s = str(value or "").strip()
        if not s:
            return ""
        return s[-n:] if len(s) > n else s

    def _mask_passcode(self, value: str) -> str:
        s = str(value or "").strip()
        if not s:
            return ""
        if len(s) <= 1:
            return "*"
        return f"{s[0]}***"

    def _snippet(self, text: str, n: int = 200) -> str:
        s = str(text or "").replace("\n", " ").replace("\r", " ").strip()
        if len(s) <= n:
            return s
        return s[:n]

    def _open_client_suffix(self) -> Dict[str, str]:
        return {
            "clientType": self.OPEN_PC_CLIENT_TYPE,
            "version": self.OPEN_VERSION,
            "channelId": self.OPEN_CHANNEL_ID,
            "rand": f"{uuid.uuid4().int % 100000}_{uuid.uuid4().int % 10000000000}",
        }

    def _persist_open_tokens(self, access_token: str, refresh_token: str) -> None:
        at = str(access_token or "").strip()
        rt = str(refresh_token or "").strip()
        if not rt:
            return
        self._cookie_kv["refresh_token"] = rt
        if at:
            self._cookie_kv["access_token"] = at
        self.cookie = self._cookie_kv_to_str(self._cookie_kv)
        self._persist_cookie()

    def _open_token_request(
        self,
        session: requests.Session,
        method: str,
        url: str,
        *,
        raise_status: bool = True,
        timeout: int | float = 20,
        **kwargs,
    ) -> requests.Response:
        self._throttle_request()
        resp = session.request(method=method, url=url, timeout=timeout, **kwargs)
        if raise_status:
            resp.raise_for_status()
        return resp

    def _open_token_init_login_params(self, session: requests.Session) -> Dict[str, str]:
        resp = self._open_token_request(
            session,
            "GET",
            f"{self.HOST_URL}/api/portal/unifyLoginForPC.action",
            params={
                "appId": str(self.PC_APP_ID),
                "clientType": str(self.PC_CLIENT_TYPE),
                "returnURL": "https://m.cloud.189.cn/zhuanti/2020/loginErrorPc/index.html",
                "timeStamp": str(int(time.time() * 1000)),
            },
            timeout=20,
        )
        text = resp.text or ""

        def _must_find(pattern: str, label: str) -> str:
            match = re.search(pattern, text)
            if not match:
                raise RuntimeError(f"open token login missing {label}")
            return str(match.group(1) or "").strip()

        lt = _must_find(r'lt = "(.+?)"', "lt")
        param_id = _must_find(r'paramId = "(.+?)"', "paramId")
        req_id = _must_find(r'reqId = "(.+?)"', "reqId")
        captcha_token = _must_find(r"'captchaToken' value='(.+?)'", "captchaToken")

        enc_resp = self._open_token_request(
            session,
            "POST",
            "https://open.e.189.cn/api/logbox/config/encryptConf.do",
            data={"appId": str(self.PC_APP_ID)},
            timeout=20,
        )
        enc = enc_resp.json()
        data = enc.get("data") if isinstance(enc, dict) else None
        if not isinstance(data, dict):
            raise RuntimeError("open token encryptConf invalid")

        return {
            "lt": lt,
            "paramId": param_id,
            "reqId": req_id,
            "captchaToken": captcha_token,
            "pre": str(data.get("pre") or ""),
            "pubKey": str(data.get("pubKey") or ""),
        }

    def _open_token_need_captcha(self, session: requests.Session, login_params: Dict[str, str]) -> bool:
        enc_user = self._encrypt_for_login(login_params, self._user_name)
        resp = self._open_token_request(
            session,
            "POST",
            f"{self.AUTH_URL}needcaptcha.do",
            headers={"REQID": str(login_params.get("reqId") or "")},
            data={
                "appKey": str(self.PC_APP_ID),
                "accountType": "02",
                "userName": enc_user,
            },
            timeout=20,
        )
        body = (resp.text or "").strip()
        return body != "0"

    def _open_token_login_submit(
        self,
        session: requests.Session,
        login_params: Dict[str, str],
        *,
        validate_code: str = "",
        raise_second_valid: bool = False,
    ) -> str:
        enc_user = self._encrypt_for_login(login_params, self._user_name)
        enc_pwd = self._encrypt_for_login(login_params, self._password)
        return_url = "https://m.cloud.189.cn/zhuanti/2020/loginErrorPc/index.html"
        resp = self._open_token_request(
            session,
            "POST",
            f"{self.AUTH_URL}loginSubmit.do",
            headers={
                "REQID": str(login_params.get("reqId") or ""),
                "lt": str(login_params.get("lt") or ""),
            },
            data={
                "appKey": str(self.PC_APP_ID),
                "accountType": "02",
                "userName": enc_user,
                "password": enc_pwd,
                "validateCode": str(validate_code or "").strip(),
                "captchaToken": str(login_params.get("captchaToken") or ""),
                "returnUrl": return_url,
                "dynamicCheck": "FALSE",
                "clientType": str(self.PC_CLIENT_TYPE),
                "cb_SaveName": "1",
                "isOauth2": "false",
                "state": "",
                "paramId": str(login_params.get("paramId") or ""),
            },
            timeout=20,
        )
        j = resp.json()
        if not isinstance(j, dict):
            raise RuntimeError("open token login invalid response")
        result = int(j.get("result", 1))
        if result in (-133, -134):
            self._open_token_second_valid_required = True
            msg = str(j.get("msg") or f"获取天翼 302 令牌需要二次设备校验（result={result}）")
            self._last_open_token_error = msg
            if raise_second_valid:
                ctx = dict(login_params)
                ctx["appKey"] = str(self.PC_APP_ID)
                ctx["returnUrl"] = return_url
                ctx["second_mode"] = "sms" if result == -133 else "psw"
                for k in ("mobile", "showName", "apToken", "isSystem", "romaSecondAuth"):
                    if k in j:
                        ctx[k] = j.get(k)
                raise Cloud189SecondValidRequired(msg, ctx)
            raise RuntimeError(f"open token login requires second validation result={result}")
        to_url = str(j.get("toUrl") or "").strip()
        if result != 0 or not to_url:
            raise RuntimeError(str(j.get("msg") or "open token login failed"))
        return to_url

    def _exchange_open_tokens_from_redirect(self, session: requests.Session, redirect_url: str) -> Tuple[str, str] | None:
        logger.info(f"[cloud189] getSessionForPC start: redirect_tail={self._tail(redirect_url, 24)}")
        resp = self._open_token_request(
            session,
            "POST",
            f"{self.API_URL}/getSessionForPC.action",
            params={**self._open_client_suffix(), "redirectURL": redirect_url},
            raise_status=False,
            timeout=20,
        )
        try:
            resp.raise_for_status()
        except Exception as e:
            logger.warning(f"[cloud189] getSessionForPC http={getattr(resp, 'status_code', '?')} err={e}")
            return None
        try:
            j = resp.json()
        except Exception:
            logger.warning(f"[cloud189] getSessionForPC decode failed: {self._snippet(resp.text)}")
            return None
        if not isinstance(j, dict):
            logger.warning(f"[cloud189] getSessionForPC invalid payload: {self._snippet(str(j))}")
            return None
        if j.get("res_code") not in (None, 0, "0"):
            logger.warning(
                f"[cloud189] getSessionForPC failed: res_code={j.get('res_code')} msg={self._snippet(j.get('res_message') or j.get('msg') or '')}"
            )
            return None
        access_token = str(j.get("accessToken") or "").strip()
        refresh_token = str(j.get("refreshToken") or "").strip()
        if not refresh_token:
            logger.warning("[cloud189] getSessionForPC ok but refreshToken empty")
            return None
        logger.info(
            f"[cloud189] getSessionForPC ok: access_tail={self._tail(access_token)} refresh_tail={self._tail(refresh_token)}"
        )
        return access_token, refresh_token

    def start_open_token_auth(self) -> bool:
        """R2-58: 在隔离 Session 中主动发起天翼 302 open token 登录；遇二次校验抛 DriveAuthRequired 走短信闭环，绝不破坏已登录 SSON。"""
        if not self._user_name or not self._password:
            raise RuntimeError("请先在账号配置中填写天翼云盘账号与密码，再获取 302 令牌")

        session = requests.Session()
        self._apply_proxy_to_session(session)
        session.headers.update(
            {
                "User-Agent": self.WEB_USER_AGENT,
                "Accept": "application/json;charset=UTF-8",
                "Referer": self.HOST_URL,
            }
        )
        login_params = self._open_token_init_login_params(session)
        try:
            redirect_url = self._open_token_login_submit(
                session,
                login_params,
                raise_second_valid=True,
            )
        except Cloud189SecondValidRequired as e:
            ctx = dict(e.context or {})
            self._auth_state = {
                "method": "sms",
                "stage": "open_token",
                "context": ctx,
                "session": session,
            }
            raise DriveAuthRequired(
                method="sms",
                message=str(e) or "获取天翼 302 令牌需要短信二次校验",
                payload={
                    "mobile": self._mask_mobile(str(ctx.get("mobile") or "")),
                    "show_name": str(ctx.get("showName") or ""),
                    "second_mode": str(ctx.get("second_mode") or "sms"),
                    "stage": "open_token",
                },
                adapter=self,
            )

        tokens = self._exchange_open_tokens_from_redirect(session, redirect_url)
        if not tokens:
            raise RuntimeError("天翼开放平台未返回有效的 refresh_token，请稍后重试")
        self._persist_open_tokens(tokens[0], tokens[1])
        self.last_token_obtained = True
        self.last_token_pending = False
        self._auth_state = None
        return True

    def _fetch_open_tokens(self, *, validate_code: str = "") -> Tuple[str, str] | None:
        self._open_token_second_valid_required = False
        self._last_open_token_error = None
        existing_refresh = str(
            self._cookie_kv.get("refresh_token") or self._cookie_kv.get("refreshToken") or ""
        ).strip()
        if existing_refresh:
            from app.core.net_safety import is_masked_secret_placeholder

            if not is_masked_secret_placeholder(existing_refresh):
                logger.info(f"[cloud189] skip getSessionForPC: refresh_token exists tail={self._tail(existing_refresh)}")
                return None
        if not self._user_name or not self._password:
            logger.warning("[cloud189] skip independent token login: username/password missing")
            return None

        session = requests.Session()
        self._apply_proxy_to_session(session)
        session.headers.update(
            {
                "User-Agent": self.WEB_USER_AGENT,
                "Accept": "application/json;charset=UTF-8",
                "Referer": self.HOST_URL,
            }
        )

        logger.info("[cloud189] independent token login start")
        try:
            login_params = self._open_token_init_login_params(session)
            if self._open_token_need_captcha(session, login_params):
                logger.warning("[cloud189] independent token login requires captcha, skip")
                return None
            redirect_url = self._open_token_login_submit(session, login_params, validate_code=validate_code)
            logger.info(f"[cloud189] getSessionForPC start: redirect_tail={self._tail(redirect_url, 24)}")
            resp = self._open_token_request(
                session,
                "POST",
                f"{self.API_URL}/getSessionForPC.action",
                params={**self._open_client_suffix(), "redirectURL": redirect_url},
                raise_status=False,
                timeout=20,
            )
            try:
                resp.raise_for_status()
            except Exception as e:
                logger.warning(f"[cloud189] getSessionForPC http={getattr(resp, 'status_code', '?')} err={e}")
                return None
            try:
                j = resp.json()
            except Exception:
                logger.warning(f"[cloud189] getSessionForPC decode failed: {self._snippet(resp.text)}")
                return None
            if not isinstance(j, dict):
                logger.warning(f"[cloud189] getSessionForPC invalid payload: {self._snippet(str(j))}")
                return None
            if j.get("res_code") not in (None, 0, "0"):
                logger.warning(
                    f"[cloud189] getSessionForPC failed: res_code={j.get('res_code')} msg={self._snippet(j.get('res_message') or j.get('msg') or '')}"
                )
                return None
            access_token = str(j.get("accessToken") or "").strip()
            refresh_token = str(j.get("refreshToken") or "").strip()
            if not refresh_token:
                logger.warning("[cloud189] getSessionForPC ok but refreshToken empty")
                return None
            logger.info(
                f"[cloud189] getSessionForPC ok: access_tail={self._tail(access_token)} refresh_tail={self._tail(refresh_token)}"
            )
            return access_token, refresh_token
        except Exception as e:
            self._last_open_token_error = str(e)
            logger.warning(f"[cloud189] independent token login failed: {e}")
            return None

    def _ensure_open_tokens_after_login(self, source: str, *, validate_code: str = "") -> bool:
        try:
            tokens = self._fetch_open_tokens(validate_code=validate_code)
            if tokens:
                self._persist_open_tokens(tokens[0], tokens[1])
                self.last_token_obtained = True
                self.last_token_pending = False
                logger.info(f"[cloud189] persisted open tokens: source={source} refresh_tail={self._tail(tokens[1])}")
                return True
            self.last_token_obtained = False
            self.last_token_pending = bool(getattr(self, "_open_token_second_valid_required", False))
            logger.warning(f"[cloud189] open tokens unavailable: source={source} token_pending={self.last_token_pending}")
            return False
        except Exception as e:
            self.last_token_obtained = False
            self.last_token_pending = bool(getattr(self, "_open_token_second_valid_required", False))
            logger.warning(f"[cloud189] get open tokens failed: source={source} err={e}")
            return False

    def _finalize_login(self) -> Any:
        info = self._get_logined_infos() or {}
        cookies = self._session.cookies.get_dict()
        sson = cookies.get("SSON") or ""
        if sson:
            self._cookie_kv["ssoncookie"] = sson
            self._cookie_kv["SSON"] = sson
            self._ssoncookie = sson
        for k in ("OPENINFO", "DEVICEID", "GUID", "LT", "JSESSIONID", "pageOp", "GRAYNUMBER"):
            v = cookies.get(k) or ""
            if v:
                self._cookie_kv[k] = v
        if sson:
            self._cookie_kv["cookiejar"] = self._export_cookiejar_b64()
            self.cookie = self._cookie_kv_to_str(self._cookie_kv)
            self._persist_cookie()
        self.is_active = True
        self.nickname = (info or {}).get("nickname") or self._account_name
        self._auth_state = None
        return info

    def submit_captcha(self, captcha_code: str) -> Any:
        if not self._auth_state or self._auth_state.get("method") != "captcha":
            raise RuntimeError("验证码会话已失效，请重新获取")
        stage = str(self._auth_state.get("stage") or "login").strip().lower()
        login_params = dict(self._auth_state.get("context") or {})
        if stage == "sms_login_send":
            phone = str(self._auth_state.get("phone") or self._user_name or "").strip()
            if not phone:
                raise RuntimeError("手机号不能为空")
            self._sms_login_send(login_params, phone, validate_code=str(captcha_code or "").strip())
            self._auth_state = {
                "method": "sms",
                "stage": "sms_login",
                "context": login_params,
                "phone": phone,
            }
            raise DriveAuthRequired(
                method="sms",
                message="图形验证码校验通过，短信验证码已发送，请输入收到的短信验证码",
                payload={
                    "mobile": self._mask_mobile(phone),
                    "raw_phone": phone,
                    "stage": "sms_login",
                    "second_mode": "sms",
                    "sms_sent": True,
                    "cooldown_seconds": 60,
                    "editable_phone": True,
                },
                adapter=self,
            )
        j = self._login_submit(self._user_name, self._password, captcha_code or "", login_params)
        if isinstance(j, dict) and int(j.get("result", 1)) == 0:
            to_url = j.get("toUrl") or ""
            if to_url:
                self._session.get(to_url, timeout=15)
                self._ensure_open_tokens_after_login("captcha")
            self._finalize_login()
            return True
        if isinstance(j, dict) and int(j.get("result", 1)) in (-133, -134):
            result = int(j.get("result", 1))
            msg = j.get("msg") or "需要二次设备校验"
            ctx = dict(login_params)
            ctx["second_mode"] = "sms" if result == -133 else "psw"
            for k in ("mobile", "showName", "apToken", "isSystem", "romaSecondAuth"):
                if k in j:
                    ctx[k] = j.get(k)
            self._auth_state = {"method": "sms", "context": ctx}
            raise DriveAuthRequired(
                method="sms",
                message=msg,
                payload={
                    "mobile": self._mask_mobile(str(ctx.get("mobile") or "")),
                    "show_name": str(ctx.get("showName") or ""),
                    "second_mode": str(ctx.get("second_mode") or ""),
                },
                adapter=self,
            )
        msg = (j or {}).get("msg") if isinstance(j, dict) else ""
        raise RuntimeError(msg or "验证码校验失败")

    def start_sms_login(self, phone: str = "") -> Dict[str, Any]:
        """v2.30.0 / v3.2.0: 发起天翼云盘「手机号 + 短信验证码」一键直登会话（免输密码，open.e.189.cn web/sendSmsCode.do + loginSubmit.do dynamicCheck=TRUE）。"""
        target_phone = str(phone or self._user_name or "").strip()
        try:
            self._session.cookies.clear()
        except Exception as exc:
            logger.debug("[cloud189] start_sms_login clear cookies ignored: %s", exc)
        try:
            self._session.headers.pop("Cookie", None)
        except Exception as exc:
            logger.debug("[cloud189] start_sms_login pop Cookie header ignored: %s", exc)
        login_params = self._get_login_url_params()
        self._auth_state = {
            "method": "sms",
            "stage": "sms_login",
            "context": dict(login_params),
            "phone": target_phone,
        }
        return {
            "mobile": self._mask_mobile(target_phone) if target_phone else "",
            "raw_phone": target_phone,
            "stage": "sms_login",
            "second_mode": "sms",
            "cooldown_seconds": 60,
            "editable_phone": True,
            "hint": "输入天翼云盘绑定手机号，点击获取短信验证码即可直接登录（无需密码）。",
        }

    def _sms_need_captcha(self, login_params: Dict[str, Any], phone: str) -> bool:
        url = f"{self.AUTH_URL}smsNeedcaptcha.do"
        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        app_key = str(login_params.get("appKey") or "cloud")
        enc_mobile = self._encrypt_for_login(login_params, phone)
        resp = self._request(
            "POST",
            url,
            data={"mobile": enc_mobile, "appKey": app_key},
            headers={"lt": lt, "reqId": req_id, "REQID": req_id},
            timeout=15,
            raise_status=False,
        )
        body = (resp.text or "").strip()
        # open.e.189.cn JS: 0=需要图形验证码, 1=不需要
        return body == "0"

    def _sms_login_send(self, login_params: Dict[str, Any], phone: str, *, validate_code: str = "") -> Dict[str, Any]:
        url = f"{self.AUTH_URL}web/sendSmsCode.do"
        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        app_key = str(login_params.get("appKey") or "cloud")
        if not (lt and req_id):
            raise RuntimeError("短信登录会话已失效，请重新发起")
        enc_mobile = self._encrypt_for_login(login_params, phone)
        has_captcha = bool(str(validate_code or "").strip())
        data = {
            "version": "v2.0",
            "mobile": enc_mobile,
            "appKey": app_key,
            "captchaType": str(login_params.get("captchaType") or "1") if has_captcha else "",
            "captchaToken": str(login_params.get("captchaToken") or "") if has_captcha else "",
            "validateCode": str(validate_code or "").strip() if has_captcha else "",
        }
        resp = self._request_json(
            "POST",
            url,
            data=data,
            headers={"lt": lt, "reqId": req_id, "REQID": req_id},
            timeout=20,
        )
        if not isinstance(resp, dict):
            raise RuntimeError("天翼短信发送接口返回异常")
        result_code = int(resp.get("result", -1))
        if result_code == 0:
            return {
                "ok": True,
                "result": 0,
                "mobile": self._mask_mobile(phone),
                "cooldown_seconds": 60,
                "message": "短信验证码已发送，请查收",
            }
        if result_code in (20104, 51129):
            raise RuntimeError("验证码发送次数过多，请 24 小时后重试")
        if result_code == 20107:
            raise RuntimeError("无效的手机号码，请检查后重新输入")
        if result_code == -10320:
            raise RuntimeError("当前账号暂不支持直接短信登录，请改用扫码或账密登录")
        raise RuntimeError(str(resp.get("msg") or f"发送短信失败（错误码 {result_code}）"))

    def _sms_login_submit(self, login_params: Dict[str, Any], phone: str, sms_code: str) -> Dict[str, Any]:
        submit_params = dict(login_params)
        submit_params["dynamicCheck"] = "TRUE"
        return self._login_submit(phone, sms_code, "", submit_params)

    def send_sms(self, phone: str = "", captcha_code: str = "") -> Dict[str, Any]:
        if not self._auth_state or self._auth_state.get("method") != "sms":
            raise RuntimeError("短信会话已失效，请重新获取")
        stage = str(self._auth_state.get("stage") or "login").strip().lower()
        login_params = dict(self._auth_state.get("context") or {})
        if stage == "sms_login":
            target_phone = str(phone or self._auth_state.get("phone") or self._user_name or "").strip()
            if not re.fullmatch(r"1\d{10}", target_phone):
                raise RuntimeError("请输入正确的 11 位中国大陆手机号")
            self._auth_state["phone"] = target_phone
            code_val = str(captcha_code or "").strip()
            if not code_val and self._sms_need_captcha(login_params, target_phone):
                captcha_token, _, img = self._get_captcha_image(login_params)
                ctx = dict(login_params)
                ctx["captchaToken"] = captcha_token
                ctx["captchaType"] = "1"
                self._auth_state = {
                    "method": "captcha",
                    "stage": "sms_login_send",
                    "context": ctx,
                    "phone": target_phone,
                }
                raise DriveAuthRequired(
                    method="captcha",
                    message="发送短信前需输入图形验证码",
                    payload={
                        "image_base64": base64.b64encode(img).decode("ascii") if img else "",
                        "captcha_token": captcha_token,
                        "stage": "sms_login_send",
                        "mobile": self._mask_mobile(target_phone),
                    },
                    adapter=self,
                )
            return self._sms_login_send(login_params, target_phone, validate_code=code_val)
        if str(login_params.get("second_mode") or "").lower() != "sms":
            raise RuntimeError("当前账号未开启短信验证")
        mobile = str(login_params.get("mobile") or "")
        iso_session = self._auth_state.get("session")
        raw = self._second_valid_send_sms(login_params, mobile, session=iso_session)
        if isinstance(raw, dict):
            code = int(raw.get("result", 0))
            if code != 0:
                if code in (20104, 51129):
                    raise RuntimeError("验证码发送次数过多，请 24 小时后重试")
                if code == 20107:
                    raise RuntimeError("无效的手机号码，请检查账号绑定手机")
                raise RuntimeError(str(raw.get("msg") or f"发送短信失败（错误码 {code}）"))
            raw.setdefault("cooldown_seconds", 60)
            raw.setdefault("mobile", self._mask_mobile(mobile))
        return raw

    def submit_sms(self, sms_code: str) -> Any:
        if not self._auth_state or self._auth_state.get("method") != "sms":
            raise RuntimeError("短信会话已失效，请重新获取")
        stage = str(self._auth_state.get("stage") or "login").strip().lower()
        login_params = dict(self._auth_state.get("context") or {})
        code_clean = str(sms_code or "").strip()
        if not code_clean:
            raise RuntimeError("请输入短信验证码")
        if stage == "sms_login":
            phone = str(self._auth_state.get("phone") or self._user_name or "").strip()
            if not phone:
                raise RuntimeError("请先输入手机号并发送短信验证码")
            resp = self._sms_login_submit(login_params, phone, code_clean)
            if isinstance(resp, dict) and int(resp.get("result", 1)) == 0:
                to_url = str(resp.get("toUrl") or "").strip()
                self._user_name = phone
                self._cookie_kv["username"] = phone
                if to_url:
                    self._session.get(to_url, timeout=15)
                    if self._password:
                        self._ensure_open_tokens_after_login("sms_login")
                self._finalize_login()
                return True
            msg = (resp or {}).get("msg") if isinstance(resp, dict) else ""
            raise RuntimeError(msg or "短信验证码错误或已过期")
        if str(login_params.get("second_mode") or "").lower() != "sms":
            raise RuntimeError("当前账号未开启短信验证")
        mobile = str(login_params.get("mobile") or "")
        iso_session = self._auth_state.get("session")
        resp = self._second_valid_submit_sms(login_params, mobile, self._user_name, code_clean, session=iso_session)
        if isinstance(resp, dict) and int(resp.get("result", 1)) == 0:
            to_url = str(resp.get("toUrl") or "").strip()
            if stage == "open_token":
                if not to_url:
                    raise RuntimeError("短信校验成功但未返回 open 平台重定向地址")
                tokens = self._exchange_open_tokens_from_redirect(iso_session or self._session, to_url)
                if not tokens:
                    raise RuntimeError("短信校验通过但未能换取到 refresh_token，请重试")
                self._persist_open_tokens(tokens[0], tokens[1])
                self.last_token_obtained = True
                self.last_token_pending = False
                self._auth_state = None
                return True
            if to_url:
                self._session.get(to_url, timeout=15)
                # R2-47: 将本次短信验证码透传给独立 open token 登录链，并记录 token_got/token_pending
                self._ensure_open_tokens_after_login("sms", validate_code=code_clean)
            self._finalize_login()
            return True
        msg = (resp or {}).get("msg") if isinstance(resp, dict) else ""
        raise RuntimeError(msg or "短信校验失败")

    # ----------------------------------------------------------------
    #  官方 App 二维码扫码登录（open.e.189.cn）
    # ----------------------------------------------------------------

    @classmethod
    def start_qrcode_auth(
        cls,
        config: Optional[Dict[str, Any]] = None,
        *,
        client_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """初始化天翼云盘官方扫码会话，返回 PNG 二维码 Data URI。"""
        helper = cls(cookie="", config=config or {}, no_login=True)
        try:
            login_params = helper._get_login_url_params()
            lt = str(login_params.get("lt") or "")
            req_id = str(login_params.get("reqId") or "")
            app_id = str(login_params.get("appKey") or login_params.get("appId") or "cloud")
            headers = {
                "lt": lt,
                "reqId": req_id,
                "reqid": req_id,
                "Origin": "https://open.e.189.cn",
                "Referer": "https://open.e.189.cn/",
            }
            uuid_resp = helper._request_json(
                "POST",
                f"{cls.AUTH_URL}getUUID.do",
                data={"appId": app_id},
                headers=headers,
                timeout=15,
            )
            if not isinstance(uuid_resp, dict) or int(uuid_resp.get("result", 1)) != 0:
                return {"success": False, "message": str((uuid_resp or {}).get("msg") or "获取天翼二维码 UUID 失败")}
            qr_uuid = str(uuid_resp.get("uuid") or "").strip()
            encry_uuid = str(uuid_resp.get("encryuuid") or "").strip()
            encode_uuid = str(uuid_resp.get("encodeuuid") or "").strip()
            if not encry_uuid or not (qr_uuid or encode_uuid):
                return {"success": False, "message": "天翼云盘返回的二维码参数不完整"}

            # R2-22: 天翼 image.do 需要传 getUUID.do 返回的完整 uuid（否则返回失效占位图）
            img_resp = helper._request(
                "GET",
                f"{cls.AUTH_URL}image.do",
                params={"uuid": qr_uuid or encode_uuid, "REQID": req_id},
                headers=headers,
                timeout=15,
            )
            img_bytes = img_resp.content or b""
            if img_bytes:
                qr_image = f"data:image/png;base64,{base64.b64encode(img_bytes).decode('ascii')}"
            else:
                from app.utils.qrcode_svg import render_qrcode_data_uri

                qr_image = render_qrcode_data_uri(qr_uuid or encode_uuid)

            return {
                "success": True,
                "data": {
                    "status": "NEW",
                    "message": "请使用天翼云盘 App 扫描二维码",
                    "qrcode_image": qr_image,
                    "qrcode_url": qr_image,
                    "_session_meta": {
                        "session": helper._session,
                        "login_params": login_params,
                        "uuid": qr_uuid,
                        "encryuuid": encry_uuid,
                        "encodeuuid": encode_uuid,
                    },
                },
            }
        except Exception as exc:
            logger.error("[cloud189] 生成登录二维码失败: %s", exc)
            return {"success": False, "message": f"生成天翼云盘二维码失败: {exc}"}

    @classmethod
    def poll_qrcode_auth(cls, session_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """轮询天翼云盘扫码状态，确认后换取 SSON 与 cookiejar。"""
        meta = dict(session_meta or {})
        sess = meta.get("session")
        login_params = dict(meta.get("login_params") or {})
        qr_uuid = str(meta.get("uuid") or "")
        encry_uuid = str(meta.get("encryuuid") or "")
        if sess is None or not encry_uuid:
            return {"success": False, "message": "天翼扫码会话已失效，请重新获取二维码"}

        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        app_id = str(login_params.get("appKey") or login_params.get("appId") or "cloud")
        headers = {
            "lt": lt,
            "reqId": req_id,
            "reqid": req_id,
            "Origin": "https://open.e.189.cn",
            "Referer": "https://open.e.189.cn/",
        }
        post_data = {
            "appId": app_id,
            "encryuuid": encry_uuid,
            "date": datetime.now().strftime("%Y-%m-%d%H:%M:%S") + "9",
            "uuid": qr_uuid,
            "returnUrl": str(login_params.get("returnUrl") or cls.PC_RETURN_URL),
            "clientType": "1",
            "timeStamp": str(int(time.time() * 1000)),
            "cb_SaveName": str(login_params.get("cb_SaveName") or "3"),
            "isOauth2": "false",
            "state": str(login_params.get("state") or ""),
            "paramId": str(login_params.get("paramId") or ""),
        }
        try:
            resp = sess.post(f"{cls.AUTH_URL}qrcodeLoginState.do", data=post_data, headers=headers, timeout=15)
            payload = resp.json()
        except Exception as exc:
            logger.warning("[cloud189] 查询扫码状态失败: %s", exc)
            return {"success": False, "message": f"查询天翼扫码状态失败: {exc}"}

        if not isinstance(payload, dict):
            return {"success": False, "message": "天翼扫码状态响应异常"}

        raw_status = payload.get("status")
        if raw_status == -106:
            return {"success": True, "data": {"status": "NEW", "message": "等待扫码"}}
        if raw_status == -11002:
            return {"success": True, "data": {"status": "SCANED", "message": "已扫码，请在天翼云盘 App 确认登录"}}
        if raw_status in (-11001, -105):
            return {"success": True, "data": {"status": "EXPIRED", "message": "二维码已过期，请重新获取"}}
        if raw_status == -11003:
            return {"success": True, "data": {"status": "CANCELED", "message": "已取消登录"}}

        if raw_status == 0:
            redirect_url = str(payload.get("redirectUrl") or "").strip()
            if redirect_url:
                try:
                    sess.get(redirect_url, timeout=15, allow_redirects=True)
                except Exception as exc:
                    logger.warning("[cloud189] 扫码跳转落地页失败: %s", exc)
            try:
                sess.get(f"{cls.HOST_URL}/v2/getLoginedInfos.action", timeout=15)
            except Exception as exc:
                logger.debug("[cloud189] 扫码后探测 getLoginedInfos 失败: %s", exc)

            cookie_dict: Dict[str, str] = {}
            for c in sess.cookies:
                if c.name and c.value:
                    cookie_dict[str(c.name)] = str(c.value)
            sson = cookie_dict.get("SSON") or cookie_dict.get("ssoncookie") or ""
            if not sson and not cookie_dict:
                return {"success": False, "message": "天翼扫码已确认但未获取到有效 Cookie"}

            cookiejar_b64 = base64.urlsafe_b64encode(
                json.dumps(cookie_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).decode("utf-8")
            patch: Dict[str, Any] = {"cookiejar": cookiejar_b64}
            if sson:
                patch["ssoncookie"] = sson
                patch["SSON"] = sson
            for k in ("OPENINFO", "DEVICEID", "GUID", "LT", "JSESSIONID", "COOKIE_LOGIN_USER"):
                if cookie_dict.get(k):
                    patch[k] = cookie_dict[k]
            return {
                "success": True,
                "data": {
                    "status": "CONFIRMED",
                    "message": "扫码成功，已获取天翼云盘登录态",
                    "ssoncookie": sson,
                    "config_patch": patch,
                },
            }

        return {
            "success": True,
            "data": {
                "status": "NEW",
                "message": str(payload.get("msg") or f"等待扫码({raw_status})"),
            },
        }

    def _parse_cookie_kv(self, cookie: str) -> Dict[str, str]:
        result: Dict[str, str] = {}
        if not cookie:
            return result
        for kv in cookie.split(";"):
            kv = kv.strip()
            if not kv or "=" not in kv:
                continue
            k, v = kv.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                result[k] = v
        return result

    def _cookie_kv_to_str(self, kv: Dict[str, str]) -> str:
        preferred = ["name", "username", "password", "ssoncookie", "cookiejar", "debug", "protocol"]
        used = set()
        parts: List[str] = []
        for k in preferred:
            if k in kv and kv[k] != "":
                parts.append(f"{k}={kv[k]}")
                used.add(k)
        for k, v in kv.items():
            if k in used:
                continue
            if v == "":
                continue
            parts.append(f"{k}={v}")
        return ";".join(parts)

    def _export_cookiejar_b64(self) -> str:
        try:
            d = self._session.cookies.get_dict()
            raw = json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).decode("utf-8")
        except Exception as exc:
            logger.debug("[cloud189] export cookiejar b64 failed: %s", exc)
            return ""

    def _import_cookiejar_b64(self, b64: str):
        if not b64:
            return
        try:
            raw = base64.urlsafe_b64decode(b64.encode("utf-8"))
            items = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            logger.debug("[cloud189] decode cookiejar b64 failed: %s", exc)
            return
        if not isinstance(items, dict):
            return
        try:
            self._session.cookies.update({str(k): str(v) for k, v in items.items() if k and v})
        except Exception as exc:
            logger.debug("[cloud189] update session cookies failed: %s", exc)

    def _persist_cookie(self):
        if callable(_global_config_saver):
            try:
                # 优先用工厂注入的 DB 账号名，kv 里的 name 可能与 drive_accounts.name 不一致
                _global_config_saver(self.cookie, getattr(self, "account_name", "") or self._account_name)
            except Exception as e:
                logger.warning(f"[cloud189] persist cookie failed: {e}")

    _CN_TZ = timezone(timedelta(hours=8))

    @staticmethod
    def _normalize_cloud189_name(raw: Any) -> str:
        text = str(raw or "")
        if not text:
            return ""
        if "&" in text:
            text = html.unescape(text)
        if "\\'" in text:
            text = text.replace("\\'", "'")
        return text

    @staticmethod
    def _extract_batch_failures(j: Any) -> Tuple[int, List[str]]:
        if not isinstance(j, dict):
            return 0, []
        failed_count = 0
        for key in ("failedCount", "failCount", "failed_count", "fail_count"):
            raw = j.get(key)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                val = int(raw)
                if val > failed_count:
                    failed_count = val
            except (TypeError, ValueError) as exc:
                logger.debug("[cloud189] parse batch %s failed val=%r err=%s", key, raw, exc)
                continue
        failed_ids: List[str] = []
        for key in ("failedFileIdList", "failedList", "failFileIdList", "failed_file_id_list"):
            raw_list = j.get(key)
            if isinstance(raw_list, list):
                for item in raw_list:
                    if isinstance(item, dict):
                        fid = str(item.get("fileId") or item.get("id") or item.get("fid") or "").strip()
                    else:
                        fid = str(item or "").strip()
                    if fid and fid not in failed_ids:
                        failed_ids.append(fid)
        if failed_ids and failed_count < len(failed_ids):
            failed_count = len(failed_ids)
        return failed_count, failed_ids

    @classmethod
    def _raise_if_batch_failed(cls, j: Any, action_label: str) -> None:
        failed_count, failed_ids = cls._extract_batch_failures(j)
        if failed_count > 0 or failed_ids:
            err_msg = ""
            if isinstance(j, dict):
                err_msg = str(
                    j.get("taskErrorMsg")
                    or j.get("errorMsg")
                    or j.get("res_message")
                    or j.get("msg")
                    or ""
                ).strip()
            detail_parts = [f"failedCount={failed_count}"]
            if failed_ids:
                detail_parts.append(f"failedFileIdList={failed_ids[:10]}")
            if err_msg:
                detail_parts.append(f"detail={err_msg}")
            raise RuntimeError(f"天翼批量{action_label}存在失败项（{'，'.join(detail_parts)}）")

    def _parse_time_to_ts(self, v: Any) -> int:
        return self.parse_remote_timestamp_ms(v, naive_tz=self._CN_TZ) // 1000

    def _rsa_encrypt(self, text: str) -> str:
        try:
            import rsa
        except Exception as e:
            raise RuntimeError("缺少依赖 rsa，请先安装 requirements.txt") from e
        pub = rsa.PublicKey.load_pkcs1_openssl_pem(self.RSA_KEY.encode("utf-8"))
        enc = rsa.encrypt(text.encode("utf-8"), pub)
        b64 = base64.b64encode(enc).decode("utf-8")
        return self._b64tohex(b64)

    def _rsa_encode_dynamic(self, j_rsakey: str, text: str) -> str:
        try:
            import rsa
        except Exception as e:
            raise RuntimeError("缺少依赖 rsa，请先安装 requirements.txt") from e
        rsa_key = f"-----BEGIN PUBLIC KEY-----\n{j_rsakey}\n-----END PUBLIC KEY-----"
        pub = rsa.PublicKey.load_pkcs1_openssl_pem(rsa_key.encode("utf-8"))
        enc = rsa.encrypt(text.encode("utf-8"), pub)
        b64 = base64.b64encode(enc).decode("utf-8")
        return self._b64tohex(b64)

    def _encrypt_for_login(self, login_params: Dict[str, Any], text: str) -> str:
        key = str(login_params.get("pubKey") or login_params.get("j_rsakey") or login_params.get("j_rsaKey") or "")
        pre = str(login_params.get("pre") or "")
        if key:
            enc = self._rsa_encode_dynamic(key, text)
        else:
            enc = self._rsa_encrypt(text)
        if pre:
            return pre + enc
        return "{RSA}" + enc

    def _int2char(self, a: int) -> str:
        return self._BI_RM[a]

    def _b64tohex(self, a: str) -> str:
        d = ""
        e = 0
        for i in range(len(a)):
            if list(a)[i] != "=":
                v = self._B64MAP.index(list(a)[i])
                if 0 == e:
                    e = 1
                    d += self._int2char(v >> 2)
                    c = 3 & v
                elif 1 == e:
                    e = 2
                    d += self._int2char(c << 2 | v >> 4)
                    c = 15 & v
                elif 2 == e:
                    e = 3
                    d += self._int2char(c)
                    d += self._int2char(v >> 2)
                    c = 3 & v
                else:
                    e = 0
                    d += self._int2char(c << 2 | v >> 4)
                    d += self._int2char(15 & v)
        if e == 1:
            d += self._int2char(c << 2)
        return d

    def _get_login_url_params(self) -> Dict[str, Any]:
        url = f"{self.HOST_URL}/api/portal/loginUrl.action"
        params = {"pageId": 1, "redirectURL": f"{self.HOST_URL}/main.action"}
        resp = self._request("GET", url, params=params, timeout=15, allow_redirects=True)

        parsed = urlparse(resp.url)
        qs = parse_qs(parsed.query or "")
        lt = (qs.get("lt") or [""])[0] or ""
        req_id = (qs.get("reqId") or [""])[0] or ""
        app_id = (qs.get("appId") or [""])[0] or ""
        if resp.url.rstrip("/") in (f"{self.HOST_URL}/web/main", f"{self.HOST_URL}/web/main/"):
            raise RuntimeError("当前会话疑似已登录但状态异常，请清空 Cookie 后重试登录")
        if not lt or not req_id or not app_id:
            raise RuntimeError("页面已过期，刷新页面后重试")

        headers = {
            "lt": lt,
            "reqId": req_id,
            "reqid": req_id,
            "origin": "https://open.e.189.cn",
            "referer": resp.url,
        }

        conf_url = f"{self.HOST_URL.replace('cloud.189.cn', 'open.e.189.cn')}/api/logbox/oauth2/appConf.do"
        conf = self._request_json(
            "POST",
            conf_url,
            headers=headers,
            data={"version": "2.0", "appKey": app_id},
            timeout=15,
        )
        if not isinstance(conf, dict) or str(conf.get("result")) != "0":
            raise RuntimeError(conf.get("msg") or "页面已过期，刷新页面后重试")
        data = conf.get("data") or {}
        if not isinstance(data, dict) or not data:
            raise RuntimeError("页面已过期，刷新页面后重试")

        encrypt_url = f"{self.HOST_URL.replace('cloud.189.cn', 'open.e.189.cn')}/api/logbox/config/encryptConf.do"
        enc = self._request_json("POST", encrypt_url, headers=headers, data={"appId": app_id}, timeout=15)
        if not isinstance(enc, dict) or int(enc.get("result", 1)) != 0:
            raise RuntimeError("页面已过期，刷新页面后重试")
        enc_data = enc.get("data") or {}
        if not isinstance(enc_data, dict) or not enc_data:
            raise RuntimeError("页面已过期，刷新页面后重试")

        out: Dict[str, Any] = dict(data)
        out.update(
            {
                "lt": lt,
                "reqId": req_id,
                "appKey": app_id,
                "pre": str(enc_data.get("pre") or ""),
                "pubKey": str(enc_data.get("pubKey") or ""),
                "dynamicCheck": "FALSE",
                "cb_SaveName": str(data.get("cb_SaveName") or "3"),
                "state": str(data.get("state") or ""),
            }
        )
        return out

    def _need_captcha(self, login_params: Dict[str, Any], username: str) -> bool:
        url = f"{self.AUTH_URL}needcaptcha.do"
        enc_user = self._encrypt_for_login(login_params, username)
        post_data = {
            "accountType": str(login_params.get("accountType") or "01"),
            "userName": enc_user,
            "appKey": str(login_params.get("appKey") or "cloud"),
        }
        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        resp = self._session.post(
            url,
            data=post_data,
            headers={"lt": lt, "REQID": req_id, "reqId": req_id},
            timeout=15,
        )
        resp.raise_for_status()
        try:
            v = resp.json()
        except Exception:
            v = (resp.text or "").strip()
        try:
            return int(v) == 1
        except Exception:
            return str(v).strip() == "1"

    def _get_captcha_image(self, login_params: Dict[str, Any]) -> Tuple[str, str, bytes]:
        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        captcha_token = str(login_params.get("captchaToken") or "")
        if captcha_token:
            img_url = f"{self.AUTH_URL}picCaptcha.do"
            img = self._request("GET", img_url, params={"token": captcha_token}, timeout=30)
            return captcha_token, "", img.content or b""

        app_id = str(login_params.get("appKey") or login_params.get("appId") or "cloud")
        uuid_url = f"{self.AUTH_URL}getUUID.do"
        j = self._request_json(
            "POST",
            uuid_url,
            data={"appId": app_id},
            headers={"lt": lt, "reqId": req_id},
            timeout=30,
        )
        if not isinstance(j, dict) or int(j.get("result", 1)) != 0:
            raise RuntimeError("获取验证码失败，请刷新重试")
        token = str(j.get("encryuuid") or "")
        encode_uuid = str(j.get("encodeuuid") or "")
        if not token or not encode_uuid:
            raise RuntimeError("获取验证码失败，请刷新重试")

        img_url = f"{self.AUTH_URL}image.do"
        img = self._request(
            "GET",
            img_url,
            params={"uuid": encode_uuid, "REQID": req_id},
            headers={"lt": lt, "reqId": req_id},
            timeout=30,
        )
        return token, encode_uuid, img.content or b""

    def _login_submit(
        self,
        username: str,
        password: str,
        captcha_code: str,
        login_params: Dict[str, Any],
    ) -> Dict[str, Any]:
        url = f"{self.AUTH_URL}loginSubmit.do"
        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        if lt:
            self._session.headers.update({"lt": lt, "reqId": req_id})

        return_url = str(login_params.get("returnUrl") or "")
        param_id = str(login_params.get("paramId") or "")
        if not return_url or not param_id:
            raise RuntimeError("页面已过期，刷新页面后重试")

        enc_user = self._encrypt_for_login(login_params, username)
        enc_pwd = self._encrypt_for_login(login_params, password)

        captcha_type = str(login_params.get("captchaType") or ("1" if captcha_code else "0"))
        data = {
            "version": "v2.0",
            "appKey": str(login_params.get("appKey") or "cloud"),
            "accountType": str(login_params.get("accountType") or "01"),
            "userName": enc_user,
            "epd": enc_pwd,
            "captchaType": captcha_type,
            "validateCode": captcha_code or str(login_params.get("validateCode") or ""),
            "smsValidateCode": captcha_code or str(login_params.get("smsValidateCode") or ""),
            "captchaToken": str(login_params.get("captchaToken") or ""),
            "returnUrl": return_url,
            "mailSuffix": str(login_params.get("mailSuffix") or "@189.cn"),
            "dynamicCheck": str(login_params.get("dynamicCheck") or "FALSE"),
            "clientType": str(login_params.get("clientType") or "1"),
            "cb_SaveName": str(login_params.get("cb_SaveName") or "3"),
            "isOauth2": str(login_params.get("isOauth2") or "true").lower(),
            "state": str(login_params.get("state") or ""),
            "paramId": param_id,
        }
        headers = {"lt": lt, "reqId": req_id, "REQID": req_id}
        if self._protocol != "web":
            headers.update(
                {
                    "Referer": "https://open.e.189.cn/api/logbox/oauth2/unifyAccountLogin.do",
                    "Cookie": f"LT={lt}",
                    "X-Requested-With": "XMLHttpRequest",
                }
            )
        return self._request_json("POST", url, data=data, headers=headers, timeout=15)

    def _login_by_username_password(self, username: str, password: str, captcha_code: str = "") -> bool:
        try:
            self._session.cookies.clear()
        except Exception as exc:
            logger.debug("[cloud189] clear session cookies skipped: %s", exc)
        try:
            self._session.headers.pop("Cookie", None)
        except Exception as exc:
            logger.debug("[cloud189] pop session Cookie header skipped: %s", exc)
        login_params = self._get_login_url_params()
        need = self._need_captcha(login_params, username)
        if need and not captcha_code:
            captcha_token, _, img = self._get_captcha_image(login_params)
            ctx = dict(login_params)
            ctx["captchaToken"] = captcha_token
            ctx["captchaType"] = "1"
            raise Cloud189CaptchaRequired(captcha_token, img, ctx)
        j = self._login_submit(username, password, captcha_code, login_params)
        if isinstance(j, dict) and int(j.get("result", 1)) == 0:
            to_url = j.get("toUrl") or ""
            if to_url:
                self._session.get(to_url, timeout=15)
                self._ensure_open_tokens_after_login("password")
            return True
        if isinstance(j, dict) and int(j.get("result", 1)) in (-133, -134):
            result = int(j.get("result", 1))
            msg = j.get("msg") or "需要二次设备校验"
            ctx = dict(login_params)
            ctx["second_mode"] = "sms" if result == -133 else "psw"
            for k in ("mobile", "showName", "apToken", "isSystem", "romaSecondAuth"):
                if k in j:
                    ctx[k] = j.get(k)
            raise Cloud189SecondValidRequired(msg, ctx)
        err_code = str((j or {}).get("errorCode") or (j or {}).get("result") or "").strip() if isinstance(j, dict) else ""
        msg = str((j or {}).get("msg") or (j or {}).get("errorMsg") or "").strip() if isinstance(j, dict) else ""
        if err_code and err_code not in msg:
            msg = f"{msg} (errorCode={err_code})" if msg else f"登录失败 (errorCode={err_code})"
        raise RuntimeError(msg or "登录失败")

    def _second_valid_submit_password(self, login_params: Dict[str, Any], ap_token: str, username: str, password: str) -> Dict[str, Any]:
        url = f"{self.AUTH_URL}loginSubmit.do"
        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        key = str(login_params.get("pubKey") or login_params.get("j_rsakey") or login_params.get("j_rsaKey") or "")
        if not (lt and req_id and key and ap_token):
            raise RuntimeError("二次校验会话已失效，请重新获取")

        enc_user = self._encrypt_for_login(login_params, username)
        enc_pwd = self._encrypt_for_login(login_params, password)

        return_url = str(login_params.get("returnUrl") or "")
        param_id = str(login_params.get("paramId") or "")
        if not return_url or not param_id:
            raise RuntimeError("二次校验会话已失效，请重新获取")

        data = {
            "version": "v2.0",
            "apToken": ap_token,
            "appKey": str(login_params.get("appKey") or "cloud"),
            "pageKey": str(login_params.get("pageKey") or "normal"),
            "accountType": str(login_params.get("accountType") or "01"),
            "userName": enc_user,
            "epd": enc_pwd,
            "captchaType": "0",
            "validateCode": "",
            "smsValidateCode": "",
            "captchaToken": "",
            "returnUrl": return_url,
            "mailSuffix": str(login_params.get("mailSuffix") or "@189.cn"),
            "dynamicCheck": str(login_params.get("dynamicCheck") or "FALSE"),
            "clientType": str(login_params.get("clientType") or self.PC_CLIENT_TYPE),
            "cb_SaveName": str(login_params.get("cb_SaveName") or "3"),
            "isOauth2": str(login_params.get("isOauth2") or "false").lower(),
            "state": str(login_params.get("state") or ""),
            "paramId": param_id,
        }
        resp = self._session.post(
            url,
            data=data,
            headers={
                "lt": lt,
                "reqId": req_id,
                "REQID": req_id,
                "Referer": "https://open.e.189.cn/api/logbox/oauth2/unifyAccountLogin.do",
                "Cookie": f"LT={lt}",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def _second_valid_send_sms(
        self,
        login_params: Dict[str, Any],
        mobile: str,
        *,
        session: Optional[requests.Session] = None,
    ) -> Dict[str, Any]:
        url = f"{self.AUTH_URL}sendSmsCodeForSecondAuth.do"
        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        app_key = str(login_params.get("appKey") or self.PC_APP_ID)
        if not (lt and req_id and mobile):
            raise RuntimeError("二次校验会话已失效，请重新登录")
        sess = session or self._session
        try:
            resp = sess.post(
                url,
                data={"mobile": mobile, "appKey": app_key},
                headers={"lt": lt, "reqId": req_id},
                timeout=20,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            from app.core.net_safety import humanize_adapter_error

            raise RuntimeError(f"天翼二次短信发送失败：{humanize_adapter_error(exc)}") from exc

    def _second_valid_submit_sms(
        self,
        login_params: Dict[str, Any],
        mobile: str,
        username: str,
        sms_code: str,
        *,
        session: Optional[requests.Session] = None,
    ) -> Dict[str, Any]:
        url = f"{self.AUTH_URL}submitForSecondAuth.do"
        lt = str(login_params.get("lt") or "")
        req_id = str(login_params.get("reqId") or "")
        key = str(login_params.get("pubKey") or login_params.get("j_rsakey") or login_params.get("j_rsaKey") or "")
        if not (lt and req_id and key and mobile and sms_code):
            raise RuntimeError("二次校验会话已失效，请重新登录")

        enc_user = self._encrypt_for_login(login_params, username)
        enc_code = self._encrypt_for_login(login_params, sms_code)

        return_url = str(login_params.get("returnUrl") or "")
        param_id = str(login_params.get("paramId") or "")
        if not return_url or not param_id:
            raise RuntimeError("二次校验会话已失效，请重新登录")

        data = {
            "mobile": mobile,
            "appKey": str(login_params.get("appKey") or self.PC_APP_ID),
            "userName": enc_user,
            "epd": enc_code,
            "accountType": str(login_params.get("accountType") or "02"),
            "returnUrl": return_url,
            "isOauth2": str(login_params.get("isOauth2") or "false").lower(),
            "cb_SaveName": str(login_params.get("cb_SaveName") or "3"),
            "state": str(login_params.get("state") or ""),
            "paramId": param_id,
        }
        sess = session or self._session
        try:
            resp = sess.post(
                url,
                data=data,
                headers={
                    "lt": lt,
                    "reqId": req_id,
                    "Referer": "https://open.e.189.cn/api/logbox/oauth2/unifyAccountLogin.do",
                    "Cookie": f"LT={lt}",
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=20,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            from app.core.net_safety import humanize_adapter_error

            raise RuntimeError(f"天翼二次短信校验失败：{humanize_adapter_error(exc)}") from exc

    def _apply_saved_cookies(self):
        # R2-34 + R2-30: 补齐 static_lsdir_cache_path 等路径配置键，并统一做 latin-1 安全编码防中文路径导致崩溃
        reserved = {
            "name",
            "username",
            "userName",
            "password",
            "passWord",
            "ssoncookie",
            "cookiejar",
            "debug",
            "protocol",
            "family_id",
            "familyId",
            "lsdir_cache_path",
            "static_lsdir_cache_path",
            "strm_scan_path",
            "strm_output_subdir",
            "302_path",
            "302Path",
            "cas_root_dir",
            "access_token",
            "accessToken",
            "refresh_token",
            "refreshToken",
        }
        cookiejar = (self._cookie_kv.get("cookiejar") or "").strip()
        if cookiejar:
            self._import_cookiejar_b64(cookiejar)

        safe_kv, _ = self.sanitize_cookie_header_pairs(self._cookie_kv, reserved_keys=reserved)
        for k, v in safe_kv.items():
            try:
                self._session.cookies.set(k, v)
            except Exception as exc:
                logger.debug("[cloud189] set saved cookie key=%s skipped: %s", k, exc)

        if self._ssoncookie:
            safe_sson, _ = self.sanitize_cookie_header_pairs({"SSON": self._ssoncookie})
            if safe_sson.get("SSON"):
                try:
                    self._session.cookies.set("SSON", safe_sson["SSON"])
                except Exception as exc:
                    logger.debug("[cloud189] set SSON cookie skipped: %s", exc)
        # P1-4 (M-27): 仅通过 session.cookies.set 装载 CookieJar，严禁硬写 headers["Cookie"] 屏蔽服务端 Set-Cookie 续期
        self._session.headers.pop("Cookie", None)

    def _has_valid_unmasked_cookie_creds(self) -> bool:
        """R2-44: 过滤掩码占位符（如 e3ad****282f），防止假 Cookie 阻塞账号密码登录分支。"""
        from app.core.net_safety import is_masked_secret_placeholder

        candidates = (
            self._cookie_kv.get("cookiejar"),
            self._ssoncookie,
            self._cookie_kv.get("SSON"),
            self._cookie_kv.get("DEVICEID"),
            self._cookie_kv.get("OPENINFO"),
        )
        for val in candidates:
            s = str(val or "").strip()
            if s and not is_masked_secret_placeholder(s):
                return True
        return False

    def _check_cookie_login_ok(self) -> bool:
        if not self._has_valid_unmasked_cookie_creds():
            return False
        url = f"{self.HOST_URL}/v2/getUserLevelInfo.action"
        resp = self._session.get(url, timeout=15)
        if resp.status_code != 200:
            return False
        text = resp.text or ""
        if "InvalidSessionKey" in text:
            return False
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            res_code = payload.get("res_code")
            if res_code not in (None, 0, "0"):
                return False
            if payload.get("userId"):
                return True
        # R2-44: 二次校验 getLoginedInfos 确认响应包含有效 userId
        info = self._get_logined_infos()
        return bool(isinstance(info, dict) and info.get("userId"))

    def _login_by_cookie(self) -> bool:
        self._apply_saved_cookies()
        return self._check_cookie_login_ok()

    def _get_logined_infos(self) -> Optional[Dict[str, Any]]:
        url = f"{self.HOST_URL}/v2/getLoginedInfos.action"
        resp = self._session.get(url, timeout=15)
        if resp.status_code != 200:
            return None
        try:
            j = resp.json()
        except ValueError as exc:
            logger.debug("[cloud189] parse getLoginedInfos json skipped: %s", exc)
            return None
        if not isinstance(j, dict) or "userId" not in j:
            return None
        return j

    def _get_user_size_info(self) -> Dict[str, Any]:
        url = f"{self.HOST_URL}/api/portal/getUserSizeInfo.action"
        params = {
            "noCache": str(time.time()),
            "needClassification": "true",
        }
        j = self._request_json("GET", url, params=params, timeout=15)
        if not isinstance(j, dict):
            return {}
        if j.get("res_code", 1) != 0:
            return {}
        return j
        
    def get_account_config(self) -> Dict[str, Any]:
        """获取天翼云盘账户配置/容量信息"""
        size_info: Dict[str, Any] = {}
        account_info: Dict[str, Any] = {}
        
        try:
            self._ensure_login()
            account_info = self._get_logined_infos() or {}
            size_info = self._get_user_size_info() or {}
        except Exception as e:
            account_info = {}
            size_info = {}
        
        nickname = (
            account_info.get("nickname")
            or self._account_name
            or self.nickname
            or self._user_name
            or f"cloud189用户{self.index}"
        )
        if nickname:
            self.nickname = nickname

        username = size_info.get("account") or self._user_name or nickname

        cloud_capacity = size_info.get("cloudCapacityInfo") if isinstance(size_info, dict) else None

        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": nickname,
            "username": username,
            "used_space": int(cloud_capacity.get("usedSize", 0)) if isinstance(cloud_capacity, dict) else None,
            "total_space": int(cloud_capacity.get("totalSize", 0)) if isinstance(cloud_capacity, dict) else None,
            "member_type": "",
            "member_status": {},
            "raw": {
                "account_info": account_info or None,
                "member_info": size_info or None,
            },
        }

    def sign_in(self) -> Dict[str, Any]:
        self._ensure_login()
        url = "https://m.cloud.189.cn/mkt/userSign.action"
        headers = {
            "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Mobile Safari/537.36",
            "Referer": "https://m.cloud.189.cn/",
            "Accept": "application/json, text/plain, */*",
        }
        resp = self._request("GET", url, params={"noCache": str(time.time())}, headers=headers, timeout=20)
        try:
            data = resp.json()
        except Exception:
            raise RuntimeError((resp.text or "").strip()[:200] or "签到失败")
        if not isinstance(data, dict):
            raise RuntimeError("签到失败")
        is_sign = bool(data.get("isSign"))
        bonus = data.get("netdiskBonus")
        bonus_value = 0
        try:
            bonus_value = int(bonus) if bonus is not None else 0
        except Exception:
            bonus_value = 0
        message = "今日已签到" if is_sign else f"签到成功，获得 {bonus_value}M 空间"
        return {"supported": True, "ok": True, "message": message, "reward": bonus_value, "data": data}

    def init(self) -> bool:
        from app.core.net_safety import humanize_adapter_error

        self.last_init_error = None
        logger.info(f"[cloud189] adapter init: account={self._account_name}")
        has_cookie_cred = self._has_valid_unmasked_cookie_creds()
        if has_cookie_cred:
            try:
                if self._login_by_cookie():
                    # R2-48: 先读取已登录用户信息确认会话有效，再使用独立 Session 补 open token，
                    # 绝不在 self._session 上发起密码登录，避免二次校验失败打掉刚扫码的 SSON！
                    info = self._get_logined_infos() or {}
                    if not info.get("userId"):
                        self.last_init_error = "天翼云盘 Cookie 会话未返回有效 userId（SSON 可能已失效）"
                    else:
                        if not str(self._cookie_kv.get("refresh_token") or self._cookie_kv.get("refreshToken") or "").strip():
                            logger.info("[cloud189] cookie login ok but refresh_token missing, try isolated open-token supplement")
                            if self._user_name and self._password:
                                from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

                                acc_name = str(getattr(self, "account_name", "") or self._account_name or "").strip() or None
                                with token_refresh_lock_context("cloud189", acc_name) as sup_cfg:
                                    db_rt = str((sup_cfg or {}).get("refresh_token") or (sup_cfg or {}).get("refreshToken") or "").strip() if isinstance(sup_cfg, dict) else ""
                                    if db_rt:
                                        self._cookie_kv["refresh_token"] = db_rt
                                        self._cookie_kv["refreshToken"] = db_rt
                                    elif not (isinstance(sup_cfg, dict) and sup_cfg.get("__lock_timeout__")):
                                        self._ensure_open_tokens_after_login("cookie_supplement")
                            else:
                                logger.debug("[cloud189] supplement token skipped: username/password missing")
                        self.is_active = True
                        self.nickname = info.get("nickname") or self._account_name
                        return True
                else:
                    # R2-31/R2-44: 明确记录 cookie 登录校验未通过原因
                    self.last_init_error = "天翼云盘 Cookie 登录校验未通过（SSON 可能已失效，请重新扫码登录）"
            except Exception as e:
                logger.warning(f"[cloud189] cookie login failed: {e}")
                self.last_init_error = f"天翼云盘 Cookie 登录异常：{humanize_adapter_error(e)}"
        elif any(
            str(v or "").strip()
            for v in (self._cookie_kv.get("cookiejar"), self._ssoncookie, self._cookie_kv.get("SSON"))
        ):
            logger.warning("[cloud189] 检测到掩码占位 Cookie，已跳过 Cookie 登录并回落密码登录分支")
            self.last_init_error = "检测到已脱敏掩码 Cookie，已跳过无效 Cookie 并尝试账号密码登录"

        if not self._user_name or not self._password:
            if not self.last_init_error:
                self.last_init_error = "缺少天翼云盘有效 Cookie 或账号密码，请扫码登录或填写账号密码"
            return False

        from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

        acc_name = str(getattr(self, "account_name", "") or self._account_name or "").strip() or None
        with token_refresh_lock_context("cloud189", acc_name) as latest_cfg:
            if isinstance(latest_cfg, dict):
                db_sson = str(latest_cfg.get("ssoncookie") or latest_cfg.get("SSON") or "").strip()
                db_cjar = str(latest_cfg.get("cookiejar") or "").strip()
                cur_sson = str(self._ssoncookie or self._cookie_kv.get("SSON") or "").strip()
                if (db_sson and db_sson != cur_sson) or (db_cjar and db_cjar != str(self._cookie_kv.get("cookiejar") or "").strip()):
                    if db_sson:
                        self._ssoncookie = db_sson
                        self._cookie_kv["SSON"] = db_sson
                        self._cookie_kv["ssoncookie"] = db_sson
                    if db_cjar:
                        self._cookie_kv["cookiejar"] = db_cjar
                    try:
                        if self._login_by_cookie():
                            info = self._get_logined_infos() or {}
                            if info.get("userId"):
                                self.is_active = True
                                self.nickname = info.get("nickname") or self._account_name
                                logger.info("[cloud189] 跨进程锁内回读到其他进程刷新后的最新 SSON，跳过重复密码登录")
                                return True
                    except Exception as dbl_exc:
                        logger.debug("[cloud189] 锁内双检 SSON 验证失败，继续密码重登: %s", dbl_exc)
                if latest_cfg.get("__lock_timeout__"):
                    self.last_init_error = "获取天翼云盘跨进程重登锁超时，放弃并发重复登录"
                    logger.warning("[cloud189] %s", self.last_init_error)
                    return False

            try:
                self._login_by_username_password(self._user_name, self._password, "")
            except Cloud189CaptchaRequired as e:
                self._auth_state = {"method": "captcha", "context": dict(e.context or {})}
                raise DriveAuthRequired(
                    method="captcha",
                    message="cloud189 登录需要验证码",
                    payload={"image_base64": base64.b64encode(e.image_bytes or b"").decode("utf-8")},
                    adapter=self,
                )
            except Cloud189SecondValidRequired as e:
                ctx = dict(e.context or {})
                self._auth_state = {"method": "sms", "context": ctx}
                raise DriveAuthRequired(
                    method="sms",
                    message=str(e) or "需要二次设备校验",
                    payload={
                        "mobile": self._mask_mobile(str(ctx.get("mobile") or "")),
                        "show_name": str(ctx.get("showName") or ""),
                        "second_mode": str(ctx.get("second_mode") or ""),
                    },
                    adapter=self,
                )

            self._finalize_login()
            return True

    def _ensure_login(self):
        if getattr(self, "is_active", False):
            return
        self.init()
        if not getattr(self, "is_active", False):
            raise RuntimeError("未登录或 Cookie 无效")

    def _get_cookie_value(self, name: str, domain_hint: str = "") -> str:
        try:
            for c in self._session.cookies:
                if c.name != name:
                    continue
                if domain_hint and domain_hint not in (c.domain or ""):
                    continue
                if c.value:
                    return c.value
        except Exception as exc:
            logger.debug("[cloud189] iterate cookies for %s skipped: %s", name, exc)
        try:
            return self._session.cookies.get(name) or ""
        except Exception as exc:
            logger.debug("[cloud189] cookies.get(%s) skipped: %s", name, exc)
            return ""

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """解析天翼云盘分享链接（委托单一真相源 extract_share_url_for_adapter）。"""
        if not url:
            return None, "", 0, []
        from app.services.resource_share_identity import extract_share_url_for_adapter

        code, passcode, pdir_fid, paths = extract_share_url_for_adapter(
            url, drive_type="cloud189", default_pdir_fid="0"
        )
        self._last_share_code = code or ""
        return code, passcode, pdir_fid, paths

    def _fetch_share_page(self, code: str) -> str:
        url = f"{self.HOST_URL}/web/share"
        return self._request_text("GET", url, params={"code": code}, timeout=15, allow_redirects=True)

    def _parse_share_page(self, html: str) -> Dict[str, str]:
        if "您访问的页面地址有误" in html:
            return {"invalid": "1"}
        if "window.fileName" in html:
            m = re.search(r'class="shareId" value="(\w+?)"', html)
            share_id = m.group(1) if m else ""
            return {"is_file": "1", "shareId": share_id}
        m = re.search(r"_shareId = '(\w+?)';", html)
        share_id = m.group(1) if m else ""
        m = re.search(r"_verifyCode = '(\w+?)';", html)
        verify_code = m.group(1) if m else ""
        return {"is_file": "0", "shareId": share_id, "verifyCode": verify_code}

    def _xml_text(self, node: Optional[ET.Element], path: str) -> str:
        if node is None:
            return ""
        found = node.find(path)
        if found is None or found.text is None:
            return ""
        return found.text.strip()

    def _get_share_info_by_code_v2(self, share_code: str) -> Optional[Dict[str, Any]]:
        url = f"{self.HOST_URL}/api/open/share/getShareInfoByCodeV2.action"
        count_detail_request(self.DRIVE_TYPE, url)
        resp = self._session.get(url, params={"noCache": str(time.time()), "shareCode": share_code}, timeout=15)
        if resp.status_code != 200:
            logger.warning(
                "[cloud189] getShareInfoByCodeV2 http_status=%s share=%s",
                int(resp.status_code),
                self._tail(share_code),
            )
            return None
        try:
            j = resp.json()
            if isinstance(j, dict):
                res_code = str(j.get("res_code") or j.get("resCode") or "").strip()
                res_msg = str(j.get("res_message") or j.get("resMessage") or "").strip()
                res_code = str(j.get("res_code") or j.get("resCode") or "").strip()
                ok = res_code in ("0", "") or j.get("res_code") == 0
                file_id = _entry_id(j, "fileId")
                share_mode = str(j.get("shareMode") or "3")
                if ok:
                    share_id = str(j.get("shareId") or "")
                    if not file_id:
                        logger.warning(
                            "[cloud189] getShareInfoByCodeV2 missing fields ok=%s share=%s res_code=%s res_msg=%s share_id=%s file_id=%s",
                            ok,
                            self._tail(share_code),
                            res_code,
                            res_msg,
                            self._tail(share_id),
                            self._tail(file_id),
                        )
                        return None
                    if not share_id:
                        logger.warning(
                            "[cloud189] getShareInfoByCodeV2 share_id_empty ok=%s share=%s res_code=%s res_msg=%s share_mode=%s file_id=%s",
                            ok,
                            self._tail(share_code),
                            res_code,
                            res_msg,
                            share_mode,
                            self._tail(file_id),
                        )
                    return {
                        "shareId": share_id,
                        "fileId": file_id,
                        "shareMode": share_mode,
                        "isFolder": bool(j.get("isFolder")),
                        "fileName": self._normalize_cloud189_name(j.get("fileName")),
                        "shareDate": j.get("shareDate"),
                        "expireTime": j.get("expireTime"),
                        "expireType": j.get("expireType"),
                        "creator": j.get("creator"),
                    }
                if file_id:
                    logger.info(
                        "[cloud189] getShareInfoByCodeV2 non_ok share=%s res_code=%s res_msg=%s share_mode=%s file_id=%s share_id=%s",
                        self._tail(share_code),
                        res_code,
                        res_msg,
                        share_mode,
                        self._tail(file_id),
                        self._tail(str(j.get("shareId") or "")),
                    )
                    return {
                        "shareId": str(j.get("shareId") or ""),
                        "fileId": file_id,
                        "shareMode": share_mode,
                        "isFolder": bool(j.get("isFolder")),
                        "fileName": self._normalize_cloud189_name(j.get("fileName")),
                        "shareDate": j.get("shareDate"),
                        "expireTime": j.get("expireTime"),
                        "expireType": j.get("expireType"),
                        "creator": j.get("creator"),
                    }
                if res_code or res_msg:
                    logger.warning(
                        "[cloud189] getShareInfoByCodeV2 failed share=%s res_code=%s res_msg=%s body=%s",
                        self._tail(share_code),
                        res_code,
                        res_msg,
                        self._snippet(resp.text),
                    )
        except Exception as exc:
            logger.debug("[cloud189] parse getShareInfoByCodeV2 json fallback to xml: %s", exc)

        text = (resp.text or "").strip()
        if not text.startswith("<?xml"):
            logger.warning(
                "[cloud189] getShareInfoByCodeV2 unexpected_body share=%s body=%s",
                self._tail(share_code),
                self._snippet(text),
            )
            return None
        root = ET.fromstring(text)
        share_id = self._xml_text(root, "shareId")
        file_id = self._xml_text(root, "fileId")
        share_mode = self._xml_text(root, "shareMode")
        is_folder = self._xml_text(root, "isFolder").lower() == "true"
        file_name = self._normalize_cloud189_name(self._xml_text(root, "fileName"))
        if not share_id or not file_id:
            logger.warning(
                "[cloud189] getShareInfoByCodeV2 xml_missing_fields share=%s share_id=%s file_id=%s share_mode=%s",
                self._tail(share_code),
                self._tail(share_id),
                self._tail(file_id),
                share_mode,
            )
            return None
        return {
            "shareId": share_id,
            "fileId": file_id,
            "shareMode": share_mode or "3",
            "isFolder": is_folder,
            "fileName": file_name,
            "shareDate": self._xml_text(root, "shareDate"),
            "expireTime": self._xml_text(root, "expireTime"),
            "expireType": self._xml_text(root, "expireType"),
            "creator": {"ownerAccount": self._xml_text(root, "creator/ownerAccount")},
        }

    def _check_access_code(self, share_code: str, access_code: str) -> Optional[str]:
        if not share_code or not access_code:
            return None
        url = f"{self.HOST_URL}/api/open/share/checkAccessCode.action"
        logger.info(
            "[cloud189] checkAccessCode request share=%s passcode=%s",
            self._tail(share_code),
            self._mask_passcode(access_code),
        )
        resp = self._session.get(
            url,
            params={
                "noCache": str(time.time()),
                "shareCode": str(share_code),
                "accessCode": str(access_code),
                "uuid": str(uuid.uuid4()),
            },
            timeout=15,
        )
        if resp.status_code != 200:
            logger.warning(
                "[cloud189] checkAccessCode http_status=%s share=%s",
                int(resp.status_code),
                self._tail(share_code),
            )
            return None
        try:
            j = resp.json()
        except Exception:
            logger.warning(
                "[cloud189] checkAccessCode invalid_json share=%s body=%s",
                self._tail(share_code),
                self._snippet(resp.text),
            )
            return None
        if not isinstance(j, dict):
            return None
        res_code = str(j.get("res_code") or j.get("resCode") or "").strip()
        res_msg = str(j.get("res_message") or j.get("resMessage") or "").strip()
        share_id = str(j.get("shareId") or "").strip()
        logger.info(
            "[cloud189] checkAccessCode response share=%s res_code=%s res_msg=%s share_id=%s",
            self._tail(share_code),
            res_code,
            res_msg,
            self._tail(share_id),
        )
        if not share_id:
            logger.warning(
                "[cloud189] checkAccessCode failed share=%s res_code=%s res_msg=%s passcode=%s body=%s",
                self._tail(share_code),
                res_code,
                res_msg,
                self._mask_passcode(access_code),
                self._snippet(resp.text),
            )
        return share_id or None

    def _list_share_dir_by_code_v2(
        self, meta: Dict[str, Any], file_id: str, access_code: str, *, is_folder: bool = True
    ) -> List[Dict[str, Any]]:
        url = f"{self.HOST_URL}/api/open/share/listShareDir.action"
        params: Dict[str, Any] = {
            "noCache": str(time.time()),
            "pageNum": 1,
            "pageSize": 60,
            "fileId": str(file_id),
            "shareDirFileId": str(file_id),
            "isFolder": "true" if is_folder else "false",
            "shareId": str(meta.get("shareId") or ""),
            "shareMode": str(meta.get("shareMode") or "3"),
            "iconOption": 5,
            "orderBy": "lastOpTime",
            "descending": "true",
            "accessCode": access_code or "",
        }

        def fetch(page: int, size: int):
            resp = self._request("GET", url, params={**params, "pageNum": page, "pageSize": size}, timeout=15)
            text = (getattr(resp, "text", "") or "").lstrip()
            if text.startswith("<?xml"):
                node = ET.fromstring(text).find("fileList")
                if node is None:
                    raise AdapterProtocolError("天翼分享缺少 fileList", reason="missing_file_list", protocol_drift=True)
                total = int(self._xml_text(node, "count") or 0)
                batch = []
                for child in node:
                    if child.tag in ("folder", "file"):
                        item = {k: self._xml_text(child, k) for k in ("id", "parentId", "name", "createDate", "lastOpTime", "size")}
                        item["isFolder"] = child.tag == "folder"
                        item["name"] = self._normalize_cloud189_name(item["name"])
                        batch.append(item)
            else:
                body = self._safe_json_dict(resp, required_keys=("res_code",), context="cloud189 share")
                if int(body["res_code"]) != 0:
                    raise RuntimeError(body.get("res_message") or "解析分享失败")
                ao = body.get("fileListAO")
                folders, files = self._folder_and_file_lists(ao)
                total = int(ao.get("count") or 0)
                batch = [
                    {
                        "id": _entry_id(it, "id"), "parentId": _entry_id(it, "parentId"),
                        "name": self._normalize_cloud189_name(it.get("name")),
                        "createDate": it.get("createDate"), "lastOpTime": it.get("lastOpTime"),
                        "size": 0 if folder else it.get("size") or 0, "isFolder": folder,
                    }
                    for folder, entries in ((True, folders), (False, files)) for it in entries
                ]
            if any(not it["id"] or not it["name"] for it in batch):
                raise AdapterProtocolError("天翼分享文件字段缺失", reason="invalid_share_item", protocol_drift=True)
            return batch, total, None

        return self._paginate_by_page(
            fetch, convert_item=dict, fid_getter=lambda row: row["id"], page_size=60, max_pages=200,
            strict=True, drive_label="天翼分享", on_after_page=lambda: time.sleep(0.2),
        )

    @staticmethod
    def _folder_and_file_lists(ao: Any) -> tuple[list, list]:
        if not isinstance(ao, dict) or not any(isinstance(ao.get(k), list) for k in ("folderList", "fileList")):
            raise AdapterProtocolError("天翼缺少目录列表", reason="missing_fileListAO_lists", protocol_drift=True)
        folders, files = ao.get("folderList"), ao.get("fileList")
        if any(rows is not None and (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows))
               for rows in (folders, files)):
            raise AdapterProtocolError("天翼目录列表格式异常", reason="invalid_file_list", protocol_drift=True)
        return folders or [], files or []

    def _build_share_full_path_by_code_v2(
        self, share_meta: Dict[str, Any], root_file_id: str, target_file_id: str, access_code: str
    ) -> List[Dict[str, str]]:
        root_id = str(root_file_id or "")
        target_id = str(target_file_id or "")
        if not root_id or not target_id or target_id in ("0", "root", "/") or target_id == root_id:
            return []

        q: List[str] = [root_id]
        idx = 0
        parent: Dict[str, str] = {root_id: ""}
        name: Dict[str, str] = {root_id: self._normalize_cloud189_name(share_meta.get("fileName"))}

        max_nodes = 400
        while idx < len(q) and len(parent) < max_nodes and target_id not in parent:
            cur = q[idx]
            idx += 1
            try:
                items = self._list_share_dir_by_code_v2(share_meta, cur, access_code)
            except Exception as exc:
                logger.debug("[cloud189] list share dir skipped cur=%s: %s", cur, exc)
                continue
            for it in items:
                try:
                    if not it.get("isFolder"):
                        continue
                    cid = _entry_id(it, "id")
                    if not cid or cid in parent:
                        continue
                    parent_id = _entry_id(it, "parentId") or cur
                    parent[cid] = parent_id
                    name[cid] = str(it.get("name") or "")
                    q.append(cid)
                except Exception as exc:
                    logger.debug("[cloud189] parse share folder item skipped: %s", exc)
                    continue

        if target_id not in parent:
            return []

        path: List[Dict[str, str]] = []
        cur = target_id
        guard = 0
        while cur and cur != root_id and guard < 50:
            guard += 1
            path.insert(0, {"fid": cur, "file_name": name.get(cur, "")})
            cur = parent.get(cur, "")
        return path

    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        if not pwd_id:
            return {"status": 400, "message": "分享链接无效", "data": {}}
        try:
            share_code = pwd_id
            meta2 = self._get_share_info_by_code_v2(share_code)
            if meta2:
                share_mode = str(meta2.get("shareMode") or "3")
                share_id = str(meta2.get("shareId") or "")
                file_id = _entry_id(meta2, "fileId")
                # R2-127: 分享已过期/取消/无权限时 meta2 往往既无 shareId 也无 fileId 或带错误码，不能误报「提取码不能为空」
                if meta2.get("errorCode") or str(meta2.get("expireType")) == "-1" or (not share_id and not file_id and share_mode != "1"):
                    return {"status": 404, "message": "分享已失效或无权限", "data": {}}
                if share_mode == "1":
                    if not passcode:
                        if not share_id and not file_id and not meta2.get("needAccessCode"):
                            return {"status": 404, "message": "分享已失效或无权限", "data": {}}
                        return {"status": 400, "message": "提取码不能为空", "data": {}}
                    checked = self._check_access_code(share_code, passcode or "")
                    if not checked:
                        logger.warning(
                            "[cloud189] get_stoken access_code_invalid share=%s share_mode=%s",
                            self._tail(share_code),
                            share_mode,
                        )
                        return {"status": 403, "message": "提取码错误", "data": {}}
                    share_id = checked
                if not share_id:
                    logger.warning(
                        "[cloud189] get_stoken share_id_empty share=%s share_mode=%s file_id=%s",
                        self._tail(share_code),
                        share_mode,
                        self._tail(_entry_id(meta2, "fileId")),
                    )
                stoken_obj = {
                    "shareId": share_id,
                    "shareMode": share_mode,
                    "rootFileId": meta2.get("fileId"),
                    "isFolder": bool(meta2.get("isFolder")),
                    "accessCode": passcode or "",
                }
                creator = meta2.get("creator")
                return {"status": 200, "data": {
                    "stoken": json.dumps(stoken_obj, ensure_ascii=False),
                    "shareDate": meta2.get("shareDate"),
                    "expireTime": meta2.get("expireTime"),
                    "creator": {"ownerAccount": creator.get("ownerAccount")} if isinstance(creator, dict) else None,
                }}

            logger.warning(
                "[cloud189] get_stoken fallback_web_share share=%s passcode=%s",
                self._tail(share_code),
                self._mask_passcode(passcode),
            )
            html = self._fetch_share_page(pwd_id)
            meta = self._parse_share_page(html)
            if meta.get("invalid") == "1":
                return {"status": 404, "message": "分享已失效或无权限", "data": {}}
            share_id = meta.get("shareId") or ""
            is_file = meta.get("is_file") == "1"
            if not share_id:
                logger.warning(
                    "[cloud189] get_stoken parse_share_page_failed share=%s body=%s",
                    self._tail(share_code),
                    self._snippet(html),
                )
                return {"status": 502, "message": "分享页面响应解析失败", "data": {}}
            if is_file:
                ok = self._verify_share_file(share_id, passcode or "")
                if ok:
                    return {"status": 200, "data": {"stoken": passcode or ""}}
                if not passcode and meta.get("need_pwd") == "1":
                    return {"status": 400, "message": "提取码不能为空", "data": {}}
                if not passcode:
                    return {"status": 404, "message": "分享已失效或无权限", "data": {}}
                return {"status": 403, "message": "提取码错误", "data": {}}
            verify_code = meta.get("verifyCode") or ""
            if not verify_code:
                return {"status": 404, "message": "分享已失效或无权限", "data": {}}
            ok, need_pwd = self._verify_share_folder(share_id, verify_code, passcode or "")
            if ok:
                return {"status": 200, "data": {"stoken": passcode or ""}}
            if need_pwd and not passcode:
                return {"status": 400, "message": "提取码不能为空", "data": {}}
            if not need_pwd:
                return {"status": 404, "message": "分享已失效或无权限", "data": {}}
            return {"status": 403, "message": "提取码错误", "data": {}}
        except Exception as e:
            return {"status": 500, "message": str(e), "data": {}}

    def _verify_share_file(self, share_id: str, access_code: str) -> bool:
        url = f"{self.HOST_URL}/shareFileVerifyPass.action"
        params = {"fileVO.id": share_id, "accessCode": access_code or ""}
        resp = self._session.get(url, params=params, timeout=15)
        if resp.status_code != 200:
            return False
        try:
            j = resp.json()
        except ValueError as exc:
            logger.debug("[cloud189] parse check json response skipped: %s", exc)
            return False
        return isinstance(j, dict) and bool(j)

    def _verify_share_folder(self, share_id: str, verify_code: str, access_code: str) -> Tuple[bool, bool]:
        url = f"{self.HOST_URL}/v2/listShareDir.action"
        params = {
            "shareId": share_id,
            "verifyCode": verify_code,
            "accessCode": access_code or "undefined",
            "orderBy": 1,
            "order": "ASC",
            "pageNum": 1,
            "pageSize": 1,
        }
        resp = self._session.get(url, params=params, timeout=15)
        if resp.status_code != 200:
            return False, False
        try:
            j = resp.json()
        except Exception:
            return False, False
        if isinstance(j, dict) and "errorVO" in j:
            return False, True
        return True, False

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
        share_code = pwd_id
        meta2 = self._get_share_info_by_code_v2(share_code)
        if meta2:
            access_code = ""
            share_id = str(meta2.get("shareId") or "")
            share_mode = str(meta2.get("shareMode") or "3")
            root_file_id = _entry_id(meta2, "fileId")
            try:
                st = json.loads(stoken) if stoken and stoken.strip().startswith("{") else {}
                if isinstance(st, dict):
                    access_code = str(st.get("accessCode") or "")
                    token_share_id = str(st.get("shareId") or "").strip()
                    token_share_mode = str(st.get("shareMode") or "").strip()
                    token_root_file_id = _entry_id(st, "rootFileId").strip()
                    if token_share_id and not share_id:
                        share_id = token_share_id
                    if token_share_mode:
                        share_mode = token_share_mode
                    if token_root_file_id and not root_file_id:
                        root_file_id = token_root_file_id
            except Exception:
                access_code = ""
            file_id = root_file_id if not pdir_fid or str(pdir_fid) in ("0", "root", "/") else str(pdir_fid)
            resolved_pdir_fid: str | None = None
            try:
                share_meta = {"shareId": share_id, "shareMode": share_mode}
                items = self._list_share_dir_by_code_v2(share_meta, file_id, access_code, is_folder=True)
                if (not items) and file_id and (file_id != root_file_id) and str(file_id) not in ("0", "root", "/"):
                    file_items = self._list_share_dir_by_code_v2(share_meta, file_id, access_code, is_folder=False)
                    if file_items:
                        parent_id = _entry_id(file_items[0], "parentId").strip()
                        if parent_id and parent_id != file_id:
                            resolved_pdir_fid = parent_id
                            file_id = parent_id
                            items = self._list_share_dir_by_code_v2(share_meta, file_id, access_code, is_folder=True)
            except Exception as e:
                return {"code": 1, "message": str(e) or "解析分享失败", "data": {"list": []}}
            parent_id = str(file_id)
            data_list: List[Dict[str, Any]] = []
            for it in items:
                name = self._normalize_cloud189_name(it.get("name"))
                is_folder = bool(it.get("isFolder"))
                pid = _entry_id(it, "parentId") or parent_id
                token = json.dumps({"pid": pid, "dir": 1 if is_folder else 0, "name": name}, ensure_ascii=False)
                try:
                    size = int(it.get("size") or 0)
                except Exception:
                    size = 0
                data_list.append(
                    {
                        "fid": str(it.get("id", "")),
                        "file_name": name,
                        "dir": bool(is_folder),
                        "size": size,
                        "updated_at": self._parse_time_to_ts(it.get("lastOpTime") or it.get("createDate")),
                        "share_fid_token": token,
                    }
                )
            full_path: List[Dict[str, str]] = []
            if fetch_share_full_path:
                try:
                    share_meta = {"shareId": share_id, "shareMode": share_mode, "fileName": self._normalize_cloud189_name(meta2.get("fileName"))}
                    full_path = self._build_share_full_path_by_code_v2(share_meta, root_file_id, file_id, access_code)
                except Exception:
                    full_path = []
            data: Dict[str, Any] = {"list": data_list, "full_path": full_path}
            if resolved_pdir_fid:
                data["resolved_pdir_fid"] = resolved_pdir_fid
            return {"code": 0, "message": "success", "data": data}

        html = self._fetch_share_page(pwd_id)
        meta = self._parse_share_page(html)
        if meta.get("invalid") == "1":
            return {"code": 1, "message": "分享不存在或已失效", "data": {"list": []}}
        share_id = meta.get("shareId") or ""
        if not share_id:
            return {"code": 1, "message": "解析分享失败", "data": {"list": []}}
        if meta.get("is_file") == "1":
            info = self._get_share_file_info(share_id, stoken or "")
            if not info:
                return {"code": 1, "message": "提取码错误或资源不可访问", "data": {"list": []}}
            norm_file_name = self._normalize_cloud189_name(info.get("fileName"))
            item = {
                "fid": str(info.get("fileId", "")),
                "file_name": norm_file_name,
                "dir": False,
                "size": info.get("fileSize", 0) or 0,
                "updated_at": 0,
                "share_fid_token": json.dumps(
                    {"pid": "0", "dir": 0, "name": norm_file_name},
                    ensure_ascii=False,
                ),
            }
            return {"code": 0, "message": "success", "data": {"list": [item], "full_path": []}}
        verify_code = meta.get("verifyCode") or ""
        if not verify_code:
            return {"code": 1, "message": "解析分享失败", "data": {"list": []}}
        try:
            parent_id = str(pdir_fid or "0")
        except Exception:
            parent_id = "0"
        try:
            items = self._list_share_dir(share_id, verify_code, stoken or "", parent_id)
        except RuntimeError as exc:
            return {"code": 1, "message": str(exc), "data": {"list": []}}
        data_list: List[Dict[str, Any]] = []
        for it in items:
            name = self._normalize_cloud189_name(it.get("fileName"))
            is_folder = bool(it.get("isFolder")) or str(it.get("isFolder", "")).strip() == "1"
            token = json.dumps({"pid": parent_id, "dir": 1 if is_folder else 0, "name": name})
            data_list.append(
                {
                    "fid": str(it.get("fileId", "")),
                    "file_name": name,
                    "dir": bool(is_folder),
                    "size": it.get("fileSize", 0) or 0,
                    "updated_at": self._parse_time_to_ts(it.get("lastOpTime") or it.get("createTime")),
                    "share_fid_token": token,
                }
            )
        return {"code": 0, "message": "success", "data": {"list": data_list, "full_path": []}}

    def _get_share_file_info(self, share_id: str, access_code: str) -> Optional[Dict[str, Any]]:
        url = f"{self.HOST_URL}/shareFileVerifyPass.action"
        params = {"fileVO.id": share_id, "accessCode": access_code or ""}
        count_detail_request(self.DRIVE_TYPE, url)
        resp = self._session.get(url, params=params, timeout=15)
        if resp.status_code != 200:
            return None
        try:
            j = resp.json()
        except ValueError as exc:
            logger.debug("[cloud189] parse json dict response skipped: %s", exc)
            return None
        if not isinstance(j, dict) or not j:
            return None
        return j

    def _list_share_dir(
        self,
        share_id: str,
        verify_code: str,
        access_code: str,
        parent_id: str,
    ) -> List[Dict[str, Any]]:
        url = f"{self.HOST_URL}/v2/listShareDir.action"

        def fetch(page: int, size: int):
            params: Dict[str, Any] = {
                "shareId": share_id,
                "verifyCode": verify_code,
                "accessCode": access_code or "undefined",
                "orderBy": 1,
                "order": "ASC",
                "pageNum": page,
                "pageSize": size,
            }
            if parent_id not in ("0", "", None):
                params["fileId"] = parent_id
            j = self._request_json("GET", url, params=params, timeout=15)
            if isinstance(j, dict) and "errorVO" in j:
                raise RuntimeError("提取码错误或资源不可访问")
            data = self._safe_json_dict(j, required_keys=("data",), context="cloud189 share")["data"]
            if not isinstance(data, list) or any(
                not isinstance(row, dict) or row.get("fileId") in (None, "") or not row.get("fileName") for row in data
            ):
                raise AdapterProtocolError("天翼分享列表格式异常", reason="invalid_share_list", protocol_drift=True)
            count = j.get("recordCount")
            return data, int(count) if count is not None else None, None

        return self._paginate_by_page(
            fetch, convert_item=dict, fid_getter=lambda row: str(row["fileId"]),
            page_size=60, max_pages=100, strict=True, drive_label="天翼分享",
        )

    def _map_root_fid(self, fid: str) -> str:
        if not fid or str(fid) in ("0", "root", "/"):
            return "-11"
        return str(fid)

    def _convert_cloud189_entry(self, it: Dict[str, Any], *, is_root: bool, from_folder_list: bool = False) -> Dict[str, Any]:
        fid = _entry_id(it, "fileId", "id") if is_root else _entry_id(it, "id")
        if is_root:
            is_folder = bool(it.get("isFolder", fid == "0"))
        else:
            is_folder = from_folder_list or "fileCount" in it or bool(it.get("isFolder"))
        content_hash = "" if is_folder else str(it.get("md5") or it.get("fileMd5") or it.get("content_hash") or "").strip().lower()
        return {
            "fid": fid,
            "file_name": self._normalize_cloud189_name(it.get("fileName", it.get("name")) if is_root else it.get("name")),
            "dir": bool(is_folder),
            "size": (it.get("fileSize", 0) if is_root else it.get("size", 0)) or 0,
            "updated_at": self._parse_time_to_ts(it.get("lastOpTime") or it.get("createTime" if is_root else "createDate")),
            "content_hash": content_hash,
            "share_fid_token": "",
        }

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        from app.extensions.runtime.drive_op import is_adapter_throttle_bypassed

        def _after_page() -> None:
            if not is_adapter_throttle_bypassed():
                time.sleep(0.1)

        try:
            self._ensure_login()
            from app.extensions.adapters.cloud189_family_ops import is_family_storage_space, list_family_dir
            if self._storage_space != "personal" and not is_family_storage_space(self):
                raise ValueError("请先选择有效的家庭云空间")
            if is_family_storage_space(self):
                return list_family_dir(self, pdir_fid, max_items=max_items)
            fid = self._map_root_fid(pdir_fid)
            host_url = self.get_effective_base_url(self.HOST_URL)
            init_page_size = self.get_effective_page_size(500, max_size=500)
            if req := page_request(self):
                init_page_size = req.size(init_page_size)
            if str(fid) == "-11":
                url = f"{host_url}/api/portal/listFiles.action"
                page_sz = [init_page_size]
                fallback_sizes = [] if req else [s for s in (200, 60) if s < init_page_size]

                def _fetch_root(page: int, _size: int) -> tuple[list[Any], Optional[int], Optional[bool]]:
                    while True:
                        j = self._request_json(
                            "GET",
                            url,
                            params={"fileId": "-11", "pageNum": page, "pageSize": page_sz[0], "noCache": str(time.time())},
                            timeout=15,
                        )
                        if page == 1 and fallback_sizes and (not isinstance(j, dict) or self._has_api_error(j) or "data" not in j):
                            page_sz[0] = fallback_sizes.pop(0)
                            continue
                        break
                    if not isinstance(j, dict) or self._has_api_error(j) or "data" not in j:
                        err_detail = (j.get("res_message") or j.get("errorMsg") or j.get("res_code") or j.get("errorCode")) if isinstance(j, dict) else "invalid response"
                        raise RuntimeError(f"获取天翼根目录列表失败: {err_detail}")
                    data = j.get("data")
                    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
                        raise AdapterProtocolError("protocol_drift: 天翼根目录列表响应 data 字段缺失或非 list", reason="invalid_root_data_type", protocol_drift=True)
                    rc = j.get("recordCount")
                    total_hint = rc if isinstance(rc, int) and rc >= 0 else None
                    return data, total_hint, None

                merged = self._paginate_by_page(
                    _fetch_root,
                    convert_item=lambda it: self._convert_cloud189_entry(it, is_root=True),
                    page_size=init_page_size,
                    max_pages=100,
                    max_items=max_items,
                    drive_label="天翼根目录",
                    on_after_page=_after_page,
                )
                return {"code": 0, "message": "success", "data": {"list": merged}}

            url = f"{host_url}/api/open/file/listFiles.action"
            sub_sz = [init_page_size]
            sub_fallback = [] if req else [s for s in (200, 60) if s < init_page_size]

            def _fetch_sub(page: int, _size: int) -> tuple[list[Any], Optional[int], Optional[bool]]:
                while True:
                    j = self._request_json(
                        "GET",
                        url,
                        params={
                            "folderId": str(fid), "orderBy": "lastOpTime", "descending": "true",
                            "pageNum": page, "pageSize": sub_sz[0], "iconOption": 5, "mediaType": 0, "noCache": str(time.time()),
                        },
                        timeout=15,
                    )
                    if page == 1 and sub_fallback and (not isinstance(j, dict) or self._has_api_error(j) or not isinstance(j.get("fileListAO"), dict)):
                        sub_sz[0] = sub_fallback.pop(0)
                        continue
                    break
                if not isinstance(j, dict) or self._has_api_error(j) or not isinstance(j.get("fileListAO"), dict):
                    err_detail = (j.get("res_message") or j.get("errorMsg") or j.get("res_code") or j.get("errorCode")) if isinstance(j, dict) else "invalid response"
                    raise RuntimeError(f"获取天翼子目录列表失败: {err_detail}")
                ao = j["fileListAO"]
                raw_folders, raw_files = self._folder_and_file_lists(ao)
                batch = [(True, it) for it in raw_folders] + [(False, it) for it in raw_files]
                cnt = ao.get("count")
                total_hint = cnt if isinstance(cnt, int) and cnt >= 0 else None
                return batch, total_hint, None

            merged = self._paginate_by_page(
                _fetch_sub,
                convert_item=lambda pair: self._convert_cloud189_entry(pair[1], is_root=False, from_folder_list=pair[0]),
                page_size=init_page_size,
                max_pages=200,
                max_items=max_items,
                drive_label="天翼子目录",
                on_after_page=_after_page,
            )
            return {"code": 0, "message": "success", "data": {"list": merged}}
        except AdapterProtocolError as exc:
            return exc.to_error_response()
        except Exception as e:
            return {"code": 1, "message": str(e), "data": {"list": []}}

    def mkdir(self, dir_path: str) -> Dict:
        if not dir_path:
            return {"code": 1, "message": "目录不能为空", "data": {}}
        try:
            tianyi.personal_only(self)
            self._ensure_login()
        except Exception as e:
            return {"code": 1, "message": str(e), "data": {}}
        p = re.sub(r"/{2,}", "/", f"/{dir_path}".strip())
        if p == "/":
            return {"code": 0, "message": "success", "data": {"fid": "0"}}
        parts = [x for x in p.split("/") if x]
        parent_id = "-11"
        for name in parts:
            try:
                found = self._find_child_folder(parent_id, name)
            except (AdapterProtocolError, requests.RequestException) as exc:
                return {"code": 1, "message": str(exc), "data": {}}
            if found:
                parent_id = found
                continue
            url = f"{self.HOST_URL}/v2/createFolder.action"
            try:
                j = self._request_json("GET", url, params={"parentId": str(parent_id), "fileName": name}, timeout=15)
            except Exception:
                fallback_fid = self._create_folder_fallback(parent_id, name)
                if fallback_fid:
                    parent_id = fallback_fid
                    continue
                time.sleep(0.3)
                retry_found = self._find_child_folder(parent_id, name)
                if retry_found:
                    parent_id = retry_found
                    continue
                return {"code": 1, "message": f"mkdir failed: createFolder 异常且目录未找到 parent={parent_id} name={name}", "data": {}}
            fid = _entry_id(j, "fileId", "id") if isinstance(j, dict) else ""
            if not fid:
                retry_found = self._find_child_folder(parent_id, name)
                if retry_found:
                    parent_id = retry_found
                    continue
                return {"code": 1, "message": "创建目录失败", "data": {}}
            parent_id = str(fid)
            time.sleep(0.1)
        return {"code": 0, "message": "success", "data": {"fid": str(parent_id)}}

    def _find_child_folder(self, parent_id: str, folder_name: str) -> str:
        self._ensure_login()
        url = f"{self.HOST_URL}/api/open/file/listFiles.action"
        target_folder_norm = self._normalize_cloud189_name(folder_name)
        last_page = 0

        def fetch(page: int, size: int):
            nonlocal last_page
            last_page = page
            params = {
                "folderId": str(parent_id),
                "orderBy": "lastOpTime",
                "descending": "true",
                "pageNum": page,
                "pageSize": size,
                "iconOption": 5,
                "mediaType": 0,
                "noCache": str(time.time()),
            }
            resp = self._session.get(url, params=params, timeout=15)
            resp.raise_for_status()
            j = self._safe_json_dict(resp, required_keys=("fileListAO",), context="cloud189 lookup")
            folders, files = self._folder_and_file_lists(j["fileListAO"])
            if any(not isinstance(it, dict) or it.get("id") in (None, "") or not it.get("name") for it in folders + files):
                raise AdapterProtocolError("天翼目录项字段缺失", reason="invalid_child", protocol_drift=True)
            count = j["fileListAO"].get("count")
            batch = [{"fid": str(it["id"]), "name": self._normalize_cloud189_name(it["name"])} for it in folders]
            batch.extend({"fid": str(it["id"]), "name": None} for it in files)
            # A name miss is not a promise of another page. Let the paginator
            # verify the total (or use short pages if the API omits it).
            return batch, int(count) if str(count).isdigit() else None, None

        rows = self._paginate_by_page(
            fetch, convert_item=dict, page_size=60, max_pages=50, drive_label="天翼目录查找",
            on_after_page=lambda: time.sleep(0.1),
        )
        for it in rows:
            if it["name"] == target_folder_norm:
                return it["fid"]
        if last_page <= 2:
            try:
                params_alt = {
                    "folderId": str(parent_id),
                    "orderBy": "filename",
                    "descending": "false",
                    "pageNum": 1,
                    "pageSize": 200,
                    "mediaType": 0,
                    "noCache": str(time.time()),
                }
                resp2 = self._session.get(url, params=params_alt, timeout=15)
                if resp2.status_code == 200:
                    j2 = self._safe_json_dict(resp2, required_keys=("fileListAO",), context="cloud189 lookup")
                    folder_list2, _ = self._folder_and_file_lists(j2["fileListAO"])
                    for it in folder_list2:
                        if self._normalize_cloud189_name(it.get("name")) == target_folder_norm:
                            return str(it.get("id", ""))
            except Exception as exc:
                logger.debug("[cloud189] _find_child_folder alt sort lookup failed parent=%s err=%s", parent_id, exc)
        return ""

    def _create_folder_fallback(self, parent_id: str, folder_name: str) -> str:

        try:
            url = f"{self.HOST_URL}/v2/createFolder.action"
            resp = self._request(
                "GET", url,
                params={"parentId": str(parent_id), "fileName": folder_name},
                timeout=15,
                raise_status=False,
            )
            try:
                j = resp.json()
            except Exception as exc:
                logger.debug("[cloud189] _create_folder_fallback decode json failed err=%s", exc)
                return ""
            if isinstance(j, dict):
                fid = _entry_id(j, "fileId", "id")
                if fid:
                    return fid
                res_data = j.get("data") or j.get("res") or {}
                if isinstance(res_data, dict):
                    return _entry_id(res_data, "fileId", "id", "folderId")
        except Exception as exc:
            logger.debug("[cloud189] _create_folder_fallback failed parent=%s name=%s err=%s", parent_id, folder_name, exc)
        return ""

    def rename(self, fid: str, file_name: str) -> Dict:
        try:
            tianyi.personal_only(self)
            self._ensure_login()
            url = f"{self.HOST_URL}/api/open/file/renameFile.action"
            new_name = str(file_name or "").replace("/", "_").strip()
            if not new_name:
                return {"code": 1, "message": "文件名不能为空", "data": {}}
            resp = self._session.post(
                url,
                data={"fileId": str(fid), "destFileName": new_name, "noCache": str(time.time())},
                headers={"Referer": "https://cloud.189.cn/", "Origin": "https://cloud.189.cn"},
                timeout=15,
            )
            resp.raise_for_status()
            j = resp.json()
            if isinstance(j, dict):
                if int(j.get("res_code", 1)) == 0:
                    return {"code": 0, "message": "success", "data": {}}
                if j.get("success") is True:
                    return {"code": 0, "message": "success", "data": {}}
                msg = j.get("res_message") or j.get("msg") or j.get("message") or ""
                return {"code": 1, "message": str(msg or "重命名失败"), "data": {}}
            return {"code": 1, "message": "重命名失败", "data": {}}
        except Exception as e:
            return {"code": 1, "message": str(e), "data": {}}

    def delete(self, filelist: List[str]) -> Dict:
        try:
            tianyi.personal_only(self)
            self._ensure_login()
            if not filelist:
                return {"code": 0, "message": "success", "data": {}}
            task_infos = tianyi.verified_targets(self, filelist)
            task_id = self._open_batch_create_task("DELETE", task_infos, "")
            # R2-150: 按文件数动态计算轮询上限（每文件 1s，最少 60s），超时前再查一次最终状态防误报
            max_tries = max(120, len(task_infos) * 2)
            tries = 0
            poll_started = time.monotonic()
            last_j: Any = None
            while True:
                j = tianyi.check_task(self._open_batch_check_task("DELETE", task_id), task_id)
                last_j = j
                status = j.get("taskStatus")
                if self._debug:
                    try:
                        logger.info(f"[cloud189] delete poll: taskId={task_id} try={tries} status={status}")
                    except Exception as exc:
                        logger.debug("[cloud189] log delete poll skipped: %s", exc)
                if status in (4, "4"):
                    break
                if status in (5, "5", -1, "-1"):
                    msg = j.get("taskErrorMsg") or j.get("res_message") or j.get("msg") or ""
                    raise RuntimeError(str(msg or "删除失败"))
                tries += 1
                if tries >= max_tries:
                    final_j = tianyi.check_task(self._open_batch_check_task("DELETE", task_id), task_id)
                    last_j = final_j
                    final_status = final_j.get("taskStatus")
                    if final_status in (4, "4"):
                        break
                    waited_s = max(0.0, time.monotonic() - poll_started)
                    raise RuntimeError(
                        f"删除超时（taskId={task_id}，已等待={waited_s:.1f}s，共 {len(task_infos)} 项，status={final_status}）"
                    )
                time.sleep(0.5)

            self._raise_if_batch_failed(last_j, "删除")

            remaining: List[str] = []
            for it in task_infos:
                fid = str(it.get("fileId") or "")
                if not fid:
                    continue
                tries2 = 0
                while tries2 < 6:
                    if not self._is_file_still_present_after_delete(fid):
                        break
                    tries2 += 1
                    time.sleep(0.6)
                if self._is_file_still_present_after_delete(fid):
                    remaining.append(fid)
            if remaining:
                if self._debug:
                    try:
                        msg = json.dumps(last_j, ensure_ascii=False)
                    except Exception:
                        msg = str(last_j)
                    try:
                        logger.info(f"[cloud189] delete verify remaining={remaining[:20]} task={msg[:800]}")
                    except Exception as exc:
                        logger.debug("[cloud189] log delete verify skipped: %s", exc)
                raise RuntimeError(
                    f"天翼批量删除后仍有残留未删除（remaining={remaining[:10]}，count={len(remaining)}）"
                )
            return {"code": 0, "message": "success", "data": {}}
        except AdapterProtocolError as exc:
            return exc.to_error_response()
        except Exception as e:
            return {"code": 1, "message": str(e), "data": {}}

    @staticmethod
    def _has_api_error(payload: Dict[str, Any]) -> bool:
        """R2-133: 统一判定天翼 JSON 是否返回错误，避免 errorCode='0'/res_code=0 被当成真值误判失败。"""
        err_code = str(payload.get("errorCode") if payload.get("errorCode") is not None else "").strip()
        if err_code not in ("", "0"):
            return True
        err_msg = str(payload.get("errorMsg") or "").strip()
        if err_msg:
            return True
        res_code = payload.get("res_code")
        if res_code is not None and str(res_code).strip() not in ("", "0"):
            return True
        return False

    def _move_single_file_open(self, file_id: str, target_folder_id: str) -> Dict[str, Any]:
        """R2-128: 天翼单文件移动兜底接口 /api/open/file/moveFile.action。"""
        tianyi.personal_only(self)
        self._ensure_login()
        url = f"{self.HOST_URL}/api/open/file/moveFile.action"
        resp = self._request(
            "POST",
            url,
            data={"fileId": str(file_id), "targetFolderId": str(target_folder_id)},
            timeout=15,
            raise_status=False,
        )
        if self._debug:
            t = (resp.text or "").replace("\r", " ").replace("\n", " ").strip()
            logger.info("[cloud189] moveFile: fid=%s target=%s http=%s body=%s", file_id, target_folder_id, resp.status_code, t[:500])
        resp.raise_for_status()
        j = resp.json() if resp.text else {}
        if isinstance(j, dict):
            if self._has_api_error(j):
                raise RuntimeError(str(j.get("res_message") or j.get("errorMsg") or j.get("msg") or "单文件移动失败"))
        return j if isinstance(j, dict) else {}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        """R2-128: 天翼云盘真实移动实现：优先 /api/open/batch/createBatchTask.action(type=MOVE)，失败兜底 moveFile.action。"""
        try:
            tianyi.personal_only(self)
            self._ensure_login()
            cleaned_fids = [str(fid).strip() for fid in (fids or []) if str(fid).strip()]
            if not cleaned_fids:
                return {"code": 0, "message": "success", "data": {}}
            target_fid = str(to_pdir_fid or "").strip()
            if not target_fid:
                return {"code": 1, "message": "目标目录 ID 不能为空", "data": {}}

            task_infos = tianyi.verified_targets(self, cleaned_fids)
            batch_failed_ids: List[str] = []
            try:
                task_id = self._open_batch_create_task("MOVE", task_infos, target_folder_id=target_fid)
                tries = 0
                last_j: Any = None
                while True:
                    j = self._open_batch_check_task("MOVE", task_id)
                    last_j = j
                    status = j.get("taskStatus")
                    if self._debug:
                        logger.info("[cloud189] move poll: taskId=%s try=%s status=%s", task_id, tries, status)
                    if status in (4, "4"):
                        break
                    if status in (5, "5", -1, "-1"):
                        msg = j.get("taskErrorMsg") or j.get("res_message") or j.get("msg") or ""
                        raise RuntimeError(str(msg or "移动失败"))
                    tries += 1
                    if tries > 120:
                        raise RuntimeError("移动超时")
                    time.sleep(0.5)
                failed_count, failed_ids = self._extract_batch_failures(last_j)
                if failed_count > 0 or failed_ids:
                    cleaned_set = set(cleaned_fids)
                    matched_failed = [fid for fid in failed_ids if fid in cleaned_set]
                    batch_failed_ids = matched_failed if matched_failed else list(failed_ids)
                    self._raise_if_batch_failed(last_j, "移动")
                return {
                    "code": 0,
                    "message": "success",
                    "data": {"task_id": task_id, "target_folder_id": target_fid, "count": len(cleaned_fids)},
                }
            except Exception as batch_exc:
                if not batch_failed_ids or not set(batch_failed_ids).issubset(cleaned_fids):
                    raise
                fallback_fids = batch_failed_ids
                logger.warning(
                    "[cloud189] 批量移动失败，尝试单文件 moveFile.action 兜底 (count=%s): %s",
                    len(fallback_fids),
                    batch_exc,
                )
                for fid in fallback_fids:
                    self._move_single_file_open(fid, target_fid)
                return {
                    "code": 0,
                    "message": "success",
                    "data": {"fallback": "moveFile", "target_folder_id": target_fid, "count": len(fallback_fids)},
                }
        except Exception as e:
            return {"code": 1, "message": str(e), "data": {}}

    def _probe_is_folder(self, file_id: str) -> Optional[bool]:
        """m-13: 当 getFileInfo 未命中时，通过轻量 listFiles(pageSize=1) 探测该 fid 是否为文件夹（返回 True/None）。"""
        try:
            url = f"{self.HOST_URL}/api/open/file/listFiles.action"
            params = {
                "folderId": str(file_id),
                "pageNum": 1,
                "pageSize": 1,
                "mediaType": 0,
                "noCache": str(time.time()),
            }
            j = self._request_json("GET", url, params=params, timeout=10)
            if isinstance(j, dict) and not self._has_api_error(j) and isinstance(j.get("fileListAO"), dict):
                return True
        except Exception as exc:
            logger.debug("[cloud189] _probe_is_folder skipped fid=%s err=%s", file_id, exc)
        return None

    def _get_file_info(self, file_id: str) -> Optional[Dict[str, Any]]:
        try:
            self._ensure_login()
        except Exception as exc:
            logger.debug("[cloud189] _get_file_info ensure_login failed: %s", exc)
            return None
        url = f"{self.HOST_URL}/v2/getFileInfo.action"
        resp = self._session.get(url, params={"fileId": str(file_id)}, timeout=15)
        if resp.status_code != 200:
            raise AdapterProtocolError("获取天翼文件详情失败，已停止操作", code=resp.status_code)
        try:
            j = resp.json()
        except ValueError as exc:
            raise AdapterProtocolError("天翼返回的文件详情无法识别，已停止操作") from exc
        if not isinstance(j, dict):
            return None
        if self._has_api_error(j):
            return None
        if j.get("success") is False:
            return None
        if "fileId" not in j:
            return None
        if "fileName" in j:
            j["fileName"] = self._normalize_cloud189_name(j.get("fileName"))
        return j

    def _is_file_still_present_after_delete(self, file_id: str) -> bool:
        """v3.2.0: 删除后存在性复核委托 cloud189_upload.is_cloud189_file_present_open。"""
        from app.services.cloud189_upload import is_cloud189_file_present_open

        return is_cloud189_file_present_open(self, file_id)

    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        try:
            tianyi.personal_only(self)
            self._ensure_login()
        except Exception as exc:
            logger.debug("[cloud189] get_fids ensure_login failed: %s", exc)
            return []
        result: List[Dict[str, str]] = []
        for p in file_paths:
            p_norm = re.sub(r"/{2,}", "/", f"/{p}".strip())
            if p_norm == "/":
                result.append({"file_path": "/", "fid": "0"})
                continue
            parts = [x for x in p_norm.split("/") if x]
            parent_id = "-11"
            ok = True
            for name in parts:
                found = self._find_child_folder(parent_id, name)
                if not found:
                    ok = False
                    break
                parent_id = found
            if ok:
                result.append({"file_path": p_norm, "fid": str(parent_id)})
        return result

    def get_download_url_by_fid(self, file_id: str, user_agent: str = "", *, file_size: int = 0) -> str:
        """R2-133 / v2.28.4 / v2.31.0 / v3.1.0: 按 fileId 换取天翼 CDN 直链（支持家庭云空间隔离与 >950MB 短路）。"""
        self._ensure_login()
        from app.extensions.adapters.cloud189_family_ops import get_family_download_url, is_family_storage_space
        if self._storage_space != "personal" and not is_family_storage_space(self):
            raise ValueError("请先选择有效的家庭云空间")
        if is_family_storage_space(self):
            return get_family_download_url(self, file_id, user_agent=user_agent, file_size=file_size)
        fid = str(file_id or "").strip()
        if not fid:
            raise RuntimeError("fileId 缺失")
        headers: Dict[str, str] = {"User-Agent": str(user_agent).strip()} if str(user_agent or "").strip() else {}

        def _extract_url(payload: Any) -> str:
            if not isinstance(payload, dict):
                return ""
            u = str(payload.get("fileDownloadUrl") or payload.get("downloadUrl") or payload.get("url") or "").strip()
            if not u:
                vo = payload.get("fileDownloadVO") if isinstance(payload.get("fileDownloadVO"), dict) else {}
                u = str(vo.get("fileDownloadUrl") or vo.get("downloadUrl") or vo.get("url") or "").strip()
            if u:
                u = html.unescape(u).strip()
                if u.startswith("//"):
                    u = f"https:{u}"
                elif u.startswith("http://"):
                    u = f"https://{u[7:]}"
            return u

        info_url = f"{self.HOST_URL}/api/open/file/getFileInfo.action"
        # v2.31.0 提速优化：已知文件 >= 950 MiB 直接走 getFileInfo.action，避免先打 getFileDownloadUrl 吃一次 400 FileTooLarge (~250ms)
        if int(file_size or 0) >= 950 * 1024 * 1024:
            try:
                j_fast = self._request_json(
                    "GET",
                    info_url,
                    params={"fileId": fid, "noCache": str(time.time())},
                    headers=headers,
                    timeout=20,
                )
                if isinstance(j_fast, dict) and not self._has_api_error(j_fast):
                    fast_url = _extract_url(j_fast)
                    if fast_url:
                        return fast_url
            except Exception as exc_fast:
                logger.debug("cloud189 >950MB 直走 getFileInfo 失败，回退常规换链 fid=%s err=%s", fid, exc_fast)

        url = f"{self.HOST_URL}/api/open/file/getFileDownloadUrl.action"
        primary_err: Exception | None = None
        try:
            j = self._request_json(
                "GET",
                url,
                params={"fileId": fid, "noCache": str(time.time())},
                headers=headers,
                timeout=20,
            )
            if isinstance(j, dict) and not self._has_api_error(j):
                direct_url = _extract_url(j)
                if direct_url:
                    return direct_url
                primary_err = RuntimeError("下载地址为空")
            elif isinstance(j, dict):
                primary_err = RuntimeError(
                    str(
                        j.get("errorMsg")
                        or j.get("res_message")
                        or j.get("msg")
                        or j.get("message")
                        or f"获取下载地址失败(errorCode={j.get('errorCode')}, res_code={j.get('res_code')})"
                    )
                )
            else:
                primary_err = RuntimeError("获取下载地址失败")
        except Exception as exc:
            primary_err = exc

        # 天翼网页端 getFileDownloadUrl.action 对 >1GB 大文件固定返回 HTTP 400 FileTooLarge；
        # 实测 /api/open/file/getFileInfo.action 可直接返回大文件有效 fileDownloadUrl（纯 302 206 可播）。
        logger.info("cloud189 getFileDownloadUrl 失败，回退 getFileInfo.action fid=%s err=%s", fid, primary_err)
        info_url = f"{self.HOST_URL}/api/open/file/getFileInfo.action"
        try:
            j2 = self._request_json("GET", info_url, params={"fileId": fid, "noCache": str(time.time())}, headers=headers, timeout=20)
        except Exception as exc2:
            raise primary_err from exc2
        if not isinstance(j2, dict) or self._has_api_error(j2):
            raise primary_err
        fallback_url = _extract_url(j2)
        if not fallback_url:
            raise primary_err
        return fallback_url

    def resolve_download_by_path(self, file_path: str, user_agent: str = "") -> Dict[str, Any]:
        self._ensure_login()
        p_norm = re.sub(r"/{2,}", "/", f"/{file_path}".strip())
        if p_norm == "/":
            raise RuntimeError("路径不能为空")

        parts = [x for x in p_norm.split("/") if x]
        if not parts:
            raise RuntimeError("路径不能为空")

        parent_id = "0"
        current: Optional[Dict[str, Any]] = None
        for idx, name in enumerate(parts):
            listed = self.ls_dir(parent_id)
            raw_code = listed.get("code") if isinstance(listed, dict) else None
            if raw_code is None or str(raw_code).strip() != "0":
                raise RuntimeError(str((listed or {}).get("message") or "获取目录失败") if isinstance(listed, dict) else "获取目录失败")
            items = ((listed.get("data") or {}).get("list") or []) if isinstance(listed, dict) else []
            found = None
            target_seg = self._normalize_cloud189_name(name)
            for it in items:
                if self._normalize_cloud189_name(it.get("file_name")) == target_seg:
                    found = it
                    break
            if found is None:
                lower = target_seg.casefold()
                for it in items:
                    if self._normalize_cloud189_name(it.get("file_name")).casefold() == lower:
                        found = it
                        break
            if found is None:
                raise RuntimeError(f"路径不存在: {name}")
            current = found
            is_dir = bool(found.get("dir"))
            if idx < len(parts) - 1:
                if not is_dir:
                    raise RuntimeError(f"路径段是文件: {name}")
                parent_id = str(found.get("fid") or "")
                continue
            if is_dir:
                raise RuntimeError(f"目标是目录: {name}")

        if not current:
            raise RuntimeError("文件不存在")

        file_id = str(current.get("fid") or "")
        if not file_id:
            raise RuntimeError("fileId 缺失")

        file_size = int(current.get("size") or 0)
        direct_url = self.get_download_url_by_fid(file_id, user_agent=user_agent, file_size=file_size)
        return {
            "url": direct_url,
            "fid": file_id,
            "file_name": str(current.get("file_name") or ""),
            "size": file_size,
            "config": self.export_runtime_config(),
        }

    def list_families(self) -> List[Dict[str, Any]]:
        """v2.31.0 / v3.2.0: 走开放平台 getAccessTokenBySsKey + MD5 签名拉取天翼家庭云列表。"""
        from app.services.cloud189_upload import fetch_family_list

        self._ensure_login()
        return fetch_family_list(self)

    def _create_batch_task(self, task_type: str, task_infos: List[Dict[str, Any]], target_folder_id: str, share_id: str = "") -> str:
        tianyi.personal_only(self)
        self._ensure_login()
        url = f"{self.HOST_URL}/createBatchTask.action"
        data: Dict[str, Any] = {"type": task_type, "taskInfos": json.dumps(task_infos, ensure_ascii=False)}
        if target_folder_id:
            data["targetFolderId"] = str(target_folder_id)
        if share_id:
            data["shareId"] = str(share_id)
        resp = self._request("POST", url, data=data, timeout=15)
        task_id = (resp.text or "").strip().strip('"').strip("'")
        try:
            j = json.loads(task_id)
        except Exception:
            j = None
        return tianyi.task_id(j if j is not None else task_id)

    def _check_batch_task(self, task_type: str, task_id: str) -> Dict[str, Any]:
        self._ensure_login()
        url = f"{self.HOST_URL}/checkBatchTask.action"
        j = self._request_json("POST", url, data={"type": task_type, "taskId": task_id}, timeout=15)
        if self._debug:
            logger.info(f"checkBatchTask resp: {j}")
        if not isinstance(j, dict):
            raise RuntimeError("查询任务失败")
        return j

    def _open_batch_create_task(self, task_type: str, task_infos: List[Dict[str, Any]], target_folder_id: str = "") -> str:
        tianyi.personal_only(self)
        self._ensure_login()
        url = f"{self.HOST_URL}/api/open/batch/createBatchTask.action"
        data: Dict[str, Any] = {"type": task_type, "taskInfos": json.dumps(task_infos, ensure_ascii=False)}
        if target_folder_id:
            data["targetFolderId"] = str(target_folder_id)
        resp = self._request("POST", url, data=data, timeout=15, raise_status=False)
        if self._debug:
            try:
                t = (resp.text or "").replace("\r", " ").replace("\n", " ").strip()
                logger.info(f"[cloud189] openBatchCreate: type={task_type} http={resp.status_code} body={t[:800]}")
            except Exception as exc:
                logger.debug("[cloud189] log openBatchCreate skipped: %s", exc)
        resp.raise_for_status()
        try:
            j = resp.json()
        except Exception:
            j = None
        return tianyi.task_id(j if j is not None else resp.text.strip())

    def _open_batch_check_task(self, task_type: str, task_id: str) -> Dict[str, Any]:
        self._ensure_login()
        url = f"{self.HOST_URL}/api/open/batch/checkBatchTask.action"
        resp = self._request("POST", url, data={"type": task_type, "taskId": task_id}, timeout=15, raise_status=False)
        if self._debug:
            try:
                t = (resp.text or "").replace("\r", " ").replace("\n", " ").strip()
                logger.info(f"[cloud189] openBatchCheck: type={task_type} taskId={task_id} http={resp.status_code} body={t[:800]}")
            except Exception as exc:
                logger.debug("[cloud189] log openBatchCheck skipped: %s", exc)
        resp.raise_for_status()
        j = resp.json()
        if not isinstance(j, dict):
            raise RuntimeError("查询任务失败")
        if int(j.get("res_code", 0) or 0) not in (0,):
            raise RuntimeError(str(j.get("res_message") or j.get("msg") or "查询任务失败"))
        return tianyi.check_task(j, task_id)

    def save_file(
        self,
        fid_list: List[str],
        fid_token_list: List[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: List[str] = None,
    ) -> Dict:
        try:
            tianyi.personal_only(self)
            self._ensure_login()
            if not fid_list:
                return {"code": 0, "message": "success", "data": {"task_id": ""}}
            access_code = ""
            st_share_id = ""
            st_share_mode = ""
            st_root_file_id = ""
            try:
                st = json.loads(stoken) if stoken and stoken.strip().startswith("{") else {}
                if isinstance(st, dict):
                    access_code = str(st.get("accessCode") or "")
                    st_share_id = str(st.get("shareId") or "")
                    st_share_mode = str(st.get("shareMode") or "")
                    st_root_file_id = str(st.get("rootFileId") or "")
            except Exception:
                access_code = ""
            if not access_code:
                access_code = (stoken or "").strip()

            share_id = ""
            share_mode = "3"
            root_file_id = ""
            if st_share_id:
                share_id = st_share_id
            if st_share_mode:
                share_mode = st_share_mode
            if st_root_file_id:
                root_file_id = st_root_file_id

            meta2 = None
            if not share_mode or not root_file_id:
                meta2 = self._get_share_info_by_code_v2(pwd_id)
                if meta2:
                    share_mode = str(meta2.get("shareMode") or share_mode or "3")
                    root_file_id = str(meta2.get("fileId") or root_file_id or "")
                    if not share_id:
                        share_id = str(meta2.get("shareId") or "")

            if share_mode == "1" and access_code and not share_id:
                checked = self._check_access_code(pwd_id, access_code)
                if checked:
                    share_id = checked
            if not share_id:
                html = self._fetch_share_page(pwd_id)
                meta = self._parse_share_page(html)
                share_id = meta.get("shareId") or ""
            if not share_id:
                return {"code": 1, "message": "解析分享失败", "data": {}}

            if root_file_id:
                try:
                    _ = self._list_share_dir_by_code_v2({"shareId": share_id, "shareMode": share_mode}, root_file_id, access_code)
                except Exception as e:
                    return {"code": 1, "message": str(e) or "解析分享失败", "data": {}}
            target = self._map_root_fid(to_pdir_fid)

            task_infos: List[Dict[str, Any]] = []
            for i, fid in enumerate(fid_list):
                token = (fid_token_list[i] if fid_token_list and i < len(fid_token_list) else "") or ""
                pid = "0"
                is_folder = 0
                name = ""
                if token:
                    try:
                        t = json.loads(token)
                        if isinstance(t, dict):
                            pid = str(t.get("pid", "0"))
                            is_folder = 1 if int(t.get("dir", 0) or 0) else 0
                            name = str(t.get("name") or "")
                    except Exception:
                        pid = "0"
                task_infos.append(
                    {
                        "fileId": str(fid),
                        "srcParentId": str(pid),
                        "fileName": name,
                        "isFolder": int(is_folder),
                    }
                )
            task_id = self._create_batch_task("SHARE_SAVE", task_infos, target, share_id=share_id)
            return {"code": 0, "message": "已提交转存任务", "data": {"task_id": tianyi.task_id(task_id)}}
        except Exception as e:
            return {"code": 1, "message": str(e), "data": {}}

    def query_task(self, task_id: str) -> Dict:
        try:
            self._ensure_login()
            task_id = tianyi.task_id(task_id)
            tries = 0
            last_status = None
            last_j: Any = None

            def _snip_obj(obj: Any, n: int = 600) -> str:
                try:
                    s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
                except Exception:
                    s = str(obj)
                s = (s or "").replace("\r", " ").replace("\n", " ").strip()
                return s[:n]

            while True:
                j = self._check_batch_task("SHARE_SAVE", task_id)
                if isinstance(j, dict) and (j.get("success") is False):
                    err = str(j.get("errorMsg") or j.get("error_msg") or j.get("res_message") or "任务失败")
                    code = str(j.get("errorCode") or j.get("error_code") or "").strip()
                    if code.lower() == "invalidargument" or "无法识别的任务" in err:
                        try:
                            j = self._open_batch_check_task("SHARE_SAVE", task_id)
                        except Exception:
                            raise RuntimeError(err)
                    else:
                        raise RuntimeError(err)
                tianyi.check_task(j, task_id)
                status = j.get("taskStatus")
                last_status = status
                last_j = j
                if self._debug and tries % 10 == 0:
                    try:
                        logger.info(f"[cloud189] checkBatchTask: taskId={task_id} try={tries} status={status} body={_snip_obj(j)}")
                    except Exception as exc:
                        logger.debug("[cloud189] log checkBatchTask skipped: %s", exc)
                if status in (4, "4"):
                    break
                if status in (5, "5", -1, "-1"):
                    raise RuntimeError(f"任务失败 status={status} detail={_snip_obj(j)}")
                tries += 1
                if tries > 200:
                    raise RuntimeError(f"任务超时 status={last_status} detail={_snip_obj(last_j)}")
                time.sleep(0.5)
            ids = j.get("successedFileIdList") or j.get("successedFileIdList".lower()) or []
            if not isinstance(ids, list):
                ids = []
            from ._parts_a1b.ownership import validate_receipt
            save_as_top_fids = validate_receipt(ids)
            failed_count, failed_ids = self._extract_batch_failures(j)
            if failed_count > 0 or failed_ids:
                if not save_as_top_fids:
                    self._raise_if_batch_failed(j, "转存")
                warn_parts = [f"failedCount={failed_count}"]
                if failed_ids:
                    warn_parts.append(f"failedFileIdList={failed_ids[:10]}")
                warn_msg = f"天翼批量转存部分失败（{'，'.join(warn_parts)}，成功 {len(save_as_top_fids)} 项）"
                logger.warning("[cloud189] SHARE_SAVE %s taskId=%s", warn_msg, task_id)
                return {
                    "code": 0,
                    "message": warn_msg,
                    "data": {
                        "save_as": {"save_as_top_fids": save_as_top_fids},
                        "failed_count": failed_count,
                        "failed_file_ids": failed_ids,
                        "partial_failure": True,
                    },
                }
            return {"code": 0, "message": "ok", "data": {"status": 2, "save_as": {"save_as_top_fids": save_as_top_fids}}}
        except Exception as e:
            return {"code": 1, "message": str(e), "data": {"save_as": {"save_as_top_fids": []}}}

    # ── v2.37.10: 天翼云盘官方原生回收站列表与定期清空（CLEAR_RECYCLE 批量任务） ──
    supports_recycle_clean: bool = True
    _parse_recycle_keep_days = staticmethod(tianyi.keep_days)

    @staticmethod
    def _parse_cloud189_recycle_ts(raw_time: Any) -> int:
        """将天翼回收站时间字符串（如 '2026-11-29 01:36:54'，东八区）解析为 UTC Unix 时间戳。"""
        return parse_remote_timestamp_s(raw_time)

    def recycle_list(self, page: int = 1, size: int = 50) -> List[Dict[str, Any]]:
        """列出天翼云盘官方原生回收站文件与目录（/api/open/file/listRecycleBinFiles.action）。"""
        tianyi.personal_only(self)
        self._ensure_login()
        p = max(1, int(page or 1))
        ps = max(1, min(int(size or 50), 100))
        url = f"{self.HOST_URL}/api/open/file/listRecycleBinFiles.action"
        resp = self._request(
            "GET",
            url,
            params={"pageNum": p, "pageSize": ps, "iconOption": 1, "family": "false"},
            timeout=15,
            raise_status=False,
        )
        resp.raise_for_status()
        payload = self._safe_json_dict(resp, context="cloud189 recycle")
        if not isinstance(payload, dict) or self._has_api_error(payload):
            msg = str((payload or {}).get("res_message") or (payload or {}).get("msg") or "获取天翼回收站列表失败")
            raise RuntimeError(msg)

        meta_cache: Dict[str, Dict[str, Any]] = getattr(self, "_recycle_item_meta", None) or {}
        out: List[Dict[str, Any]] = []
        folders, files = self._folder_and_file_lists(payload)
        for is_dir, raw_items in ((True, folders), (False, files)):
            for it in raw_items:
                if not isinstance(it, dict):
                    continue
                rid = str(it.get("id") or it.get("fileId") or "").strip()
                if not rid:
                    continue
                name = self._normalize_cloud189_name(it.get("name") or it.get("fileName") or "").strip()
                size_val = 0 if is_dir else int(it.get("size") or 0)
                dtime = self._parse_cloud189_recycle_ts(it.get("lastOpTime") or it.get("createDate"))
                meta_cache[rid] = {"fileId": rid, "fileName": name, "isFolder": 1 if is_dir else 0}
                out.append(
                    {
                        "record_id": rid,
                        "id": rid,
                        "fid": rid,
                        "file_name": name,
                        "size": size_val,
                        "is_dir": is_dir,
                        "dtime": dtime,
                        "last_op_time": str(it.get("lastOpTime") or it.get("createDate") or ""),
                        "path_str": str(it.get("pathStr") or ""),
                    }
                )
        self._recycle_item_meta = meta_cache
        return out

    def _run_clear_recycle_batch(self, task_infos: List[Dict[str, Any]]) -> int:
        """提交天翼原生回收站彻底删除批量任务（type=CLEAR_RECYCLE）并轮询完成。"""
        tianyi.personal_only(self)
        if not task_infos:
            return 0
        task_id = self._open_batch_create_task("CLEAR_RECYCLE", task_infos, "")
        max_tries = max(60, len(task_infos) * 2)
        for _ in range(max_tries):
            chk = self._open_batch_check_task("CLEAR_RECYCLE", task_id)
            status = chk.get("taskStatus")
            if status in (4, "4"):
                self._raise_if_batch_failed(chk, "CLEAR_RECYCLE")
                succeeded = chk.get("successedCount")
                try:
                    return int(succeeded) if succeeded is not None else len(task_infos)
                except (TypeError, ValueError) as exc:
                    logger.debug("cloud189 parse clear recycle count failed (%r): %s", succeeded, exc)
                    return len(task_infos)
            if status in (5, "5", -1, "-1"):
                msg = str(chk.get("taskErrorMsg") or chk.get("res_message") or chk.get("msg") or "清空天翼回收站失败")
                raise RuntimeError(msg)
            time.sleep(0.5)
        raise RuntimeError(f"清空天翼回收站批量任务超时（taskId={task_id}）")

    def recycle_clean(
        self,
        record_ids: Optional[List[str]] = None,
        *,
        password: str = "",
    ) -> Dict[str, Any]:
        """彻底清理天翼云盘官方原生回收站（record_ids=None 时全量清空，否则仅彻底清理指定 ID）。"""
        tianyi.personal_only(self)
        self._parse_recycle_keep_days(self.config.get("recycle_keep_days", 30))
        if record_ids is None and self.config.get("recycle_auto_clean_enabled"):
            raise ValueError("定时清理必须指定已过期的文件，已阻止全量清空")
        self._ensure_login()
        meta_cache: Dict[str, Dict[str, Any]] = dict(getattr(self, "_recycle_item_meta", None) or {})
        targets: List[Dict[str, Any]] = []

        if record_ids is None:
            # 全量清空：分页拉取原生回收站全部条目后按 50 条/批执行 CLEAR_RECYCLE
            seen_ids: set[str] = set()
            for page_no in range(1, 51):
                batch_items = self.recycle_list(page=page_no, size=100)
                if not batch_items:
                    break
                for it in batch_items:
                    rid = str(it.get("record_id") or "").strip()
                    if not rid or rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                    targets.append(
                        {
                            "fileId": rid,
                            "fileName": str(it.get("file_name") or ""),
                            "isFolder": 1 if it.get("is_dir") else 0,
                        }
                    )
                if len(batch_items) < 100:
                    break
        else:
            clean_ids = [str(x).strip() for x in record_ids if str(x).strip()]
            missing = [rid for rid in clean_ids if rid not in meta_cache]
            if missing:
                # 若调用方未先调 recycle_list，补拉前几页补齐 fileName/isFolder 元数据
                for page_no in range(1, 11):
                    page_items = self.recycle_list(page=page_no, size=100)
                    if not page_items:
                        break
                    meta_cache.update(getattr(self, "_recycle_item_meta", None) or {})
                    if all(rid in meta_cache for rid in clean_ids):
                        break
                    if len(page_items) < 100:
                        break
            for rid in clean_ids:
                meta = meta_cache.get(rid)
                if not meta or str(meta.get("fileId")) != rid:
                    raise ValueError("未能核实回收站中的目标，已停止清理")
                targets.append(dict(meta))

        if not targets:
            return {"code": 0, "message": "天翼原生回收站已为空", "data": {"cleaned": 0}}

        cleaned_total = 0
        for i in range(0, len(targets), 50):
            cleaned_total += self._run_clear_recycle_batch(targets[i : i + 50])
        return {"code": 0, "message": f"已彻底清理天翼原生回收站 {cleaned_total} 项", "data": {"cleaned": cleaned_total}}

    supports_create_share: bool = True

    def create_share(self, fids: List[str], *, expire_days: int = 1, password: str = "") -> Dict[str, Any]:
        tianyi.personal_only(self)
        from app.extensions.adapters.drive_share_ops import cloud189_create_share
        return cloud189_create_share(self, fids, expire_days=expire_days, password=password)

    def delete_share(self, share_id: str) -> Dict[str, Any]:
        tianyi.personal_only(self)
        from app.extensions.adapters.drive_share_ops import cloud189_delete_share
        return cloud189_delete_share(self, share_id)


# v2.37.10: 追加天翼原生回收站定期清空配置项（零数据库迁移，复用账号 config_json）
Cloud189Adapter.default_config.update(
    {
        "recycle_auto_clean_enabled": False,
        "recycle_keep_days": "30",
    }
)
Cloud189Adapter.config_fields.extend(
    [
        {
            "key": "recycle_auto_clean_enabled",
            "label": "定时自动清空原生回收站",
            "description": "默认关闭。开启后，每日定时清理任务（03:15）及手动「清理到期回收站」会在清理 /_回收 隔离区后，自动物理删除天翼官方回收站中超过保留天数的文件（清空后不可恢复；可在「网盘管理 → 文件/回收站 → 官方原生回收站」提前预览，面板删除保护区 /_回收 仍独立保留）。",
            "input_type": "switch",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "recycle_keep_days",
            "label": "原生回收站保留天数",
            "description": "只清理超过保留天数的条目，请填写 1 到 365 的整数，默认 30 天。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "30",
        },
    ]
)
