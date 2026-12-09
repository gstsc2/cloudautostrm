# -*- coding: utf-8 -*-
"""
夸克网盘适配器
适配现有 Quark 类到统一接口
"""
import sys
import os
import html
import logging
import hashlib
import re
import threading
import time
from typing import Dict, List, Tuple, Optional, Any

# 添加父目录到路径，以便导入 quark_auto_save
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter


logger = logging.getLogger(__name__)


class QuarkStreamingUnavailableError(RuntimeError):
    """夸克转码直链不可用且配置禁止降级原画下载时抛出。"""


class QuarkAdapter(BaseCloudDriveAdapter):
    """夸克网盘适配器"""

    DRIVE_TYPE = "quark"
    DRIVE_NAME = "夸克网盘"
    SIGN_IN_NOTE = "需手机 App Cookie 参数（kps/sign/vcode），网页扫码 Cookie 暂不支持签到"
    CONFIG_FORMAT = "raw"
    supports_move: bool = True
    # R2-149 / R2-151: 夸克删除进原生回收站，且支持面板内回收站列表与还原
    delete_semantics: str = "recycle"
    supports_recycle: bool = True
    default_config = {
        "cookie": "",
        "refresh_token": "",
        "device_id": "",
        "query_token": "",
        "lsdir_cache_path": "",
        "static_lsdir_cache_path": "",
        "strm_scan_path": "",
        "strm_output_subdir": "",
    }
    config_fields = [
        {
            "key": "cookie",
            "label": "Cookie",
            "description": "夸克网盘登录 Cookie 原文；如需移动端分享兼容，可一并带上 kps、sign、vcode。",
            "input_type": "textarea",
            "required": True,
            "secret": True,
            "placeholder": "__puus=...; kps=...; sign=...; vcode=...",
        },
        {
            "key": "refresh_token",
            "label": "TV 刷新令牌",
            "description": "夸克 TV 端 refresh_token；扫码成功后会自动回写，也可手动填写保存。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "refresh_token",
        },
        {
            "key": "device_id",
            "label": "TV 设备 ID",
            "description": "夸克 TV 登录签名所需 device_id；为空时发起扫码会自动生成。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "自动生成或手动填写",
        },
        {
            "key": "query_token",
            "label": "TV 查询令牌",
            "description": "夸克 TV 扫码轮询使用的 query_token；支持手动保存以续接未完成登录。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "query_token",
        },
        {
            "key": "lsdir_cache_path",
            "label": "缓存路径",
            "description": "lsdir 缓存刷新与网盘同步默认范围使用的根目录（网盘内路径）。",
            "input_type": "text",
            "required": True,
            "secret": False,
            "placeholder": "/",
        },
        {
            "key": "static_lsdir_cache_path",
            "label": "静态缓存路径",
            "description": "只做一次首扫并生成 lsdir 缓存的静态目录，适合完结类资源；仅在首次成功扫描或修改此配置后重扫，若位于缓存路径子树内会被普通扫描自动忽略。",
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
    BASE_URL = "https://drive-pc.quark.cn"
    BASE_URL_APP = "https://drive-m.quark.cn"
    USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
    # F-036: 夸克网页端扫码登录（自动获取网页 Cookie，支持环境变量覆盖以应对上游变更）
    WEB_QR_API_BASE = os.getenv("QUARK_WEB_QR_API_BASE", "https://uop.quark.cn/cas/ajax").rstrip("/")
    WEB_QR_URL_PREFIX = os.getenv("QUARK_WEB_QR_URL_PREFIX", "https://su.quark.cn/4_eMHBJ").strip()
    WEB_QR_CLIENT_ID = os.getenv("QUARK_WEB_QR_CLIENT_ID", "532").strip()
    WEB_QR_API_VERSION = os.getenv("QUARK_WEB_QR_API_VERSION", "1.2").strip()
    WEB_QR_UA = os.getenv(
        "QUARK_WEB_QR_UA",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    ).strip()
    WEB_QR_TTL = int(os.getenv("QUARK_WEB_QR_TTL", "300") or "300")
    TV_API_BASE_URL = "https://open-api-drive.quark.cn"
    TV_CODE_API_BASE_URL = "https://api.extscreen.com/quarkdrive"
    TV_CLIENT_ID = "d3194e61504e493eb6222857bccfed94"
    TV_SIGN_KEY = "kw2dvtd7p4t3pjl2d9ed9yc8yej8kw2d"
    TV_APP_VER = "1.8.2.2"
    TV_CHANNEL = "GENERAL"
    TV_USER_AGENT = "Mozilla/5.0 (Linux; U; Android 13; zh-cn; M2004J7AC Build/UKQ1.231108.001) AppleWebKit/533.1 (KHTML, like Gecko) Mobile Safari/533.1"
    TV_DEVICE_BRAND = "Xiaomi"
    TV_PLATFORM = "tv"
    TV_DEVICE_NAME = "M2004J7AC"
    TV_DEVICE_MODEL = "M2004J7AC"
    TV_BUILD_DEVICE = "M2004J7AC"
    TV_BUILD_PRODUCT = "M2004J7AC"
    TV_DEVICE_GPU = "Adreno (TM) 550"
    TV_ACTIVITY_RECT = "{}"
    # v2.20 Q2: 夸克业务错误码中文映射表
    QUARK_ERROR_CODE_MAP: Dict[int, str] = {
        410004: "文件已存在",
        410031: "分享已取消或过期",
        410048: "文件名含非法字符",
        31001: "空间不足",
        410013: "触发风控，请稍后重试",
        410001: "参数错误",
    }
    RETRYABLE_BUSINESS_CODES: set[int] = {410013}
    NON_RETRYABLE_BUSINESS_CODES: set[int] = {410031, 31001, 410048, 410001, 410004}
    TV_AUTH_ERROR_CODES: set[int] = {401, 40001, 40002, 40100, 410002}
    RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.5, 1.0, 2.0)

    def __init__(
        self,
        cookie: str = "",
        index: int = 0,
        config: dict | None = None,
        account_name: str = "",
        no_login: bool = False,
    ):
        super().__init__(cookie, index, config=config, no_login=no_login)
        self.account_name = str(account_name or "").strip()
        self._account_name = self.account_name
        self.cookie = str(self.config.get("cookie") or "").strip()
        self.mparam = self._match_mparam_form_cookie(self.cookie)
        self.refresh_token = str(self.config.get("refresh_token") or "").strip()
        self.access_token = str(self.config.get("access_token") or "").strip()
        self.device_id = self._normalize_device_id(self.config.get("device_id"))
        self.query_token = str(self.config.get("query_token") or "").strip()
        self._save_task_contexts: dict[str, dict[str, Any]] = {}
        self._tv_refresh_lock = threading.Lock()
        self.last_init_error: str | None = None
        import requests as _requests

        self._session = _requests.Session()
        self._apply_proxy_to_session(self._session)

    @staticmethod
    def _parse_int_code(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        text = str(value).strip()
        if not text:
            return None
        unsigned = text[1:] if text[0] in ("+", "-") else text
        return int(text) if unsigned.isdigit() else None

    @classmethod
    def _clean_message(cls, payload: dict[str, Any] | None, default: str, *, origin_name: str = "") -> str:
        body = payload or {}
        raw_msg = ""
        for key in ("message", "msg", "error_info", "error", "status_text"):
            value = str(body.get(key) or "").strip()
            if value:
                raw_msg = value
                break
        if not raw_msg:
            data = body.get("data")
            if isinstance(data, dict):
                for key in ("message", "msg", "error_info", "error"):
                    value = str(data.get(key) or "").strip()
                    if value:
                        raw_msg = value
                        break

        code_int = cls._parse_int_code(body.get("code"))
        if code_int is not None and code_int != 0:
            mapped = cls.QUARK_ERROR_CODE_MAP.get(code_int)
            if mapped:
                if code_int == 410048:
                    fname = str(origin_name or body.get("file_name") or "").strip()
                    if fname and fname not in mapped:
                        return f"{mapped}（{fname}）"
                return mapped
            base_msg = raw_msg or default or "夸克接口返回错误"
            code_tag = f"quark_code={code_int}"
            if code_tag not in base_msg:
                return f"{base_msg} ({code_tag})"
            return base_msg
        return raw_msg or default

    @classmethod
    def _translate_response_dict(cls, payload: Any, *, origin_name: str = "") -> Any:
        if not isinstance(payload, dict):
            return payload
        code_int = cls._parse_int_code(payload.get("code"))
        if code_int is not None and code_int != 0:
            if "raw_message" not in payload and payload.get("message"):
                payload["raw_message"] = str(payload.get("message") or "")
            payload["message"] = cls._clean_message(
                payload,
                str(payload.get("message") or "夸克请求失败"),
                origin_name=origin_name,
            )
        return payload

    @staticmethod
    def _extract_risk_file_names(payload: Any) -> list[str]:
        """v2.20 Q5: 兼容提取夸克响应中的 risk_file_name（字符串或列表）。"""
        names: list[str] = []

        def _collect(val: Any) -> None:
            if not val:
                return
            if isinstance(val, str):
                for seg in val.replace("\r", "\n").replace(",", "\n").split("\n"):
                    s = seg.strip()
                    if s and s not in names:
                        names.append(s)
            elif isinstance(val, (list, tuple, set)):
                for item in val:
                    _collect(item)

        if isinstance(payload, dict):
            _collect(payload.get("risk_file_name"))
            data = payload.get("data")
            if isinstance(data, dict):
                _collect(data.get("risk_file_name"))
                raw_list = data.get("list")
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if isinstance(item, dict):
                            _collect(item.get("risk_file_name"))
        return names

    @staticmethod
    def _format_timeout_log(timeout_val: float) -> str:
        val = float(timeout_val)
        return str(int(val)) if val.is_integer() else f"{val:g}"

    def _get_http_timeout(self, *, long_op: bool = False) -> float:
        """v2.20 Q4: 按操作类型读取 QUARK_HTTP_TIMEOUT_LS (30s) / QUARK_HTTP_TIMEOUT (15s)。"""
        from app.core.settings import settings

        env_key = "QUARK_HTTP_TIMEOUT_LS" if long_op else "QUARK_HTTP_TIMEOUT"
        raw_env = os.getenv(env_key)
        if raw_env is not None and str(raw_env).strip():
            try:
                return max(0.5, float(str(raw_env).strip()))
            except ValueError as exc:
                logger.warning("[quark] 忽略非法超时环境变量 %s=%r (%s)", env_key, raw_env, exc)
        default_val = getattr(settings, "quark_http_timeout_ls", 30.0) if long_op else getattr(settings, "quark_http_timeout", 15.0)
        try:
            return max(0.5, float(default_val))
        except (TypeError, ValueError):
            return 30.0 if long_op else 15.0

    @staticmethod
    def _normalize_device_id(value: Any) -> str:
        return str(value or "").strip()

    @classmethod
    def _ensure_tv_device_id(cls, config: dict[str, Any] | None) -> str:
        device_id = cls._normalize_device_id((config or {}).get("device_id"))
        if device_id:
            return device_id
        raw = f"{time.time_ns()}:{cls.DRIVE_TYPE}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    @classmethod
    def _tv_req_sign(cls, method: str, pathname: str, device_id: str) -> tuple[str, str, str]:
        timestamp = str(int(time.time() * 1000))
        req_id = hashlib.md5(f"{device_id}{timestamp}".encode("utf-8")).hexdigest()
        token_raw = f"{method.upper()}&{pathname}&{timestamp}&{cls.TV_SIGN_KEY}"
        token = hashlib.sha256(token_raw.encode("utf-8")).hexdigest()
        return timestamp, token, req_id

    @classmethod
    def _tv_base_query(cls, *, device_id: str, access_token: str = "") -> dict[str, str]:
        return {
            "req_id": hashlib.md5(f"{device_id}{int(time.time() * 1000)}".encode("utf-8")).hexdigest(),
            "access_token": access_token,
            "app_ver": cls.TV_APP_VER,
            "device_id": device_id,
            "device_brand": cls.TV_DEVICE_BRAND,
            "platform": cls.TV_PLATFORM,
            "device_name": cls.TV_DEVICE_NAME,
            "device_model": cls.TV_DEVICE_MODEL,
            "build_device": cls.TV_BUILD_DEVICE,
            "build_product": cls.TV_BUILD_PRODUCT,
            "device_gpu": cls.TV_DEVICE_GPU,
            "activity_rect": cls.TV_ACTIVITY_RECT,
            "channel": cls.TV_CHANNEL,
        }

    @classmethod
    def _tv_api_request(
        cls,
        method: str,
        pathname: str,
        *,
        device_id: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        access_token: str = "",
        session: Any = None,
    ) -> dict[str, Any]:
        import requests

        tm, token, req_id = cls._tv_req_sign(method, pathname, device_id)
        query = cls._tv_base_query(device_id=device_id, access_token=access_token)
        query["req_id"] = req_id
        if params:
            for key, value in params.items():
                if value is None:
                    continue
                query[key] = value
        headers = {
            "Accept": "application/json, text/plain, */*",
            "User-Agent": cls.TV_USER_AGENT,
            "x-pan-tm": tm,
            "x-pan-token": token,
            "x-pan-client-id": cls.TV_CLIENT_ID,
        }
        requester = session.request if session is not None else requests.request
        response = requester(
            method.upper(),
            f"{cls.TV_API_BASE_URL}{pathname}",
            headers=headers,
            params=query,
            json=json_body,
            timeout=30,
        )
        payload: Any = None
        try:
            payload = response.json()
        except ValueError as json_exc:
            logger.debug("[quark-tv] 非 JSON 响应 (HTTP %s): %s", response.status_code, json_exc)
        if isinstance(payload, dict):
            errno = payload.get("errno")
            error_info = str(payload.get("error_info") or "").strip()
            status = payload.get("status")
            if isinstance(errno, int) and errno != 0:
                msg = error_info or cls._clean_message(payload, "TV 登录接口返回错误")
                raise RuntimeError(f"[errno={errno}] {msg}")
            if isinstance(status, int) and status >= 400:
                msg = error_info or cls._clean_message(payload, "TV 登录接口请求失败")
                raise RuntimeError(f"[status={status}] {msg}")
            if response.status_code >= 400:
                msg = error_info or cls._clean_message(payload, f"TV 登录接口返回 HTTP {response.status_code}")
                raise RuntimeError(f"[HTTP {response.status_code}] {msg}")
            return payload
        response.raise_for_status()
        raise RuntimeError("TV 登录接口响应格式错误")

    @classmethod
    def _tv_exchange_token(
        cls,
        *,
        device_id: str,
        value: str,
        is_refresh: bool,
        session: Any = None,
    ) -> dict[str, Any]:
        import requests

        pathname = "/token"
        _, _, req_id = cls._tv_req_sign("POST", pathname, device_id)
        body = cls._tv_base_query(device_id=device_id)
        body["req_id"] = req_id
        if is_refresh:
            body["refresh_token"] = value
        else:
            body["code"] = value
        post_fn = session.post if session is not None else requests.post
        response = post_fn(
            f"{cls.TV_CODE_API_BASE_URL}{pathname}",
            json=body,
            timeout=30,
            headers={"Content-Type": "application/json", "User-Agent": cls.TV_USER_AGENT},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("TV 换取令牌响应格式错误")
        if int(payload.get("code") or 0) != 200:
            raise RuntimeError(cls._clean_message(payload, "TV 换取令牌失败"))
        data = payload.get("data")
        if not isinstance(data, dict):
            raise RuntimeError("TV 换取令牌缺少 data")
        refresh_token = str(data.get("refresh_token") or "").strip()
        if not refresh_token:
            raise RuntimeError("TV 换取令牌失败：refresh_token 为空")
        return data

    @classmethod
    def _assemble_web_cookie_string(cls, cookie_jar: Any) -> str:
        """从 requests CookieJar 组装去重后的网页 Cookie 字符串（优先保留核心认证字段）。"""
        merged: dict[str, str] = {}
        for item in cookie_jar:
            name = str(getattr(item, "name", "") or "").strip()
            value = str(getattr(item, "value", "") or "").strip()
            if name and value:
                merged[name] = value
        priority_keys = ("__puus", "__pus", "b-user-id", "__uid", "__kp", "__kps", "__ktd")
        ordered: list[str] = []
        seen: set[str] = set()
        for key in priority_keys:
            if key in merged:
                ordered.append(f"{key}={merged[key]}")
                seen.add(key)
        for key, value in merged.items():
            if key not in seen:
                ordered.append(f"{key}={value}")
        return "; ".join(ordered)

    @classmethod
    def _exchange_web_service_ticket(cls, service_ticket: str, initial_cookies: dict[str, str] | None = None) -> str:
        """用夸克网页扫码确认后的 service_ticket 换取完整网页 Cookie（含 __pus / __puus）。"""
        import requests

        session = requests.Session()
        if initial_cookies:
            for k, v in initial_cookies.items():
                if k and v:
                    session.cookies.set(str(k), str(v))
        headers = {
            "User-Agent": cls.WEB_QR_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://pan.quark.cn/",
            "Origin": "https://pan.quark.cn",
        }
        # 1) pan.quark.cn/account/info 核销 service_ticket，下发 __pus 等主站 Cookie
        resp_info = session.get(
            "https://pan.quark.cn/account/info",
            params={"st": service_ticket, "lw": "scan"},
            headers=headers,
            timeout=20,
        )
        resp_info.raise_for_status()

        # 2) 访问 drive-pc.quark.cn 接口触发下发 __puus（核心网盘 API 认证 Cookie）
        for url, params in (
            (f"{cls.BASE_URL}/1/clouddrive/config", {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}),
            (f"{cls.BASE_URL}/1/clouddrive/file/sort", {"pr": "ucpro", "fr": "pc", "pdir_fid": "0", "_page": "1", "_size": "1"}),
        ):
            try:
                session.get(url, params=params, headers=headers, timeout=15)
            except Exception as exc:
                logger.warning("[quark-web-qr] 预热 drive-pc Cookie 失败 %s: %s", url, exc)
            if any(getattr(c, "name", "") == "__puus" for c in session.cookies):
                break

        return cls._assemble_web_cookie_string(session.cookies)

    @classmethod
    def start_qrcode_auth(
        cls,
        config: dict[str, Any] | None = None,
        *,
        client_type: str | None = None,
    ) -> dict[str, Any]:
        """F-036: 发起夸克网页端扫码登录（扫码确认后自动获取网页 Cookie，无需手动 F12）。"""
        import uuid
        from urllib.parse import quote
        import requests
        from app.utils.qrcode_svg import render_qrcode_data_uri

        _ = (config, client_type)
        request_id = str(uuid.uuid4())
        session = requests.Session()
        try:
            resp = session.get(
                f"{cls.WEB_QR_API_BASE}/getTokenForQrcodeLogin",
                params={
                    "client_id": cls.WEB_QR_CLIENT_ID,
                    "v": cls.WEB_QR_API_VERSION,
                    "request_id": request_id,
                },
                headers={
                    "User-Agent": cls.WEB_QR_UA,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://pan.quark.cn/",
                },
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.warning("[quark-web-qr] 获取二维码 token 失败: %s", exc)
            return {
                "success": False,
                "message": f"获取夸克网页扫码二维码失败：{exc}（可重试或改用下方手动粘贴浏览器 Cookie）",
            }

        if not isinstance(payload, dict) or int(payload.get("status") or 0) != 2000000:
            reason = cls._clean_message(payload if isinstance(payload, dict) else None, "夸克扫码接口返回异常")
            return {
                "success": False,
                "message": f"获取夸克网页扫码二维码失败：{reason}（可重试或改用下方手动粘贴浏览器 Cookie）",
            }

        members = ((payload.get("data") or {}).get("members") or {}) if isinstance(payload.get("data"), dict) else {}
        token = str(members.get("token") or "").strip()
        if not token:
            return {
                "success": False,
                "message": "夸克扫码接口未返回 token，请重试或手动粘贴浏览器 Cookie",
            }

        qr_url = (
            f"{cls.WEB_QR_URL_PREFIX}?token={quote(token, safe='')}"
            f"&client_id={quote(cls.WEB_QR_CLIENT_ID, safe='')}"
            "&ssb=weblogin&uc_param_str="
            "&uc_biz_str=S%3Acustom%7COPT%3ASAREA%400%7COPT%3AIMMERSIVE%401%7COPT%3ABACK_BTN_STYLE%400"
        )
        qr_image = render_qrcode_data_uri(qr_url)
        now_ts = time.time()
        ttl = max(60, int(cls.WEB_QR_TTL or 300))
        return {
            "success": True,
            "data": {
                "status": "NEW",
                "message": "请使用手机夸克 App 扫描二维码（确认后自动获取网页 Cookie）",
                "qrcode_url": qr_image,
                "qrcode_image": qr_image,
                "qrcode_text": qr_url,
                "auth_mode": "web",
                "expires_in": ttl,
                "expires_at": int(now_ts + ttl),
                "_session_meta": {
                    "token": token,
                    "request_id": request_id,
                    "created_at": now_ts,
                    "cookies": session.cookies.get_dict(),
                },
            },
        }

    @classmethod
    def poll_qrcode_auth(cls, session_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        """F-036: 轮询夸克网页扫码状态，确认后换取 service_ticket 并自动组装网页 Cookie。"""
        import requests

        meta = dict(session_meta or {})
        token = str(meta.get("token") or "").strip()
        request_id = str(meta.get("request_id") or "").strip()
        created_at = float(meta.get("created_at") or 0)
        if not token or not request_id:
            return {"success": False, "message": "夸克网页扫码会话参数缺失，请重新生成二维码"}
        if created_at and (time.time() - created_at) > max(60, int(cls.WEB_QR_TTL or 300)):
            return {
                "success": True,
                "data": {"status": "EXPIRED", "message": "二维码已过期，请点击刷新二维码重试"},
            }

        try:
            resp = requests.get(
                f"{cls.WEB_QR_API_BASE}/getServiceTicketByQrcodeToken",
                params={
                    "client_id": cls.WEB_QR_CLIENT_ID,
                    "v": cls.WEB_QR_API_VERSION,
                    "token": token,
                    "request_id": request_id,
                },
                headers={
                    "User-Agent": cls.WEB_QR_UA,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": "https://pan.quark.cn/",
                },
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
        except requests.Timeout:
            return {
                "success": True,
                "data": {"status": "WAITING", "message": "等待手机夸克 App 扫码并确认"},
            }
        except Exception as exc:
            logger.warning("[quark-web-qr] 轮询扫码状态失败: %s", exc)
            return {
                "success": False,
                "message": f"查询夸克扫码状态失败：{exc}（可重试或改用手动粘贴 Cookie）",
            }

        if not isinstance(payload, dict):
            return {"success": False, "message": "夸克扫码状态响应格式异常，请重试"}

        status_code = int(payload.get("status") or 0)
        if status_code == 50004001:
            return {
                "success": True,
                "data": {"status": "WAITING", "message": "等待手机夸克 App 扫码并确认"},
            }
        if status_code == 50004002:
            return {
                "success": True,
                "data": {"status": "EXPIRED", "message": "二维码已过期，请点击刷新二维码重试"},
            }
        if status_code != 2000000:
            msg = cls._clean_message(payload, f"夸克扫码状态异常（status={status_code}）")
            lowered = msg.lower()
            if "expire" in lowered or "过期" in msg:
                return {"success": True, "data": {"status": "EXPIRED", "message": "二维码已过期，请重新生成"}}
            if "cancel" in lowered or "取消" in msg:
                return {"success": True, "data": {"status": "CANCELED", "message": "已在手机端取消登录"}}
            return {"success": False, "message": f"夸克扫码失败：{msg}"}

        members = ((payload.get("data") or {}).get("members") or {}) if isinstance(payload.get("data"), dict) else {}
        service_ticket = str(members.get("service_ticket") or "").strip()
        if not service_ticket:
            return {"success": False, "message": "扫码已确认但未返回 service_ticket，请刷新二维码重试"}

        try:
            initial_cookies = meta.get("cookies") if isinstance(meta.get("cookies"), dict) else None
            cookie_str = cls._exchange_web_service_ticket(service_ticket, initial_cookies=initial_cookies)
        except Exception as exc:
            logger.warning("[quark-web-qr] service_ticket 换取 Cookie 失败: %s", exc)
            return {
                "success": False,
                "message": f"扫码已确认但换取网页 Cookie 失败：{exc}（请重试或手动粘贴浏览器 Cookie）",
            }

        if "__puus=" not in cookie_str and "__pus=" not in cookie_str:
            return {
                "success": False,
                "message": "扫码确认后未获取到核心网页 Cookie（缺少 __puus/__pus），请重试或手动粘贴浏览器 Cookie",
            }

        return {
            "success": True,
            "data": {
                "status": "CONFIRMED",
                "message": "已获取网页 Cookie，可直接用于容量查询、目录整理与 302/STRM",
                "cookie": cookie_str,
                "config_patch": {"cookie": cookie_str},
            },
        }

    @classmethod
    def start_tv_qrcode_auth(cls, config: dict[str, Any] | None = None) -> dict[str, Any]:
        runtime_config = cls.normalize_config(config)
        device_id = cls._ensure_tv_device_id(runtime_config)
        payload = cls._tv_api_request(
            "GET",
            "/oauth/authorize",
            device_id=device_id,
            params={
                "auth_type": "code",
                "client_id": cls.TV_CLIENT_ID,
                "scope": "netdisk",
                "qrcode": "1",
                "qr_width": "460",
                "qr_height": "460",
            },
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        qr_data = str(payload.get("qr_data") or data.get("qr_data") or data.get("qrData") or "").strip()
        query_token = str(payload.get("query_token") or data.get("query_token") or data.get("queryToken") or "").strip()
        if not qr_data or not query_token:
            return {"success": False, "message": cls._clean_message(payload, "生成夸克 TV 二维码失败")}
        image_src = qr_data if qr_data.startswith("data:image/") else f"data:image/jpeg;base64,{qr_data}"
        return {
            "success": True,
            "data": {
                "status": "NEW",
                "message": "等待扫码",
                "device_id": device_id,
                "query_token": query_token,
                "qrcode_url": image_src,
                "qrcode_image": image_src,
            },
        }

    @classmethod
    def poll_tv_qrcode_auth(cls, session_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        meta = dict(session_meta or {})
        device_id = cls._normalize_device_id(meta.get("device_id"))
        query_token = str(meta.get("query_token") or "").strip()
        if not device_id:
            return {"success": False, "message": "缺少 TV 设备 ID"}
        if not query_token:
            return {"success": False, "message": "缺少 TV 查询令牌"}
        try:
            payload = cls._tv_api_request(
                "GET",
                "/oauth/code",
                device_id=device_id,
                params={
                    "client_id": cls.TV_CLIENT_ID,
                    "scope": "netdisk",
                    "query_token": query_token,
                },
            )
        except Exception as exc:
            message = str(exc).strip() or "等待扫码确认"
            lowered = message.lower()
            status = "WAITING"
            if "expired" in lowered or "过期" in message:
                status = "EXPIRED"
                message = "二维码已过期，请重新生成"
            elif "cancel" in lowered or "取消" in message:
                status = "CANCELED"
                message = "已取消登录"
            elif "未确认" in message or "未扫码" in message or "用户未确认授权" in message:
                status = "WAITING"
                message = "等待扫码确认"
            return {
                "success": True,
                "data": {
                    "status": status,
                    "message": message,
                    "device_id": device_id,
                    "query_token": query_token,
                },
            }
        code_value = payload.get("code")
        if not isinstance(code_value, str):
            data = payload.get("data")
            code_value = str((data or {}).get("code") or "") if isinstance(data, dict) else ""
        code_value = code_value.strip()
        if not code_value:
            return {
                "success": True,
                "data": {
                    "status": "PENDING",
                    "message": cls._clean_message(payload, "等待扫码确认"),
                    "device_id": device_id,
                    "query_token": query_token,
                },
            }
        token_data = cls._tv_exchange_token(device_id=device_id, value=code_value, is_refresh=False)
        return {
            "success": True,
            "data": {
                "status": "CONFIRMED",
                "message": "TV 凭据已保存",
                "refresh_token": str(token_data.get("refresh_token") or "").strip(),
                "access_token": str(token_data.get("access_token") or "").strip(),
                "device_id": device_id,
                "query_token": query_token,
            },
        }

    def _match_mparam_form_cookie(self, cookie: str) -> Dict:
        """从 cookie 中提取移动端参数"""
        import re

        mparam = {}
        kps_match = re.search(r"(?<!\w)kps=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        sign_match = re.search(r"(?<!\w)sign=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        vcode_match = re.search(r"(?<!\w)vcode=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        if kps_match and sign_match and vcode_match:
            mparam = {
                "kps": kps_match.group(1).replace("%25", "%"),
                "sign": sign_match.group(1).replace("%25", "%"),
                "vcode": vcode_match.group(1).replace("%25", "%"),
            }
        return mparam
    def convert_bytes(self, b):
        '''
        将字节转换为 MB GB TB
        :param b: 字节数
        :return: 返回 MB GB TB
        '''
        units = ("B", "KB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")
        i = 0
        while b >= 1024 and i < len(units) - 1:
            b /= 1024
            i += 1
        return f"{b:.2f} {units[i]}"
    def _is_tv_auth_expired_response(self, response: Any, payload: Any) -> bool:
        """v2.20 Q6: 判断响应是否为 401 / TV 令牌过期系列错误。"""
        if getattr(response, "status_code", None) == 401:
            return True
        if isinstance(payload, dict):
            if self._parse_int_code(payload.get("status")) == 401:
                return True
            code_int = self._parse_int_code(payload.get("code"))
            if code_int in self.TV_AUTH_ERROR_CODES:
                return True
            if code_int == 31001:
                raw_msg = str(payload.get("raw_message") or payload.get("message") or "").lower()
                if any(kw in raw_msg for kw in ("login", "token", "unauth", "auth", "登录", "令牌")):
                    return True
        return False

    def _persist_tv_runtime_config(self) -> None:
        try:
            from app.extensions.runtime.adapter_credential_store import persist_adapter_runtime_config

            persist_adapter_runtime_config(
                self.DRIVE_TYPE,
                getattr(self, "account_name", None),
                self.export_runtime_config(),
            )
        except Exception as persist_exc:
            logger.debug("[quark-tv] 刷新 TV 令牌后落库跳过: %s", persist_exc)

    def _refresh_tv_token_once(self, *, expected_old_access_token: str | None = None) -> None:
        """v2.20 Q6 / P1-4 (M-27): 跨进程锁 + 实例锁双检安全刷新 TV access_token 并落库。"""
        from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

        lock = getattr(self, "_tv_refresh_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._tv_refresh_lock = lock
        with lock:
            cur_at = str(self.access_token or "").strip()
            if expected_old_access_token is not None and cur_at and cur_at != expected_old_access_token:
                # 已被其他并发线程抢先刷新成功，直接复用新 token 避免重复换票失效
                return
            with token_refresh_lock_context(self.DRIVE_TYPE, getattr(self, "account_name", None)) as latest_cfg:
                if isinstance(latest_cfg, dict):
                    db_at = str(latest_cfg.get("access_token") or "").strip()
                    db_rt = str(latest_cfg.get("refresh_token") or "").strip()
                    if expected_old_access_token is not None and db_at and db_at != expected_old_access_token:
                        self.access_token = db_at
                        if db_rt:
                            self.refresh_token = db_rt
                        return
                    if latest_cfg.get("__lock_timeout__"):
                        raise RuntimeError("TV 令牌刷新锁竞争超时，请稍后重试")
                if not self.refresh_token:
                    self.last_init_error = "TV 令牌已失效，请重新扫码"
                    raise RuntimeError(self.last_init_error)
                device_id = self.device_id or self._ensure_tv_device_id(self.config)
                try:
                    token_data = self._tv_exchange_token(
                        device_id=device_id,
                        value=self.refresh_token,
                        is_refresh=True,
                        session=getattr(self, "_session", None),
                    )
                except Exception as exc:
                    self.last_init_error = "TV 令牌已失效，请重新扫码"
                    raise RuntimeError(self.last_init_error) from exc
                new_at = str((token_data or {}).get("access_token") or "").strip()
                new_rt = str((token_data or {}).get("refresh_token") or "").strip()
                if new_at:
                    self.access_token = new_at
                if new_rt:
                    self.refresh_token = new_rt
                self.device_id = device_id
                self._persist_tv_runtime_config()

    def _send_request(self, method: str, url: str, *, long_op: bool = False, **kwargs):
        """发送 HTTP 请求（含 Q1 指数退避重试 / Q2 错误码翻译 / Q4 超时配置 / Q6 TV 401 自动续期）。"""
        import json as _json
        from urllib.parse import urlparse
        import requests

        timeout_override = kwargs.pop("timeout", None)
        if timeout_override is not None:
            try:
                timeout_val = max(0.5, float(timeout_override))
            except (TypeError, ValueError):
                timeout_val = self._get_http_timeout(long_op=long_op)
        else:
            timeout_val = self._get_http_timeout(long_op=long_op)
        timeout_str = self._format_timeout_log(timeout_val)
        req_path = urlparse(url).path or url

        base_headers = {
            "cookie": self.cookie,
            "content-type": "application/json",
            "user-agent": self.USER_AGENT,
        }
        if "headers" in kwargs:
            base_headers = dict(kwargs.pop("headers") or {})
        req_url = url
        req_kwargs = dict(kwargs)
        if "params" in req_kwargs and isinstance(req_kwargs["params"], dict):
            req_kwargs["params"] = dict(req_kwargs["params"])

        if self.mparam and "share" in req_url and self.BASE_URL in req_url:
            req_url = req_url.replace(self.BASE_URL, self.BASE_URL_APP)
            params_dict = dict(req_kwargs.get("params") or {})
            params_dict.update(
                {
                    "device_model": "M2011K2C",
                    "entry": "default_clouddrive",
                    "_t_group": "0%3A_s_vp%3A1",
                    "dmn": "Mi%2B11",
                    "fr": "android",
                    "pf": "3300",
                    "bi": "35937",
                    "ve": "7.4.5.680",
                    "ss": "411x875",
                    "mi": "M2011K2C",
                    "nt": "5",
                    "nw": "0",
                    "kt": "4",
                    "pr": "ucpro",
                    "sv": "release",
                    "dt": "phone",
                    "data_from": "ucapi",
                    "kps": self.mparam.get("kps"),
                    "sign": self.mparam.get("sign"),
                    "vcode": self.mparam.get("vcode"),
                    "app": "clouddrive",
                    "kkkk": "1",
                }
            )
            req_kwargs["params"] = params_dict
            base_headers.pop("cookie", None)

        max_retries = len(self.RETRY_BACKOFF_SECONDS)
        tv_refreshed = False

        def _should_retry_business_code(resp_obj: Any) -> bool:
            try:
                maybe_json = resp_obj.json()
            except Exception as parse_exc:
                logger.debug("[quark] 业务风控码检查跳过非 JSON 响应: %s", parse_exc)
                return False
            if not isinstance(maybe_json, dict):
                return False
            code_int = self._parse_int_code(maybe_json.get("code"))
            return bool(code_int in self.RETRYABLE_BUSINESS_CODES)

        while True:
            # P1-R2: 在构造请求头/参数与发起网络请求前快照本次发出的 access_token，
            # 防止并发 401 返回后读到其他线程刚写回的新 token 击穿双检导致重复消耗 refresh_token
            sent_access_token = str(self.access_token or "").strip()
            cur_headers = dict(base_headers)
            cur_kwargs = dict(req_kwargs)
            if "params" in cur_kwargs and isinstance(cur_kwargs["params"], dict):
                cur_kwargs["params"] = dict(cur_kwargs["params"])
                if sent_access_token and "access_token" in cur_kwargs["params"]:
                    cur_kwargs["params"]["access_token"] = sent_access_token
            if sent_access_token and "Authorization" in cur_headers:
                cur_headers["Authorization"] = f"Bearer {sent_access_token}"

            logger.info("[quark] %s %s timeout=%s", method.upper(), req_path, timeout_str)
            try:
                response = self._request_with_retry(
                    method,
                    req_url,
                    session=getattr(self, "_session", None),
                    attempts=max_retries + 1,
                    retry_on=(429, 500, 502, 503, 504),
                    backoff=tuple(self.RETRY_BACKOFF_SECONDS),
                    throttle=True,
                    should_retry_response=_should_retry_business_code,
                    raise_on_retry_exhausted=False,
                    headers=cur_headers,
                    timeout=timeout_val,
                    **cur_kwargs,
                )
            except requests.exceptions.RequestException as exc:
                logger.error(
                    "[quark] 请求在 %d 次退避后仍失败 method=%s path=%s timeout=%s err=%s: %s",
                    max_retries,
                    method.upper(),
                    req_path,
                    timeout_str,
                    type(exc).__name__,
                    exc,
                )
                raise

            parsed_json: dict[str, Any] | None = None
            try:
                maybe_json = response.json()
                if isinstance(maybe_json, dict):
                    parsed_json = maybe_json
            except Exception as parse_exc:
                logger.debug("[quark] 响应非 JSON path=%s status=%s err=%s", req_path, getattr(response, "status_code", None), parse_exc)

            is_tv_request = bool(
                ("Authorization" in cur_headers)
                or (isinstance(cur_kwargs.get("params"), dict) and "access_token" in cur_kwargs["params"])
                or (not str(self.cookie or "").strip())
            )
            # Q6 / P1-4 (M-27): 仅对 TV 凭据请求触发 401 自动续期并传入 expected_old_access_token，防止双凭据账号 Web 401 误刷 TV 令牌
            if is_tv_request and self._is_tv_auth_expired_response(response, parsed_json) and self._has_tv_credentials():
                if not tv_refreshed:
                    logger.warning("[quark] 命中 401/TV 令牌过期，尝试 refresh_token 自动续期并重放一次 path=%s", req_path)
                    self._refresh_tv_token_once(expected_old_access_token=sent_access_token)
                    tv_refreshed = True
                    continue
                self.last_init_error = "TV 令牌已失效，请重新扫码"
                raise RuntimeError(self.last_init_error)

            # Q2: 非 0 业务码按码表翻译并保留原 code
            if parsed_json is not None:
                code_int = self._parse_int_code(parsed_json.get("code"))
                if code_int is not None and code_int != 0:
                    before_msg = str(parsed_json.get("message") or "")
                    self._translate_response_dict(parsed_json)
                    if str(parsed_json.get("message") or "") != before_msg:
                        try:
                            response._content = _json.dumps(parsed_json, ensure_ascii=False).encode("utf-8")
                        except Exception as ser_exc:
                            logger.debug("[quark] 回写翻译后响应体失败 path=%s err=%s", req_path, ser_exc)

            return response

    def init(self) -> Any:
        """初始化账户（支持浏览器 Cookie，或在仅存 TV refresh_token 时验证 TV 令牌）。"""
        self.last_init_error = None
        if not str(self.cookie or "").strip() and self._has_tv_credentials():
            if not self.refresh_token:
                self.last_init_error = "缺少网页 Cookie 或有效 TV refresh_token，请使用「扫码登录」获取网页 Cookie"
                raise RuntimeError(self.last_init_error)
            try:
                self._refresh_tv_token_once()
            except Exception as exc:
                self.last_init_error = f"TV 令牌已失效或换取失败，请重新扫码获取网页 Cookie：{exc}"
                raise RuntimeError(self.last_init_error) from exc
            self.is_active = True
            self.nickname = f"{self.DRIVE_NAME}(TV)"
            return {"nickname": self.nickname, "tv_only": True}
        if not str(self.cookie or "").strip():
            self.last_init_error = "缺少夸克网页 Cookie，请点击「扫码登录」自动获取或手动粘贴浏览器 Cookie"
            return False
        account_info = self.get_account_info()
        if account_info:
            self.is_active = True
            self.nickname = account_info["nickname"]
            return account_info
        else:
            if not self.last_init_error:
                self.last_init_error = "夸克网页 Cookie 已失效或认证未通过，请重新扫码登录"
            return False

    def _has_tv_credentials(self) -> bool:
        return any((self.refresh_token, self.device_id, self.query_token))

    def get_account_info(self) -> Any:
        """获取账户信息"""
        url = "https://pan.quark.cn/account/info"
        querystring = {"fr": "pc", "platform": "pc"}
        try:
            raw_resp = self._send_request("GET", url, params=querystring)
        except Exception as exc:
            self.last_init_error = f"夸克账号校验请求失败（{type(exc).__name__}）：{exc}"
            return False
        try:
            response = raw_resp.json()
        except Exception as exc:
            self.last_init_error = f"夸克账号接口响应解析失败（HTTP {getattr(raw_resp, 'status_code', '?')}）：{exc}"
            return False
        if isinstance(response, dict) and response.get("data"):
            return response["data"]
        reason = self._clean_message(response if isinstance(response, dict) else None, "")
        status_code = getattr(raw_resp, "status_code", None)
        if status_code in (401, 403):
            self.last_init_error = f"夸克网页 Cookie 已失效（HTTP {status_code}），请重新扫码登录"
        elif reason:
            self.last_init_error = f"夸克账号校验失败：{reason}"
        else:
            self.last_init_error = "夸克网页 Cookie 无效或已过期，请重新扫码登录"
        return False

    def get_account_config(self) -> Dict[str, Any]:
        """获取夸克账户配置/容量信息"""
        if not str(self.cookie or "").strip() and self._has_tv_credentials():
            nickname = self.nickname or f"{self.DRIVE_NAME}(TV)"
            self.nickname = nickname
            return {
                "drive_type": self.DRIVE_TYPE,
                "drive_name": self.DRIVE_NAME,
                "nickname": nickname,
                "username": nickname,
                "used_space": None,
                "total_space": None,
                "member_type": "TV 扫码模式",
                "member_status": None,
                "capacity_supported": False,
                "capacity_reason": "当前为 TV 扫码凭据（无网页 Cookie），夸克接口不支持通过 TV 令牌查询空间容量与 302 直链；请点「编辑」粘贴浏览器 Cookie 后再探测。",
                "raw": {
                    "account_info": None,
                    "member_info": None,
                    "tv_only": True,
                },
            }

        account_info = self.get_account_info() or {}
        member_info = self._get_member_info()
        member_data = member_info.get("data") if isinstance(member_info, dict) else None

        nickname = (
            account_info.get("nickname")
            or account_info.get("nick_name")
            or self.nickname
            or f"夸克用户{self.index}"
        )
        if nickname:
            self.nickname = nickname

        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": nickname,
            "username": nickname,
            "used_space": member_data.get("use_capacity") if isinstance(member_data, dict) else None,
            "total_space": member_data.get("total_capacity") if isinstance(member_data, dict) else None,
            "member_type": member_data.get("member_type") if isinstance(member_data, dict) else None,
            "member_status": member_data.get("member_status") if isinstance(member_data, dict) else None,
            "capacity_supported": True,
            "capacity_reason": None,
            "raw": {
                "account_info": account_info or None,
                "member_info": member_data,
            },
        }

    def _get_member_info(self) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/1/clouddrive/member"
        querystring = {
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
            "fetch_subscribe": "true",
            "_ch": "home",
            "fetch_identity": "true",
        }
        response = self._send_request("GET", url, params=querystring).json()
        if response.get("code") == 0 and response.get("data"):
            return response
        return {}

    @staticmethod
    def _unescape_file_name(raw: Any) -> str:
        text = str(raw or "")
        if "&" in text:
            return html.unescape(text)
        return text

    @classmethod
    def _normalize_item_file_name(cls, item: Any) -> Any:
        if isinstance(item, dict):
            raw_name = item.get("file_name")
            if isinstance(raw_name, str) and "&" in raw_name:
                copied = dict(item)
                copied["file_name"] = html.unescape(raw_name)
                return copied
        return item

    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        """获取分享令牌"""
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/token"
        querystring = {"pr": "ucpro", "fr": "pc"}
        payload = {"pwd_id": pwd_id, "passcode": passcode}
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def get_detail(
        self,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        _fetch_share: int = 0,
        fetch_share_full_path: int = 0,
    ) -> Dict:
        """获取分享文件详情"""
        list_merge = []
        risk_names: list[str] = []
        page = 1
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/detail"
            querystring = {
                "pr": "ucpro",
                "fr": "pc",
                "pwd_id": pwd_id,
                "stoken": stoken,
                "pdir_fid": pdir_fid,
                "force": "0",
                "_page": page,
                "_size": "50",
                "_fetch_banner": "0",
                "_fetch_share": _fetch_share,
                "_fetch_total": "1",
                "_sort": "file_type:asc,updated_at:desc",
                "ver": "2",
                "fetch_share_full_path": fetch_share_full_path,
            }
            response = self._send_request("GET", url, params=querystring).json()
            if response["code"] != 0:
                return response
            for rname in self._extract_risk_file_names(response):
                if rname not in risk_names:
                    risk_names.append(rname)
            if response["data"]["list"]:
                list_merge += [self._normalize_item_file_name(it) for it in response["data"]["list"]]
                page += 1
            else:
                break
            if len(list_merge) >= response["metadata"]["_total"]:
                break
        response["data"]["list"] = list_merge
        response["data"]["risk_file_count"] = len(risk_names)
        if risk_names:
            response["data"]["risk_file_names"] = risk_names
        return response

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        """列出目录内容（Q4 使用 QUARK_HTTP_TIMEOUT_LS；Q5 解析 risk_file_name 并挂载 risk_file_count）。"""
        list_merge = []
        seen_fids: set[str] = set()
        risk_names: list[str] = []
        max_pages = 500
        page = 1
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/file/sort"
            querystring = {
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "pdir_fid": pdir_fid if pdir_fid else "0",
                "_page": page,
                "_size": "1000",
                "_fetch_total": "1",
                "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc",
                "_fetch_full_path": kwargs.get("fetch_full_path", 0),
                "fetch_all_file": 1,
                "fetch_risk_file_name": 1,
            }
            response = self._send_request("GET", url, params=querystring, long_op=True).json()
            if response.get("code") != 0:
                return response
            for rname in self._extract_risk_file_names(response):
                if rname not in risk_names:
                    risk_names.append(rname)
            data_obj = response.get("data")
            if not isinstance(data_obj, dict) or "list" not in data_obj or not isinstance(data_obj.get("list"), list):
                return {
                    "code": 1,
                    "protocol_drift": True,
                    "protocol_drift_reason": "missing_data_list",
                    "message": f"protocol_drift: 夸克网盘第 {page} 页响应缺少 data.list 列表字段",
                    "data": {"list": []},
                }
            batch = data_obj["list"]
            if not batch:
                break
            added_in_page = 0
            for item in batch:
                fid_key = str(item.get("fid") or "") if isinstance(item, dict) else ""
                if fid_key and fid_key in seen_fids:
                    continue
                if fid_key:
                    seen_fids.add(fid_key)
                list_merge.append(self._normalize_item_file_name(item))
                added_in_page += 1
                if max_items > 0 and len(list_merge) >= max_items:
                    break
            if max_items > 0 and len(list_merge) >= max_items:
                list_merge = list_merge[:max_items]
                break
            if added_in_page == 0:
                break
            raw_total = (response.get("metadata") or {}).get("_total")
            try:
                total = int(raw_total) if raw_total is not None else 0
            except (TypeError, ValueError):
                total = 0
            if total > 0 and len(list_merge) >= total:
                break
            if total <= 0 and len(batch) < 1000:
                break
            if page >= max_pages:
                return {
                    "code": 1,
                    "message": f"夸克网盘目录分页达到上限({max_pages}页)仍有余量，拒绝返回截断列表",
                    "data": {"list": []},
                }
            page += 1
        if not isinstance(response.get("data"), dict):
            response["data"] = {}
        response["data"]["list"] = list_merge
        response["data"]["risk_file_count"] = len(risk_names)
        if risk_names:
            response["data"]["risk_file_names"] = risk_names
        return response

    def save_file(
        self,
        fid_list: List[str],
        fid_token_list: List[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: List[str] | None = None,
    ) -> Dict:
        """转存文件"""
        import random
        from datetime import datetime

        before_items = self.snapshot_dest_dir_items(to_pdir_fid, max_items=1000) if file_names else {}
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/save"
        querystring = {
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
            "app": "clouddrive",
            "__dt": int(random.uniform(1, 5) * 60 * 1000),
            "__t": datetime.now().timestamp(),
        }
        payload = {
            "fid_list": fid_list,
            "fid_token_list": fid_token_list,
            "to_pdir_fid": to_pdir_fid,
            "pwd_id": pwd_id,
            "stoken": stoken,
            "pdir_fid": "0",
            "scene": "link",
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        data = response.get("data") if isinstance(response, dict) else {}
        task_id = str((data or {}).get("task_id") or response.get("task_id") or "").strip() if isinstance(response, dict) else ""
        if file_names and isinstance(response, dict) and response.get("status") in (200, "200", None):
            if task_id:
                self._save_task_contexts[task_id] = {
                    "pdir_fid": str(to_pdir_fid),
                    "file_names": [str(name or "") for name in file_names],
                    "before_items": before_items,
                }
            else:
                aligned = self.align_saved_fids_from_dir(
                    str(to_pdir_fid),
                    file_names,
                    before_items=before_items,
                    max_items=1000,
                    timeout_seconds=15,
                    interval_seconds=0.5,
                    accept_partial_best=True,
                )
                response_data = response.setdefault("data", {})
                response_data["task_id"] = f"quark_sync_{int(time.time() * 1000)}"
                response_data["save_as_top_fids"] = aligned
                response_data["_sync"] = True
        return response

    def query_task(self, task_id: str) -> Dict:
        """查询任务状态"""
        if str(task_id or "").strip().startswith("quark_sync_"):
            return {
                "status": 200,
                "code": 0,
                "data": {"status": 2, "task_title": "转存文件", "save_as": {"save_as_top_fids": []}},
                "message": "success",
            }
        import time
        import random
        from datetime import datetime

        retry_index = 0
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/task"
            querystring = {
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "task_id": task_id,
                "retry_index": retry_index,
                "__dt": int(random.uniform(1, 5) * 60 * 1000),
                "__t": datetime.now().timestamp(),
            }
            response = self._send_request("GET", url, params=querystring, long_op=True).json()
            if response["status"] != 200:
                logger.warning("查询任务状态失败：%s", response)
                return response
            if response["data"]["status"] == 2:
                ctx = self._save_task_contexts.pop(str(task_id), None)
                if ctx:
                    save_as = response["data"].get("save_as") or {}
                    existing = save_as.get("save_as_top_fids")
                    existing_fids = [str(x).strip() for x in existing] if isinstance(existing, list) else []
                    aligned = self.align_saved_fids_from_dir(
                        str(ctx.get("pdir_fid") or "0"),
                        ctx.get("file_names") or [],
                        before_items=ctx.get("before_items") or {},
                        max_items=1000,
                        timeout_seconds=15,
                        interval_seconds=0.5,
                        accept_partial_best=True,
                    )
                    if sum(1 for fid in aligned if fid) >= sum(1 for fid in existing_fids if fid):
                        save_as["save_as_top_fids"] = aligned
                        response["data"]["save_as"] = save_as
                logger.info("任务[%s]执行完成", response["data"].get("task_title"))
                break
            elif response["data"]["status"] in (-1, 3):
                logger.warning("夸克异步任务失败 task_id=%s resp=%s", task_id, response)
                break
            else:
                if retry_index == 0:
                    logger.debug("正在等待[%s]执行结果", response["data"].get("task_title"))
                retry_index += 1
                if retry_index >= 120:
                    logger.warning("夸克异步任务轮询超时 task_id=%s status=%s", task_id, response["data"].get("status"))
                    break
                time.sleep(0.500)
        return response

    def mkdir(self, dir_path: str) -> Dict:
        """创建目录"""
        url = f"{self.BASE_URL}/1/clouddrive/file"
        querystring = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        payload = {
            "pdir_fid": "0",
            "file_name": "",
            "dir_path": dir_path,
            "dir_init_lock": False,
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def rename(self, fid: str, file_name: str) -> Dict:
        """重命名文件"""
        url = f"{self.BASE_URL}/1/clouddrive/file/rename"
        querystring = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        payload = {"fid": fid, "file_name": file_name}
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        if isinstance(response, dict) and self._parse_int_code(response.get("code")) == 410048:
            response["message"] = self._clean_message(response, "文件名含非法字符", origin_name=file_name)
        return response

    def delete(self, filelist: List[str]) -> Dict:
        """删除文件"""
        url = f"{self.BASE_URL}/1/clouddrive/file/delete"
        querystring = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        payload = {"action_type": 2, "filelist": filelist, "exclude_fids": []}
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        """根据路径获取文件ID"""
        fids = []
        pending = list(file_paths or [])
        while pending:
            url = f"{self.BASE_URL}/1/clouddrive/file/info/path_list"
            querystring = {"pr": "ucpro", "fr": "pc"}
            batch = [self._unescape_file_name(p) for p in pending[:50]]
            payload = {"file_path": batch, "namespace": "0"}
            response = self._send_request(
                "POST", url, json=payload, params=querystring
            ).json()
            if response["code"] == 0:
                for entry in (response.get("data") or []):
                    if isinstance(entry, dict):
                        item = dict(entry)
                        if isinstance(item.get("file_path"), str) and "&" in item["file_path"]:
                            item["file_path"] = html.unescape(item["file_path"])
                        if isinstance(item.get("file_name"), str) and "&" in item["file_name"]:
                            item["file_name"] = html.unescape(item["file_name"])
                        fids.append(item)
                    else:
                        fids.append(entry)
                pending = pending[50:]
            else:
                logger.warning("获取目录ID：失败, %s", response.get("message"))
                break
        return fids

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """解析分享链接"""
        import re
        import urllib.parse

        # pwd_id
        match_id = re.search(r"/s/(\w+)", url)
        pwd_id = match_id.group(1) if match_id else None
        # passcode
        match_pwd = re.search(r"pwd=(\w+)", url)
        passcode = match_pwd.group(1) if match_pwd else ""

        pdir_fid: Any = 0

        # 优先解析 query 中的 fid，和前端/Telegram 侧保持一致
        match_query_fid = re.search(r"(?:\?|&)fid=([^&#]+)", url)
        if match_query_fid:
            query_fid = urllib.parse.unquote(str(match_query_fid.group(1) or "").strip())
            if query_fid and query_fid not in ("0", "root"):
                pdir_fid = query_fid

        # 其次解析 hash 路径中的子目录 fid
        if pdir_fid in (0, "0", "", None):
            match_hash_fid = re.search(r"#/list/share/([a-zA-Z0-9]{6,64})", url)
            if match_hash_fid:
                hash_fid = str(match_hash_fid.group(1) or "").strip()
                if hash_fid:
                    pdir_fid = hash_fid

        # path: fid-name
        paths = []
        matches = re.findall(r"/(\w{32})-?([^/]+)?", url)
        for match in matches:
            fid = match[0]
            name = urllib.parse.unquote(match[1]).replace("*101", "-")
            paths.append({"fid": fid, "name": name})
        if pdir_fid in (0, "0", "", None) and matches:
            pdir_fid = paths[-1]["fid"]
        return pwd_id, passcode, pdir_fid, paths

    # 以下为夸克特有方法，不在基类接口中

    def sign_in(self) -> Dict[str, Any]:
        if not (self.mparam.get("kps") and self.mparam.get("sign") and self.mparam.get("vcode")):
            return {
                "supported": True,
                "ok": False,
                "message": "夸克成长签到仅支持手机 App 参数（需在 Cookie 中包含 kps、sign、vcode）；网页扫码 Cookie 暂不支持签到，不影响浏览、转存和 302 播放",
            }
        growth_info = self.get_growth_info()
        if growth_info:
            if growth_info["cap_sign"]["sign_daily"]:
                tmp = (
                    f"签到日志: 今日已签到+{self.convert_bytes(growth_info['cap_sign']['sign_daily_reward'])}，"
                    f"连签进度({growth_info['cap_sign']['sign_progress']}/{growth_info['cap_sign']['sign_target']})"
                )
                return {"supported": True, "ok": True, "message": tmp}
            else:
                sign, sign_return = self.get_growth_sign()
                if sign:
                    tmp = (
                        f"执行签到: 今日签到+{self.convert_bytes(sign_return)}，"
                        f"连签进度({growth_info['cap_sign']['sign_progress'] + 1}/{growth_info['cap_sign']['sign_target']})"
                    )
                    return {"supported": True, "ok": bool(sign), "message": tmp}
                else:
                    return {"supported": True, "ok": bool(sign), "message": sign_return}
        else:
            return {"supported": True, "ok": False, "message": "获取成长信息失败（请检查手机 App kps/sign/vcode 参数是否过期）"}

    def get_growth_info(self) -> Any:
        """获取成长信息（签到用）"""
        url = f"{self.BASE_URL_APP}/1/clouddrive/capacity/growth/info"
        querystring = {
            "pr": "ucpro",
            "fr": "android",
            "kps": self.mparam.get("kps"),
            "sign": self.mparam.get("sign"),
            "vcode": self.mparam.get("vcode"),
        }
        response = self._send_request(
            "GET", url, params=querystring
        ).json()
        if response.get("data"):
            return response["data"]
        else:
            return False

    def get_growth_sign(self) -> Tuple[bool, Any]:
        """执行签到"""
        url = f"{self.BASE_URL_APP}/1/clouddrive/capacity/growth/sign"
        querystring = {
            "pr": "ucpro",
            "fr": "android",
            "kps": self.mparam.get("kps"),
            "sign": self.mparam.get("sign"),
            "vcode": self.mparam.get("vcode"),
        }
        payload = {
            "sign_cyclic": True,
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        logger.info("执行签到: %s", response)
        if response.get("data"):
            return True, response["data"]["sign_daily_reward"]
        else:
            return False, response["message"]

    def recycle_list(self, page: int = 1, size: int = 30) -> List:
        """获取回收站列表"""
        url = f"{self.BASE_URL}/1/clouddrive/file/recycle/list"
        querystring = {
            "_page": page,
            "_size": size,
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
        }
        response = self._send_request("GET", url, params=querystring).json()
        raw_items = ((response or {}).get("data") or {}).get("list") or []
        return [self._normalize_item_file_name(item) for item in raw_items]

    def recycle_restore(self, record_list: List[str]) -> Dict:
        """D-2: 从夸克回收站还原文件（真实端点为 /1/clouddrive/file/recycle/recover，返回异步 task_id 并短轮询等待完成）。"""
        import time

        url = f"{self.BASE_URL}/1/clouddrive/file/recycle/recover"
        querystring = {"uc_param_str": "", "fr": "pc", "pr": "ucpro"}
        payload = {
            "select_mode": 2,
            "record_list": list(record_list or []),
        }
        raw_resp = self._send_request("POST", url, json=payload, params=querystring)
        body = raw_resp.json()
        if not isinstance(body, dict):
            return {"status": getattr(raw_resp, "status_code", 500), "code": -1, "message": "夸克回收站还原响应异常"}
        if body.get("status") not in (None, 200, "200") or body.get("code") not in (None, 0, "0"):
            return body
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        task_id = str(data.get("task_id") or "").strip()
        finished = bool(data.get("finish"))
        if task_id and not finished:
            # 最多短轮询 10 秒，让绝大多数还原在请求返回前落定；若仍未完成则透出 pending + task_id
            deadline = time.monotonic() + 10.0
            retry_idx = 0
            while time.monotonic() < deadline:
                time.sleep(0.8)
                try:
                    t_resp = self._send_request(
                        "GET",
                        f"{self.BASE_URL}/1/clouddrive/task",
                        params={"pr": "ucpro", "fr": "pc", "uc_param_str": "", "task_id": task_id, "retry_index": retry_idx},
                    ).json()
                    retry_idx += 1
                    t_status = int(((t_resp or {}).get("data") or {}).get("status") or 0)
                    if t_status == 2:
                        finished = True
                        break
                    if t_status in (3, -1):
                        return {"status": 500, "code": t_status, "message": str((t_resp or {}).get("message") or "夸克回收站还原任务失败"), "task_id": task_id}
                except Exception as exc:
                    logger.debug("[Quark] recycle recover poll task_id=%s err=%s", task_id, exc)
                    break
            data["finish"] = finished
            data["pending"] = not finished
            body["data"] = data
        return body

    def recycle_remove(self, record_list: List) -> Dict:
        """清空回收站"""
        url = f"{self.BASE_URL}/1/clouddrive/file/recycle/remove"
        querystring = {"uc_param_str": "", "fr": "pc", "pr": "ucpro"}
        payload = {
            "select_mode": 2,
            "record_list": record_list,
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def unarchive(self, fid, to_pdir_fid):
        url = f"{self.BASE_URL}/1/clouddrive/archive/unarchive"
        querystring = {"uc_param_str": "", "fr": "pc", "pr": "ucpro"}
        payload = {
            "fid": fid,
            "to_pdir_fid": to_pdir_fid,
            "conflict_mode": 3,
            "suffix_type": 0,
            "pwd": "",
            "select_mode": 0,
        }
        response = self._send_request(
            "POST", url, json=payload, params=querystring
        ).json()
        return response

    def move_files(self, fids, to_pdir_fid):
        """v2.41.4: 分批提交夸克移动请求并轮询异步 task_id 完成，避免高负载下未落地即触发校验/改名。"""
        cleaned = [str(fid).strip() for fid in (fids or []) if str(fid).strip()]
        if not cleaned:
            return {"code": 0, "status": 200, "message": "无文件需要移动", "data": {}}
        url = f"{self.BASE_URL}/1/clouddrive/file/move"
        querystring = {"uc_param_str": "", "fr": "pc", "pr": "ucpro"}
        last_resp: Dict = {"code": 0, "status": 200, "message": "success", "data": {}}
        for idx in range(0, len(cleaned), 100):
            batch = cleaned[idx : idx + 100]
            payload = {
                "filelist": batch,
                "to_pdir_fid": to_pdir_fid,
                "exclude_fids": [],
                "action_type": 1,
            }
            response = self._send_request("POST", url, json=payload, params=querystring).json()
            last_resp = response if isinstance(response, dict) else {"code": 1, "message": "无效响应"}
            if last_resp.get("code") not in (0, None) or last_resp.get("status") not in (200, None):
                return last_resp
            data_obj = last_resp.get("data") if isinstance(last_resp.get("data"), dict) else {}
            task_id = str(data_obj.get("task_id") or "").strip()
            if task_id and not data_obj.get("finish"):
                qres = self.query_task(task_id)
                qdata = qres.get("data") if isinstance(qres, dict) and isinstance(qres.get("data"), dict) else {}
                if not isinstance(qres, dict) or qres.get("status") not in (200, None) or qres.get("code") not in (0, None):
                    return {"code": 1, "message": str((qres or {}).get("message") or "夸克移动异步任务失败"), "data": qres}
                if qdata.get("status") != 2:
                    msg = str(qdata.get("message") or qres.get("message") or f"夸克移动异步任务未完成(status={qdata.get('status')})")
                    return {"code": 1, "message": msg, "data": qres}
        return last_resp

    def download(self, fids: List[str]) -> Tuple[Dict, str]:
        """获取下载链接"""
        url = f"{self.BASE_URL}/1/clouddrive/file/download"
        querystring = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        payload = {"fids": fids}
        response = self._send_request("POST", url, json=payload, params=querystring)
        set_cookie = response.cookies.get_dict()
        cookie_str = "; ".join([f"{key}={value}" for key, value in set_cookie.items()])
        return response.json(), cookie_str

    def _merge_cookie_header(self, extra_cookie: str = "") -> str:
        jar: Dict[str, str] = {}
        for source in (str(self.cookie or ""), str(extra_cookie or "")):
            for part in source.split(";"):
                chunk = part.strip()
                if not chunk or "=" not in chunk:
                    continue
                k, v = chunk.split("=", 1)
                k = k.strip()
                if k:
                    jar[k] = v.strip()
        return "; ".join(f"{k}={v}" for k, v in jar.items())

    _QUARK_QUALITY_ALIASES: Dict[str, str] = {
        "4k": "4k",
        "2160p": "4k",
        "uhd": "4k",
        "super": "super",
        "2k": "super",
        "1080p": "super",
        "fhd": "super",
        "high": "high",
        "720p": "high",
        "hd": "high",
        "low": "low",
        "480p": "low",
        "360p": "low",
        "sd": "low",
    }
    _QUARK_QUALITY_FALLBACK: Dict[str, tuple[str, ...]] = {
        "4k": ("4k", "super", "high", "low"),
        "super": ("super", "high", "low", "4k"),
        "high": ("high", "low", "super", "4k"),
        "low": ("low", "high", "super", "4k"),
    }

    def _can_use_tv_download(self) -> bool:
        return bool(self.device_id and (self.refresh_token or self.access_token))

    def _ensure_tv_access_token(
        self,
        *,
        force_refresh: bool = False,
        failed_access_token: str | None = None,
    ) -> tuple[str, str]:
        device_id = str(self.device_id or "").strip()
        if not device_id:
            raise RuntimeError("夸克 TV API 缺少 device_id，请先为账号完成 TV 扫码登录")
        if force_refresh or not str(self.access_token or "").strip():
            if not str(self.refresh_token or "").strip():
                raise RuntimeError("夸克 TV API 缺少 refresh_token，请先为账号完成 TV 扫码登录")
            expected_old = failed_access_token if force_refresh else ""
            self._refresh_tv_token_once(expected_old_access_token=expected_old)
        if not str(self.access_token or "").strip():
            raise RuntimeError("夸克 TV access_token 获取失败")
        return device_id, str(self.access_token).strip()

    def _tv_file_api_with_refresh(self, *, method_param: str, fid: str) -> Dict[str, Any]:
        """调用夸克 TV OpenAPI `/file`（`method=download` 或 `method=streaming`），令牌过期自动续期重试一次。"""
        device_id, access_token = self._ensure_tv_access_token(force_refresh=False)
        tv_sess = getattr(self, "_session", None)
        try:
            return self._tv_api_request(
                "GET",
                "/file",
                device_id=device_id,
                access_token=access_token,
                params={"method": method_param, "fid": fid},
                session=tv_sess,
            )
        except Exception as first_exc:
            msg = str(first_exc).lower()
            is_auth_err = any(
                k in msg
                for k in (
                    "401",
                    "token",
                    "expired",
                    "auth",
                    "login",
                    "invalid",
                    "40001",
                    "40002",
                    "40100",
                    "410002",
                    "未登录",
                    "令牌",
                    "失效",
                    "过期",
                    "鉴权",
                )
            )
            if not is_auth_err or not str(self.refresh_token or "").strip():
                raise
            logger.info("[quark-tv] /file?method=%s 令牌疑似过期，自动续期重试: %s", method_param, first_exc)
            device_id, access_token = self._ensure_tv_access_token(
                force_refresh=True,
                failed_access_token=access_token,
            )
            return self._tv_api_request(
                "GET",
                "/file",
                device_id=device_id,
                access_token=access_token,
                params={"method": method_param, "fid": fid},
                session=tv_sess,
            )

    def tv_get_download_info(self, file_id: str) -> Dict[str, Any]:
        """通过夸克 TV OpenAPI (`GET /file?method=download&fid=...`) 获取高速无 Cookie 绑定真 302 直链。"""
        fid = str(file_id or "").strip()
        if not fid:
            raise RuntimeError("file_id 不能为空")
        payload = self._tv_file_api_with_refresh(method_param="download", fid=fid)
        data = payload.get("data")
        entry: Dict[str, Any] = {}
        if isinstance(data, dict):
            if isinstance(data.get("list"), list) and data["list"]:
                entry = data["list"][0] if isinstance(data["list"][0], dict) else {}
            else:
                entry = data
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            entry = data[0]
        else:
            entry = payload if isinstance(payload, dict) else {}
        dl_url = str(entry.get("download_url") or entry.get("url") or payload.get("download_url") or "").strip()
        if not dl_url:
            raise RuntimeError(f"夸克 TV API 未返回有效 download_url（fid={fid}）")
        return {
            "fid": fid,
            "url": dl_url,
            "file_name": self._unescape_file_name(entry.get("file_name") or entry.get("name") or ""),
            "size": int(entry.get("size") or 0),
            "headers": {},
            "mode": "redirect",
            "api_source": "tv",
        }

    @classmethod
    def _normalize_quark_quality(cls, raw: str | None) -> str:
        text = str(raw or "").strip().lower()
        return cls._QUARK_QUALITY_ALIASES.get(text, "")

    def tv_get_streaming_info(self, file_id: str, quality: str = "super") -> Dict[str, Any]:
        """通过夸克 TV OpenAPI (`GET /file?method=streaming&fid=...`) 获取多码率 4K/MP4 或 HLS(m3u8) 真 302 直链。"""
        fid = str(file_id or "").strip()
        if not fid:
            raise RuntimeError("file_id 不能为空")
        want_q = self._normalize_quark_quality(quality) or "super"
        payload = self._tv_file_api_with_refresh(method_param="streaming", fid=fid)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload

        candidates: Dict[str, Dict[str, Any]] = {}
        raw_videos = []
        if isinstance(data, dict):
            for key in ("video_info", "video_list", "streams", "list"):
                val = data.get(key)
                if isinstance(val, list) and val:
                    raw_videos = val
                    break
        for item in raw_videos:
            if not isinstance(item, dict):
                continue
            vinfo = item.get("video_info") if isinstance(item.get("video_info"), dict) else item
            stream_url = str(vinfo.get("url") or item.get("url") or "").strip()
            if not stream_url:
                continue
            raw_res = str(
                item.get("resolution")
                or item.get("resolution_name")
                or item.get("quality")
                or vinfo.get("resolution")
                or ""
            ).strip().lower()
            canon = self._normalize_quark_quality(raw_res)
            if not canon:
                width = int(vinfo.get("width") or item.get("width") or 0)
                if width >= 2560:
                    canon = "4k"
                elif width >= 1200:
                    canon = "super"
                elif width >= 800:
                    canon = "high"
                else:
                    canon = "low"
            if canon not in candidates:
                candidates[canon] = {
                    "url": stream_url,
                    "quality": canon,
                    "format": str(vinfo.get("format") or item.get("format") or ("m3u8" if ".m3u8" in stream_url.lower() else "mp4")).lower(),
                    "size": int(vinfo.get("size") or item.get("size") or 0),
                    "bitrate": int(vinfo.get("bitrate") or item.get("bitrate") or 0),
                }

        if not candidates:
            raise RuntimeError(f"夸克 TV streaming 接口未返回可用转码/直连流（fid={fid}）")

        chosen: Dict[str, Any] | None = None
        for q_try in self._QUARK_QUALITY_FALLBACK.get(want_q, ("super", "high", "low", "4k")):
            if q_try in candidates:
                chosen = candidates[q_try]
                break
        if chosen is None:
            chosen = next(iter(candidates.values()))

        return {
            "fid": fid,
            "url": chosen["url"],
            "file_name": self._unescape_file_name((data or {}).get("file_name") or ""),
            "size": int(chosen.get("size") or 0),
            "headers": {},
            "mode": "redirect",
            "api_source": "tv_streaming",
            "quality": chosen["quality"],
            "format": chosen["format"],
            "available_qualities": list(candidates.keys()),
        }

    def get_download_info_by_fid(
        self,
        file_id: str,
        user_agent: str = "",
        *,
        download_api: str = "",
        quality: str = "",
        allow_raw_fallback: bool = True,
    ) -> Dict[str, Any]:
        """获取夸克下载直链：支持 TV API (`method=download` 高速真 302 / `method=streaming` 多码率) 与网页 PC API 回退。"""
        fid = str(file_id or "").strip()
        if not fid:
            raise RuntimeError("file_id 不能为空")

        norm_q = self._normalize_quark_quality(quality)
        fallback_from_streaming = False
        if norm_q:
            if self._can_use_tv_download():
                try:
                    return self.tv_get_streaming_info(fid, quality=norm_q)
                except Exception as stream_exc:
                    if not allow_raw_fallback:
                        raise QuarkStreamingUnavailableError(
                            f"夸克转码流不可用（q={norm_q} fid={fid}），已按严格仅转码策略拒绝降级下载: {stream_exc}"
                        ) from stream_exc
                    if not str(self.cookie or "").strip() and not self._can_use_tv_download():
                        raise
                    logger.warning(
                        "[quark] 多码率转码流不可用（q=%s fid=%s），自动降级原画取链: %s",
                        norm_q,
                        fid,
                        stream_exc,
                    )
                    fallback_from_streaming = True
            else:
                if not allow_raw_fallback:
                    raise QuarkStreamingUnavailableError(
                        f"夸克账号未配置 TV 凭据（q={norm_q} fid={fid}），已按严格仅转码策略拒绝降级下载"
                    )
                logger.warning(
                    "[quark] 账号未配置 TV 凭据（q=%s fid=%s），外网多码率自动降级回原画",
                    norm_q,
                    fid,
                )
                fallback_from_streaming = True

        api_pref = (
            str(download_api or "").strip().lower()
            or str(self.config.get("quark_download_api") or "").strip().lower()
            or str(os.getenv("QUARK_DOWNLOAD_API") or "").strip().lower()
            or "auto"
        )
        if api_pref not in {"auto", "tv", "web"}:
            api_pref = "auto"

        if api_pref == "tv" or (api_pref == "auto" and self._can_use_tv_download()):
            try:
                res_tv = self.tv_get_download_info(fid)
                if fallback_from_streaming and not res_tv.get("quality"):
                    res_tv["quality"] = "fallback-raw"
                return res_tv
            except Exception as tv_exc:
                if api_pref == "tv" or not str(self.cookie or "").strip():
                    raise
                logger.warning("[quark] TV API 取直链失败，自动回退网页 PC API fid=%s err=%s", fid, tv_exc)

        data, set_cookie = self.download([fid])
        if not isinstance(data, dict) or data.get("code") not in (None, 0, "0"):
            raise RuntimeError(str((data or {}).get("message") or "夸克获取下载直链失败"))
        items = data.get("data") or []
        entry = items[0] if isinstance(items, list) and items else (items if isinstance(items, dict) else {})
        dl_url = str((entry or {}).get("download_url") or "").strip()
        if not dl_url:
            raise RuntimeError(f"夸克未返回有效 download_url（fid={fid}）")
        cookie_hdr = self._merge_cookie_header(set_cookie)
        hdr_dict = getattr(self, "headers", None)
        ua = str(
            (hdr_dict.get("User-Agent") if isinstance(hdr_dict, dict) else "")
            or user_agent
            or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
        )
        return {
            "fid": fid,
            "url": dl_url,
            "file_name": self._unescape_file_name((entry or {}).get("file_name") or ""),
            "size": int((entry or {}).get("size") or 0),
            "mode": "proxy",
            "api_source": "web",
            "quality": "fallback-raw" if fallback_from_streaming else "",
            "headers": {
                "Cookie": cookie_hdr,
                "Referer": "https://pan.quark.cn/",
                "Origin": "https://pan.quark.cn",
                "User-Agent": ua,
            },
        }

    def resolve_download_by_path(
        self,
        file_path: str,
        user_agent: str = "",
        *,
        download_api: str = "",
        quality: str = "",
        allow_raw_fallback: bool = True,
    ) -> Dict[str, Any]:
        """v2.31.0: 按路径定位夸克文件并返回下载直链与会话头。"""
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
                raise RuntimeError(str((listing or {}).get("message") or "夸克列目录失败"))
            items = ((listing.get("data") or {}).get("list") or [])
            seg_norm = self._unescape_file_name(seg)
            matched = next((it for it in items if self._unescape_file_name(it.get("file_name")) == seg_norm), None)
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
            download_api=download_api,
            quality=quality,
            allow_raw_fallback=allow_raw_fallback,
        )

    def export_runtime_config(self) -> dict[str, Any]:
        payload = dict(self.config)
        payload["cookie"] = str(self.cookie or "").strip()
        payload["refresh_token"] = self.refresh_token
        if self.access_token:
            payload["access_token"] = self.access_token
        payload["device_id"] = self.device_id
        payload["query_token"] = self.query_token
        return self.normalize_config(payload)
