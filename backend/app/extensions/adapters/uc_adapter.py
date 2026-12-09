# -*- coding: utf-8 -*-
"""
UC网盘适配器
基于夸克网盘适配器模板（同属阿里系，API结构类似）
"""
import hashlib
import html
import os
import re
import time
import random
import logging
import requests
from typing import Dict, List, Tuple, Optional, Any
from datetime import datetime

from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter


logger = logging.getLogger(__name__)


class UCAdapter(BaseCloudDriveAdapter):
    """UC网盘适配器"""

    DRIVE_TYPE = "uc"
    DRIVE_NAME = "UC 网盘"
    CONFIG_FORMAT = "raw"
    supports_move: bool = True
    # R2-149 / R2-151: UC 删除进原生回收站，且支持面板内回收站列表与还原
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
            "description": "UC 网盘登录 Cookie 原文；可直接使用上方「扫码登录」自动获取，或浏览器登录 drive.uc.cn 后复制粘贴。",
            "input_type": "textarea",
            "required": True,
            "secret": True,
            "placeholder": "__puus=...; __pus=...; __uid=...",
        },
        {
            "key": "refresh_token",
            "label": "TV 刷新令牌",
            "description": "UC TV 端 refresh_token；扫码成功后会自动回写，也可手动填写保存。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "refresh_token",
        },
        {
            "key": "device_id",
            "label": "TV 设备 ID",
            "description": "UC TV 登录签名所需 device_id；为空时发起扫码会自动生成。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "自动生成或手动填写",
        },
        {
            "key": "query_token",
            "label": "TV 查询令牌",
            "description": "UC TV 扫码轮询使用的 query_token；支持手动保存以续接未完成登录。",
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
    
    # UC 网盘 API 域名
    BASE_URL = "https://pc-api.uc.cn"
    BASE_URL_DRIVE = "https://drive.uc.cn"
    # UC 网页端扫码登录（官方 drive.uc.cn / api.open.uc.cn CAS 协议，扫码确认后自动换取网页 Cookie，支持环境变量覆盖）
    WEB_QR_API_BASE = os.getenv("UC_WEB_QR_API_BASE", "https://api.open.uc.cn/cas/ajax").rstrip("/")
    WEB_QR_URL_PREFIX = os.getenv(
        "UC_WEB_QR_URL_PREFIX",
        "https://su.uc.cn/1_n0ZCv?uc_param_str=dsdnfrpfbivesscpgimibtbmnijblauputogpintnwktprchmt",
    ).strip()
    WEB_QR_CLIENT_ID = os.getenv("UC_WEB_QR_CLIENT_ID", "381").strip()
    WEB_QR_BIZ_STR = os.getenv("UC_WEB_QR_BIZ_STR", "S:custom|C:titlebar_fix").strip()
    WEB_QR_API_VERSION = os.getenv("UC_WEB_QR_API_VERSION", "1.2").strip()
    WEB_QR_UA = os.getenv(
        "UC_WEB_QR_UA",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    ).strip()
    WEB_QR_TTL = int(os.getenv("UC_WEB_QR_TTL", "300") or "300")
    TV_API_BASE_URL = "https://open-api-drive.uc.cn"
    TV_CODE_API_BASE_URL = "https://api.extscreen.com/ucdrive"
    TV_CLIENT_ID = "5acf882d27b74502b7040b0c65519aa7"
    TV_SIGN_KEY = "l3srvtd7p42l0d0x1u8d7yc8ye9kki4d"
    TV_APP_VER = "1.7.2.2"
    TV_CHANNEL = "UCTVOFFICIALWEB"
    TV_USER_AGENT = "Mozilla/5.0 (Linux; U; Android 13; zh-cn; M2004J7AC Build/UKQ1.231108.001) AppleWebKit/533.1 (KHTML, like Gecko) Mobile Safari/533.1"
    TV_DEVICE_BRAND = "Xiaomi"
    TV_PLATFORM = "tv"
    TV_DEVICE_NAME = "M2004J7AC"
    TV_DEVICE_MODEL = "M2004J7AC"
    TV_BUILD_DEVICE = "M2004J7AC"
    TV_BUILD_PRODUCT = "M2004J7AC"
    TV_DEVICE_GPU = "Adreno (TM) 550"
    TV_ACTIVITY_RECT = "{}"
    
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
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
        self.account_name = str(account_name or "").strip()
        self._account_name = self.account_name
        self.cookie = str(self.config.get("cookie") or "").strip()
        self._cookies_dict: Dict[str, str] = {}
        
        self._share_folder_fid: Optional[str] = None
        self.refresh_token = str(self.config.get("refresh_token") or "").strip()
        self.device_id = self._normalize_device_id(self.config.get("device_id"))
        self.query_token = str(self.config.get("query_token") or "").strip()
        self._session = requests.Session()
        self._apply_proxy_to_session(self._session)
        self._save_task_contexts: dict[str, dict[str, Any]] = {}
        self.last_init_error: str | None = None
        
        # 解析 cookie
        if self.cookie:
            for item in self.cookie.split(";"):
                item = item.strip()
                if "=" in item:
                    k, v = item.split("=", 1)
                    self._cookies_dict[k.strip()] = v.strip()

    @staticmethod
    def _clean_message(payload: dict[str, Any] | None, default: str) -> str:
        body = payload or {}
        for key in ("message", "msg", "error_info", "error", "status_text"):
            value = str(body.get(key) or "").strip()
            if value:
                return value
        data = body.get("data")
        if isinstance(data, dict):
            for key in ("message", "msg", "error_info", "error"):
                value = str(data.get(key) or "").strip()
                if value:
                    return value
        return default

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
    ) -> dict[str, Any]:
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
        response = requests.request(
            method.upper(),
            f"{cls.TV_API_BASE_URL}{pathname}",
            headers=headers,
            params=query,
            json=json_body,
            timeout=30,
        )
        # D-34: UC TV OAuth (/oauth/code) 在未扫码时会返回 HTTP 400 + JSON {"errno": 11003, "error_info": "用户未确认授权"}，
        # 必须先解析 JSON 业务错误再兜底 raise_for_status()，避免把正常等待态误判成 HTTP 400 参数错误。
        payload: Any = None
        try:
            payload = response.json()
        except ValueError as json_exc:
            logger.debug("[uc-tv] 非 JSON 响应 (HTTP %s): %s", response.status_code, json_exc)
        if isinstance(payload, dict):
            errno = payload.get("errno")
            error_info = str(payload.get("error_info") or "").strip()
            status = payload.get("status")
            if isinstance(errno, int) and errno != 0:
                raise RuntimeError(error_info or cls._clean_message(payload, "TV 登录接口返回错误"))
            if isinstance(status, int) and status >= 400:
                raise RuntimeError(error_info or cls._clean_message(payload, "TV 登录接口请求失败"))
            if response.status_code >= 400:
                raise RuntimeError(error_info or cls._clean_message(payload, f"TV 登录接口返回 HTTP {response.status_code}"))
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
        """从 requests CookieJar 组装去重后的 UC 网页 Cookie 字符串（优先保留核心认证字段）。"""
        merged: dict[str, str] = {}
        for item in cookie_jar:
            name = str(getattr(item, "name", "") or "").strip()
            value = str(getattr(item, "value", "") or "").strip()
            if name and value:
                merged[name] = value
        priority_keys = ("__puus", "__pus", "service_ticket", "__uid", "b-user-id", "ctoken", "sn", "__kp", "__kps", "__ktd")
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
        """用 UC 网页扫码确认后的 service_ticket 换取完整网页 Cookie（含 __pus / __puus）。"""
        session = requests.Session()
        if initial_cookies:
            for k, v in initial_cookies.items():
                if k and v:
                    session.cookies.set(str(k), str(v))
        headers = {
            "User-Agent": cls.WEB_QR_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{cls.BASE_URL_DRIVE}/",
            "Origin": cls.BASE_URL_DRIVE,
        }
        # 1) drive.uc.cn/account/info?st=<service_ticket> 核销 service_ticket，下发 __pus 等主站认证 Cookie
        resp_info = session.get(
            f"{cls.BASE_URL_DRIVE}/account/info",
            params={"st": service_ticket},
            headers=headers,
            timeout=20,
        )
        resp_info.raise_for_status()
        try:
            info_payload = resp_info.json()
        except ValueError:
            info_payload = None
        if isinstance(info_payload, dict) and info_payload.get("success") is False:
            reason = cls._clean_message(info_payload, "service_ticket 核销失败")
            raise RuntimeError(reason)

        # 2) 访问 pc-api.uc.cn 接口触发下发 __puus（核心网盘 API 认证 Cookie）
        for url, params in (
            (f"{cls.BASE_URL}/1/clouddrive/config", {"pr": "UCBrowser", "fr": "pc", "uc_param_str": ""}),
            (f"{cls.BASE_URL}/1/clouddrive/file/sort", {"pr": "UCBrowser", "fr": "pc", "pdir_fid": "0", "_page": "1", "_size": "1"}),
            (f"{cls.BASE_URL}/1/clouddrive/member", {"pr": "UCBrowser", "fr": "pc", "fetch_subscribe": "true", "_ch": "home"}),
        ):
            try:
                session.get(url, params=params, headers=headers, timeout=15)
            except Exception as exc:
                logger.warning("[uc-web-qr] 预热 pc-api Cookie 失败 %s: %s", url, exc)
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
        """发起 UC 网页端扫码登录（扫码确认后自动获取网页 Cookie，无需手动 F12）。"""
        from urllib.parse import quote
        from app.utils.qrcode_svg import render_qrcode_data_uri

        _ = (config, client_type)
        request_id = str(int(time.time() * 1000))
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
                    "Referer": f"{cls.BASE_URL_DRIVE}/",
                },
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.warning("[uc-web-qr] 获取二维码 token 失败: %s", exc)
            return {
                "success": False,
                "message": f"获取 UC 网页扫码二维码失败：{exc}（可重试或改用下方手动粘贴浏览器 Cookie）",
            }

        if not isinstance(payload, dict) or int(payload.get("status") or 0) != 2000000:
            reason = cls._clean_message(payload if isinstance(payload, dict) else None, "UC 扫码接口返回异常")
            return {
                "success": False,
                "message": f"获取 UC 网页扫码二维码失败：{reason}（可重试或改用下方手动粘贴浏览器 Cookie）",
            }

        members = ((payload.get("data") or {}).get("members") or {}) if isinstance(payload.get("data"), dict) else {}
        token = str(members.get("token") or "").strip()
        if not token:
            return {
                "success": False,
                "message": "UC 扫码接口未返回 token，请重试或手动粘贴浏览器 Cookie",
            }

        sep = "&" if "?" in cls.WEB_QR_URL_PREFIX else "?"
        qr_url = (
            f"{cls.WEB_QR_URL_PREFIX}{sep}token={quote(token, safe='')}"
            f"&client_id={quote(cls.WEB_QR_CLIENT_ID, safe='')}"
            f"&uc_biz_str={quote(cls.WEB_QR_BIZ_STR, safe='')}"
        )
        qr_image = render_qrcode_data_uri(qr_url)
        now_ts = time.time()
        ttl = max(60, int(cls.WEB_QR_TTL or 300))
        return {
            "success": True,
            "data": {
                "status": "NEW",
                "message": "请使用手机 UC 浏览器 / UC 网盘 App 扫描二维码（确认后自动获取网页 Cookie）",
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
        """轮询 UC 网页扫码状态，确认后换取 service_ticket 并自动组装网页 Cookie。"""
        meta = dict(session_meta or {})
        token = str(meta.get("token") or "").strip()
        request_id = str(meta.get("request_id") or "").strip()
        created_at = float(meta.get("created_at") or 0)
        if not token or not request_id:
            return {"success": False, "message": "UC 网页扫码会话参数缺失，请重新生成二维码"}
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
                    "request_id": str(int(time.time() * 1000)),
                },
                headers={
                    "User-Agent": cls.WEB_QR_UA,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"{cls.BASE_URL_DRIVE}/",
                },
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
        except requests.Timeout:
            return {
                "success": True,
                "data": {"status": "WAITING", "message": "等待手机 UC 浏览器 / UC 网盘 App 扫码并确认"},
            }
        except Exception as exc:
            logger.warning("[uc-web-qr] 轮询扫码状态失败: %s", exc)
            return {
                "success": False,
                "message": f"查询 UC 扫码状态失败：{exc}（可重试或改用手动粘贴 Cookie）",
            }

        if not isinstance(payload, dict):
            return {"success": False, "message": "UC 扫码状态响应格式异常，请重试"}

        status_code = int(payload.get("status") or 0)
        if status_code == 50004001:
            return {
                "success": True,
                "data": {"status": "WAITING", "message": "等待手机 UC 浏览器 / UC 网盘 App 扫码并确认"},
            }
        if status_code == 50004002:
            return {
                "success": True,
                "data": {"status": "EXPIRED", "message": "二维码已过期，请点击刷新二维码重试"},
            }
        if status_code != 2000000:
            msg = cls._clean_message(payload, f"UC 扫码状态异常（status={status_code}）")
            lowered = msg.lower()
            if "expire" in lowered or "过期" in msg:
                return {"success": True, "data": {"status": "EXPIRED", "message": "二维码已过期，请重新生成"}}
            if "cancel" in lowered or "取消" in msg:
                return {"success": True, "data": {"status": "CANCELED", "message": "已在手机端取消登录"}}
            return {"success": False, "message": f"UC 扫码失败：{msg}"}

        members = ((payload.get("data") or {}).get("members") or {}) if isinstance(payload.get("data"), dict) else {}
        service_ticket = str(members.get("service_ticket") or "").strip()
        if not service_ticket:
            return {"success": False, "message": "扫码已确认但未返回 service_ticket，请刷新二维码重试"}

        try:
            initial_cookies = meta.get("cookies") if isinstance(meta.get("cookies"), dict) else None
            cookie_str = cls._exchange_web_service_ticket(service_ticket, initial_cookies=initial_cookies)
        except Exception as exc:
            logger.warning("[uc-web-qr] service_ticket 换取 Cookie 失败: %s", exc)
            return {
                "success": False,
                "message": f"扫码已确认但换取网页 Cookie 失败：{exc}（请重试或手动粘贴浏览器 Cookie）",
            }

        if not any(k in cookie_str for k in ("__puus=", "__pus=", "__uid=", "service_ticket=")):
            return {
                "success": False,
                "message": "扫码确认后未获取到核心网页 Cookie（缺少 __puus/__pus），请重试或手动粘贴浏览器 Cookie",
            }

        return {
            "success": True,
            "data": {
                "status": "CONFIRMED",
                "message": "已获取 UC 网页 Cookie，可直接用于容量查询、目录整理与 302/STRM",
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
            return {"success": False, "message": cls._clean_message(payload, "生成 UC TV 二维码失败")}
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

    def _send_request(self, method: str, url: str, **kwargs) -> requests.Response:
        """发送 HTTP 请求（走基类统一节流与指数退避重试）"""
        headers = {
            "cookie": self.cookie,
            "content-type": "application/json",
            "user-agent": self.USER_AGENT,
            "origin": self.BASE_URL_DRIVE,
            "referer": f"{self.BASE_URL_DRIVE}/",
        }
        if "headers" in kwargs:
            headers.update(kwargs["headers"])
            del kwargs["headers"]

        timeout_val = kwargs.pop("timeout", 30)
        is_idempotent = str(method or "").strip().upper() in {"GET", "HEAD"}
        retry_codes = (429, 500, 502, 503, 504) if is_idempotent else (429, 502, 503, 504)
        try:
            response = self._request_with_retry(
                method,
                url,
                session=getattr(self, "_session", None),
                attempts=3,
                retry_on=retry_codes,
                backoff=(0.6, 1.4),
                throttle=True,
                raise_on_retry_exhausted=False,
                headers=headers,
                timeout=timeout_val,
                **kwargs,
            )
            return response
        except Exception as e:
            logger.error("[UC] 请求失败: %s", e)
            fake_response = requests.Response()
            fake_response.status_code = 500
            fake_response._content = b'{"status": 500, "code": 1, "message": "request error"}'
            return fake_response

    def _safe_json(self, response: requests.Response) -> Dict:
        """安全解析 JSON 响应"""
        try:
            return response.json()
        except Exception as e:
            logger.warning(f"[UC] JSON解析失败: {e}")
            return {"code": 1, "status": 500, "message": "响应解析失败"}

    def _persist_tv_runtime_config(self) -> None:
        try:
            from app.extensions.runtime.adapter_credential_store import persist_adapter_runtime_config

            persist_adapter_runtime_config(
                self.DRIVE_TYPE,
                getattr(self, "account_name", None),
                self.export_runtime_config(),
            )
        except Exception as persist_exc:
            logger.debug("[uc-tv] 刷新 TV 令牌后落库跳过: %s", persist_exc)

    def _refresh_tv_token_once(self) -> None:
        """P1-4 (M-27): 接入跨进程刷新锁与 DB 持久化，防止多进程并发刷新 UC TV refresh_token 互顶作废。"""
        from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

        if not self.refresh_token:
            self.last_init_error = "缺少网页 Cookie 或有效 TV refresh_token，请重新扫码或填写 Cookie"
            raise RuntimeError(self.last_init_error)
        device_id = self.device_id or self._ensure_tv_device_id(self.config)
        old_rt = str(self.refresh_token or "").strip()
        with token_refresh_lock_context(self.DRIVE_TYPE, getattr(self, "account_name", None)) as latest_cfg:
            if isinstance(latest_cfg, dict):
                latest_rt = str(latest_cfg.get("refresh_token") or "").strip()
                latest_at = str(latest_cfg.get("access_token") or "").strip()
                if latest_rt and latest_rt != old_rt:
                    self.refresh_token = latest_rt
                    if latest_at:
                        self.access_token = latest_at
                    self.device_id = str(latest_cfg.get("device_id") or device_id)
                    return
                if latest_cfg.get("__lock_timeout__"):
                    raise RuntimeError("UC TV 令牌刷新锁等待超时，请稍后重试")
            try:
                token_data = self._tv_exchange_token(
                    device_id=device_id,
                    value=self.refresh_token,
                    is_refresh=True,
                    session=getattr(self, "_session", None),
                )
            except Exception as exc:
                self.last_init_error = f"UC TV 令牌已失效或换取失败，请重新扫码或粘贴网页 Cookie：{exc}"
                raise RuntimeError(self.last_init_error) from exc
            new_at = str((token_data or {}).get("access_token") or "").strip()
            new_rt = str((token_data or {}).get("refresh_token") or "").strip()
            if new_at:
                self.access_token = new_at
            if new_rt:
                self.refresh_token = new_rt
            self.device_id = device_id
            self._persist_tv_runtime_config()

    def init(self) -> Any:
        """初始化账户（支持浏览器 Cookie，或在仅存 TV refresh_token 时验证 TV 令牌）。"""
        self.last_init_error = None
        if not str(self.cookie or "").strip() and self._has_tv_credentials():
            self._refresh_tv_token_once()
            self.is_active = True
            self.nickname = f"{self.DRIVE_NAME}(TV)"
            return {"nickname": self.nickname, "tv_only": True}
        if not str(self.cookie or "").strip():
            self.last_init_error = "缺少 UC 网页 Cookie，请使用「扫码登录」自动获取，或在浏览器登录 drive.uc.cn 后粘贴 Cookie"
            return False
        account_info = self.get_account_info()
        if account_info:
            self.is_active = True
            self.nickname = account_info.get("nickname", f"UC用户{self.index}")
            return account_info
        if not self.last_init_error:
            self.last_init_error = "UC 网页 Cookie 已失效或认证未通过，请重新获取 Cookie"
        return False

    def _has_tv_credentials(self) -> bool:
        return any((self.refresh_token, self.device_id, self.query_token))

    def get_account_info(self) -> Any:
        """获取账户信息"""
        # UC 网盘账户信息 API
        url = f"{self.BASE_URL_DRIVE}/account/info"
        params = {"pr": "UCBrowser", "fr": "pc"}
        
        try:
            response = self._send_request("GET", url, params=params)
            data = self._safe_json(response)
            if data.get("data"):
                return data["data"]
            reason = self._clean_message(data if isinstance(data, dict) else None, "")
            self.last_init_error = f"UC 账号校验失败：{reason}" if reason else "UC 网页 Cookie 无效或已过期"
        except Exception as e:
            logger.error(f"[UC] 获取账户信息失败: {e}")
            self.last_init_error = f"UC 账号接口请求异常：{e}"
        
        return False

    def get_account_config(self) -> Dict[str, Any]:
        """获取 UC 账户配置/容量信息"""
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
                "capacity_reason": "当前为 TV 扫码凭据（无网页 Cookie），UC 网盘接口不支持通过 TV 令牌查询空间容量与 302 直链；请点「扫码登录」获取网页 Cookie，或点「编辑」粘贴浏览器 Cookie 后再探测。",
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
            or f"UC用户{self.index}"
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
        """获取 UC 会员/容量信息"""
        url = f"{self.BASE_URL}/1/clouddrive/member"
        params = {
            "pr": "UCBrowser",
            "fr": "pc",
            "fetch_subscribe": "true",
            "_ch": "home",
        }

        try:
            response = self._send_request("GET", url, params=params)
            result = self._safe_json(response)
            if result.get("code") == 0 and result.get("data"):
                return result
        except Exception as e:
            logger.error(f"[UC] 获取会员信息失败: {e}")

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
        params = {"pr": "UCBrowser", "fr": "pc"}
        payload = {"pwd_id": pwd_id, "passcode": passcode}

        try:
            response = self._send_request("POST", url, json=payload, params=params)
            result = self._safe_json(response)
            return result
        except Exception as e:
            logger.error(f"[UC] 获取分享令牌失败: {e}")
            return {"status": 500, "code": 1, "message": f"获取分享令牌失败: {e}"}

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
        page = 1
        result = {}

        while True:
            url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/detail"
            params = {
                "pr": "UCBrowser",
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
                "fetch_share_full_path": fetch_share_full_path,
            }

            try:
                response = self._send_request("GET", url, params=params)
                result = self._safe_json(response)
                
                if result.get("code") != 0:
                    return result
                
                file_list = result.get("data", {}).get("list", [])
                if file_list:
                    list_merge.extend(self._normalize_item_file_name(it) for it in file_list)
                    page += 1
                else:
                    break
                
                total = result.get("metadata", {}).get("_total", 0)
                if len(list_merge) >= total:
                    break
                    
            except Exception as e:
                logger.error(f"[UC] 获取分享详情失败: {e}")
                return {"code": 1, "message": f"获取分享详情失败: {e}", "data": {"list": []}}

        # 保留完整的API响应（包含full_path等字段），仅替换合并后的文件列表
        if result.get("data"):
            result["data"]["list"] = list_merge
        else:
            result["data"] = {"list": list_merge}
        return result

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        """列出目录内容"""
        list_merge = []
        seen_fids: set[str] = set()
        max_pages = 500
        page = 1

        while True:
            url = f"{self.BASE_URL}/1/clouddrive/file/sort"
            params = {
                "pr": "UCBrowser",
                "fr": "pc",
                "pdir_fid": pdir_fid,
                "_page": page,
                "_size": "1000",
                "_fetch_total": "1",
                "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc",
                "_fetch_full_path": kwargs.get("fetch_full_path", 0),
            }

            try:
                response = self._send_request("GET", url, params=params)
                result = self._safe_json(response)
                
                if result.get("code") != 0:
                    return result
                
                data_obj = result.get("data")
                if not isinstance(data_obj, dict) or "list" not in data_obj or not isinstance(data_obj.get("list"), list):
                    return {
                        "code": 1,
                        "protocol_drift": True,
                        "protocol_drift_reason": "missing_data_list",
                        "message": f"protocol_drift: UC 网盘第 {page} 页响应缺少 data.list 列表字段",
                        "data": {"list": []},
                    }
                file_list = data_obj["list"]
                if not file_list:
                    break
                added_in_page = 0
                for item in file_list:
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

                raw_total = (result.get("metadata") or {}).get("_total")
                try:
                    total = int(raw_total) if raw_total is not None else 0
                except (TypeError, ValueError):
                    total = 0
                if total > 0 and len(list_merge) >= total:
                    break
                if total <= 0 and len(file_list) < 1000:
                    break
                if page >= max_pages:
                    return {
                        "code": 1,
                        "message": f"UC 网盘目录分页达到上限({max_pages}页)仍有余量，拒绝返回截断列表",
                        "data": {"list": []},
                    }
                page += 1
                    
            except Exception as e:
                logger.error(f"[UC] 列出目录失败: {e}")
                return {"code": 1, "message": f"列出目录失败: {e}", "data": {"list": []}}

        return {
            "code": 0,
            "message": "success",
            "data": {"list": list_merge},
            "metadata": {"_total": len(list_merge)},
        }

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
        before_items = self.snapshot_dest_dir_items(to_pdir_fid, max_items=1000) if file_names else {}
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/save"
        params = {
            "entry": "update_share",
            "pr": "UCBrowser",
            "fr": "pc",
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
        logger.debug(f"[UC] 转存文件参数: {payload}")
        try:
            response = self._send_request("POST", url, json=payload, params=params)
            result = self._safe_json(response)

            # 检查容量限制错误
            msg = result.get("message", "")
            if "capacity limit" in msg.lower():
                logger.error("[UC] 网盘容量不足，无法转存")
                return {"code": 1, "status": 400, "message": "UC网盘容量不足，请清理空间后重试", "data": {}}
            if file_names and result.get("status") in (200, "200", None):
                data = result.get("data") or {}
                task_id = str(data.get("task_id") or result.get("task_id") or "").strip()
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
                    data["task_id"] = f"uc_sync_{int(time.time() * 1000)}"
                    data["save_as_top_fids"] = aligned
                    data["_sync"] = True
                    result["data"] = data
            logger.debug(f"[UC] 转存结果: {result}")
            return result
        except Exception as e:
            logger.error(f"[UC] 转存失败: {e}")
            return {"code": 1, "message": f"转存失败: {e}", "data": {}}

    def unarchive(self, fid: str, to_pdir_fid: str) -> Dict:
        url = f"{self.BASE_URL}/1/clouddrive/archive/unarchive"
        params = {
            "pr": "UCBrowser",
            "fr": "pc",
            "__dt": int(random.uniform(1, 5) * 60 * 1000),
            "__t": datetime.now().timestamp(),
        }
        payload = {
            "fid": fid,
            "pwd": "",
            "select_mode": 0,
            "path_no_list": [],
            "curr_path_no": 0,
            "remember_pwd": False,
            "conflict_mode": 3,
            "suffix_type": 0,
            "to_pdir_fid": to_pdir_fid,
        }
        try:
            response = self._send_request("POST", url, json=payload, params=params)
            return self._safe_json(response)
        except Exception as e:
            logger.error(f"[UC] 解压失败: {e}")
            return {"status": 500, "code": 1, "message": f"解压失败: {e}", "data": {}}

    def query_task(self, task_id: str) -> Dict:
        """查询任务状态"""
        if str(task_id or "").strip().startswith("uc_sync_"):
            return {
                "status": 200,
                "code": 0,
                "data": {"status": 2, "task_title": "转存文件", "save_as": {"save_as_top_fids": []}},
                "message": "success",
            }
        retry_index = 0
        max_retries = 60
        result = {"status": 500, "code": 1, "message": "任务查询超时"}
        logger.debug(f"[UC] 查询任务: {task_id}")
        while retry_index < max_retries:
            url = f"{self.BASE_URL}/1/clouddrive/task"
            params = {
                "pr": "UCBrowser",
                "fr": "pc",
                "task_id": task_id,
                "retry_index": retry_index,
                "__dt": int(random.uniform(1, 5) * 60 * 1000),
                "__t": datetime.now().timestamp(),
            }

            try:
                response = self._send_request("GET", url, params=params)
                result = self._safe_json(response)

                # 检查容量限制错误
                msg = result.get("message", "")
                if "capacity limit" in msg.lower():
                    logger.error("[UC] 网盘容量不足")
                    return {"status": 400, "code": 1, "message": "UC网盘容量不足，请清理空间后重试", "data": {"status": -1}}

                if result.get("status") != 200:
                    return result

                task_status = result.get("data", {}).get("status")

                # 任务完成
                if task_status == 2:
                    ctx = self._save_task_contexts.pop(str(task_id), None)
                    if ctx:
                        save_as = result.setdefault("data", {}).get("save_as") or {}
                        existing = save_as.get("save_as_select_top_fids")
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
                            save_as["save_as_select_top_fids"] = aligned
                            result["data"]["save_as"] = save_as
                    if retry_index > 0:
                        logger.info("")
                    logger.debug(f"[UC] 任务结果: {result}")
                    return result

                # 任务失败
                if task_status == -1:
                    msg = result.get("data", {}).get("message", "任务执行失败")
                    logger.error(f"[UC] 任务失败: {msg}")
                    return {"status": 500, "code": 1, "message": str(msg or "任务执行失败"), "data": result.get("data") or {}}

                # 任务进行中
                if retry_index == 0:
                    task_title = result.get("data", {}).get("task_title", "任务")
                    logger.info(f"[UC] 等待任务[{task_title}]执行结果...")

                retry_index += 1
                time.sleep(0.5)

            except Exception as e:
                logger.error(f"[UC] 查询任务失败: {e}")
                return {"status": 500, "code": 1, "message": f"查询任务失败: {e}"}
        # P1-4 (M-28): 轮询超时一律返回非 0 错码，严禁把进行中的 status=0/1 响应当作成功返回
        logger.warning("[UC] 查询任务超时 task_id=%s max_retries=%s", task_id, max_retries)
        return {"status": 504, "code": 1, "message": f"UC 异步任务轮询超时（task_id={task_id}）", "data": {}}

    def mkdir(self, dir_path: str) -> Dict:
        """创建目录"""
        url = f"{self.BASE_URL}/1/clouddrive/file"
        params = {"pr": "UCBrowser", "fr": "pc"}
        payload = {
            "pdir_fid": "0",
            "file_name": "",
            "dir_path": dir_path,
            "dir_init_lock": False,
        }

        try:
            response = self._send_request("POST", url, json=payload, params=params)
            result = self._safe_json(response)
            return result
        except Exception as e:
            logger.error(f"[UC] 创建目录失败: {e}")
            return {"code": 1, "message": f"创建目录失败: {e}"}

    def rename(self, fid: str, file_name: str) -> Dict:
        """重命名文件"""
        url = f"{self.BASE_URL}/1/clouddrive/file/rename"
        params = {"pr": "UCBrowser", "fr": "pc"}
        payload = {"fid": fid, "file_name": file_name}

        try:
            response = self._send_request("POST", url, json=payload, params=params)
            result = self._safe_json(response)
            return result
        except Exception as e:
            logger.error(f"[UC] 重命名失败: {e}")
            return {"code": 1, "message": f"重命名失败: {e}"}

    def delete(self, filelist: List[str]) -> Dict:
        """删除文件"""
        url = f"{self.BASE_URL}/1/clouddrive/file/delete"
        params = {"pr": "UCBrowser", "fr": "pc"}
        payload = {"action_type": 2, "filelist": filelist, "exclude_fids": []}

        try:
            response = self._send_request("POST", url, json=payload, params=params)
            result = self._safe_json(response)
            return result
        except Exception as e:
            logger.error(f"[UC] 删除失败: {e}")
            return {"code": 1, "message": f"删除失败: {e}"}

    def recycle_list(self, page: int = 1, size: int = 30) -> List:
        """F-078: 获取 UC 网盘回收站列表"""
        url = f"{self.BASE_URL}/1/clouddrive/file/recycle/list"
        params = {"_page": page, "_size": size, "pr": "UCBrowser", "fr": "pc"}
        response = self._send_request("GET", url, params=params)
        data = self._safe_json(response)
        raw_items = ((data or {}).get("data") or {}).get("list") or []
        return [self._normalize_item_file_name(item) for item in raw_items]

    def recycle_restore(self, record_list: List[str]) -> Dict:
        """D-2: 从 UC 网盘回收站还原文件（端点与夸克一致为 /1/clouddrive/file/recycle/recover）。"""
        url = f"{self.BASE_URL}/1/clouddrive/file/recycle/recover"
        params = {"pr": "UCBrowser", "fr": "pc"}
        payload = {"select_mode": 2, "record_list": list(record_list or [])}
        response = self._send_request("POST", url, json=payload, params=params)
        return self._safe_json(response)

    def get_download_info_by_fid(self, file_id: str, user_agent: str = "") -> Dict[str, Any]:
        """v2.31.0: 获取 UC 网盘下载直链与会话头（供自研 /dl2/uc/ 流式反代使用）。"""
        fid = str(file_id or "").strip()
        if not fid:
            raise RuntimeError("file_id 不能为空")
        url = f"{self.BASE_URL}/1/clouddrive/file/download"
        resp = self._send_request("POST", url, json={"fids": [fid]}, params={"pr": "UCBrowser", "fr": "pc"})
        data = self._safe_json(resp)
        if not isinstance(data, dict) or data.get("code") not in (None, 0, "0"):
            raise RuntimeError(str((data or {}).get("message") or "UC 获取下载直链失败"))
        items = data.get("data") or []
        entry = items[0] if isinstance(items, list) and items else (items if isinstance(items, dict) else {})
        dl_url = str((entry or {}).get("download_url") or "").strip()
        if not dl_url:
            raise RuntimeError(f"UC 未返回有效 download_url（fid={fid}）")
        jar: Dict[str, str] = {}
        extra_ck = "; ".join(f"{k}={v}" for k, v in resp.cookies.get_dict().items())
        for src in (str(self.cookie or ""), extra_ck):
            for part in src.split(";"):
                chunk = part.strip()
                if chunk and "=" in chunk:
                    k, v = chunk.split("=", 1)
                    if k.strip():
                        jar[k.strip()] = v.strip()
        ua = str(getattr(self, "headers", {}).get("User-Agent") or user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36")
        return {
            "fid": fid,
            "url": dl_url,
            "file_name": self._unescape_file_name((entry or {}).get("file_name") or ""),
            "size": int((entry or {}).get("size") or 0),
            "headers": {
                "Cookie": "; ".join(f"{k}={v}" for k, v in jar.items()),
                "Referer": "https://drive.uc.cn/",
                "Origin": "https://drive.uc.cn",
                "User-Agent": ua,
            },
        }

    def resolve_download_by_path(self, file_path: str, user_agent: str = "") -> Dict[str, Any]:
        """v2.31.0: 按路径定位 UC 文件并返回下载直链与会话头。"""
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
                raise RuntimeError(str((listing or {}).get("message") or "UC 列目录失败"))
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
        return self.get_download_info_by_fid(str(target_item.get("fid") or ""), user_agent=user_agent)

    def move_file(self, filelist: List[str], to_pdir_fid: str) -> Dict:
        """移动文件到指定目录"""
        url = f"{self.BASE_URL}/1/clouddrive/file/move"
        params = {"pr": "UCBrowser", "fr": "pc"}
        payload = {
            "action_type": 1,
            "to_pdir_fid": to_pdir_fid,
            "filelist": filelist,
            "exclude_fids": [],
        }
        logger.debug(f"[UC] 移动文件: {filelist} -> {to_pdir_fid}")
        try:
            response = self._send_request("POST", url, json=payload, params=params)
            result = self._safe_json(response)
            logger.debug(f"[UC] 移动文件结果: {result}")
            return result
        except Exception as e:
            logger.error(f"[UC] 移动文件失败: {e}")
            return {"code": 1, "message": f"移动文件失败: {e}"}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        return self.move_files_to_target(fids, to_pdir_fid)

    def get_or_create_share_folder(self) -> Optional[str]:
        """获取或创建'来自：分享'文件夹，返回其fid"""
        if self._share_folder_fid:
            return self._share_folder_fid

        # 列出根目录查找"来自：分享"文件夹
        try:
            root_list = self.ls_dir("0")
            if root_list.get("code") == 0:
                for item in root_list.get("data", {}).get("list", []):
                    if item.get("file_name") == "来自：分享" and item.get("dir"):
                        self._share_folder_fid = item["fid"]
                        return self._share_folder_fid
            else:
                logger.warning(f"[UC] 列出根目录失败: {root_list.get('message')}")
                return None
        except Exception as e:
            logger.warning(f"[UC] 列出根目录异常: {e}")
            return None

        # 未找到，创建文件夹
        try:
            mkdir_result = self.mkdir("/来自：分享")
            if mkdir_result.get("code") == 0:
                self._share_folder_fid = mkdir_result["data"]["fid"]
                logger.debug("[UC] 创建中转文件夹: 来自：分享")
                return self._share_folder_fid
            else:
                logger.warning(f"[UC] 创建'来自：分享'文件夹失败: {mkdir_result.get('message')}")
                return None
        except Exception as e:
            logger.warning(f"[UC] 创建'来自：分享'文件夹异常: {e}")
            return None

    def move_files_to_target(self, fid_list: List[str], to_pdir_fid: str) -> Dict:
        """将指定文件移动到目标目录，支持分批+轮询"""
        if not fid_list:
            return {"code": 0, "message": "无文件需要移动"}

        logger.debug(f"[UC] 移动 {len(fid_list)} 个文件到目标目录...")
        remaining = fid_list[:]
        while remaining:
            batch = remaining[:100]
            remaining = remaining[100:]

            move_result = self.move_file(batch, to_pdir_fid)
            if move_result.get("code") != 0:
                return move_result

            task_id = move_result.get("data", {}).get("task_id")
            if task_id:
                query_result = self.query_task(task_id)
                if query_result.get("code") != 0 or query_result.get("data", {}).get("status") == -1:
                    msg = query_result.get("data", {}).get("message", query_result.get("message", "移动任务失败"))
                    return {"code": 1, "message": msg}

        return {"code": 0, "message": "移动完成"}

    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        """根据路径获取文件 ID"""
        fids = []
        pending = list(file_paths or [])

        while pending:
            url = f"{self.BASE_URL}/1/clouddrive/file/info/path_list"
            params = {"pr": "UCBrowser", "fr": "pc"}
            batch = [self._unescape_file_name(p) for p in pending[:50]]
            payload = {"file_path": batch, "namespace": "0"}

            try:
                response = self._send_request("POST", url, json=payload, params=params)
                result = self._safe_json(response)

                if result.get("code") == 0:
                    for entry in (result.get("data") or []):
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
                    logger.error(f"[UC] 获取目录ID失败: {result.get('message')}")
                    break

            except Exception as e:
                logger.error(f"[UC] 获取目录ID失败: {e}")
                break

        return fids

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """
        解析UC网盘分享链接
        
        支持格式:
        - https://drive.uc.cn/s/{share_id}
        - https://drive.uc.cn/s/{share_id}?password=xxxx
        """
        import urllib.parse

        # pwd_id
        match_id = re.search(r"/s/(\w+)", url)
        pwd_id = match_id.group(1) if match_id else None
        
        # passcode
        match_pwd = re.search(r"(?:pwd|password)=(\w+)", url)
        passcode = match_pwd.group(1) if match_pwd else ""
        
        # path: fid-name
        paths = []
        matches = re.findall(r"/(\w{32})-?([^/]+)?", url)
        for match in matches:
            fid = match[0]
            name = urllib.parse.unquote(match[1]).replace("*101", "-") if match[1] else ""
            paths.append({"fid": fid, "name": name})
        
        pdir_fid = paths[-1]["fid"] if matches else 0

        return pwd_id, passcode, pdir_fid, paths

    def export_runtime_config(self) -> dict[str, Any]:
        payload = dict(self.config)
        payload["cookie"] = str(self.cookie or "").strip()
        payload["refresh_token"] = self.refresh_token
        payload["device_id"] = self.device_id
        payload["query_token"] = self.query_token
        return self.normalize_config(payload)
