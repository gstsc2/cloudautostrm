# -*- coding: utf-8 -*-
"""
115网盘适配器
参考 CloudSaver 的 Cloud115Service 实现
"""
import base64
import json
import os
import re
import time
import logging
import requests
from typing import Dict, List, Tuple, Optional, Any

from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter


logger = logging.getLogger(__name__)


# ----------------------------------------------------------------
#  v2.30.0: 115 proapi downurl m115 RSA+XOR 加解密（零依赖纯 Python，对齐 SheltonZhu/115driver）
# ----------------------------------------------------------------
_M115_N = int(
    "8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021"
    "36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633"
    "8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1"
    "0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683",
    16,
)
_M115_E = 0x10001
_M115_KEY_LEN = _M115_N.bit_length() // 8
_M115_XOR_SEED = bytes([
    0xF0, 0xE5, 0x69, 0xAE, 0xBF, 0xDC, 0xBF, 0x8A,
    0x1A, 0x45, 0xE8, 0xBE, 0x7D, 0xA6, 0x73, 0xB8,
    0xDE, 0x8F, 0xE7, 0xC4, 0x45, 0xDA, 0x86, 0xC4,
    0x9B, 0x64, 0x8B, 0x14, 0x6A, 0xB4, 0xF1, 0xAA,
    0x38, 0x01, 0x35, 0x9E, 0x26, 0x69, 0x2C, 0x86,
    0x00, 0x6B, 0x4F, 0xA5, 0x36, 0x34, 0x62, 0xA6,
    0x2A, 0x96, 0x68, 0x18, 0xF2, 0x4A, 0xFD, 0xBD,
    0x6B, 0x97, 0x8F, 0x4D, 0x8F, 0x89, 0x13, 0xB7,
    0x6C, 0x8E, 0x93, 0xED, 0x0E, 0x0D, 0x48, 0x3E,
    0xD7, 0x2F, 0x88, 0xD8, 0xFE, 0xFE, 0x7E, 0x86,
    0x50, 0x95, 0x4F, 0xD1, 0xEB, 0x83, 0x26, 0x34,
    0xDB, 0x66, 0x7B, 0x9C, 0x7E, 0x9D, 0x7A, 0x81,
    0x32, 0xEA, 0xB6, 0x33, 0xDE, 0x3A, 0xA9, 0x59,
    0x34, 0x66, 0x3B, 0xAA, 0xBA, 0x81, 0x60, 0x48,
    0xB9, 0xD5, 0x81, 0x9C, 0xF8, 0x6C, 0x84, 0x77,
    0xFF, 0x54, 0x78, 0x26, 0x5F, 0xBE, 0xE8, 0x1E,
    0x36, 0x9F, 0x34, 0x80, 0x5C, 0x45, 0x2C, 0x9B,
    0x76, 0xD5, 0x1B, 0x8F, 0xCC, 0xC3, 0xB8, 0xF5,
])
_M115_CLIENT_KEY = bytes([
    0x78, 0x06, 0xAD, 0x4C, 0x33, 0x86, 0x5D, 0x18,
    0x4C, 0x01, 0x3F, 0x46,
])


def _m115_xor_derive_key(seed: bytes, size: int) -> bytes:
    out = bytearray(size)
    for i in range(size):
        out[i] = ((seed[i] + _M115_XOR_SEED[size * i]) & 0xFF) ^ _M115_XOR_SEED[size * (size - i - 1)]
    return bytes(out)


def _m115_xor_transform(buf: bytearray, key: bytes) -> None:
    n = len(buf)
    klen = len(key)
    mod = n % 4
    for i in range(mod):
        buf[i] ^= key[i % klen]
    for i in range(mod, n):
        buf[i] ^= key[(i - mod) % klen]


def _m115_rsa_encrypt(data: bytes) -> bytes:
    out = bytearray()
    step = _M115_KEY_LEN - 11
    for off in range(0, len(data), step):
        chunk = data[off : off + step]
        pad_len = _M115_KEY_LEN - len(chunk) - 3
        pad_raw = os.urandom(pad_len)
        pad = bytes((b % 0xFF) + 1 for b in pad_raw)
        block = b"\x00\x02" + pad + b"\x00" + chunk
        enc = pow(int.from_bytes(block, "big"), _M115_E, _M115_N).to_bytes(_M115_KEY_LEN, "big")
        out.extend(enc)
    return bytes(out)


def _m115_rsa_decrypt(data: bytes) -> bytes:
    out = bytearray()
    for off in range(0, len(data), _M115_KEY_LEN):
        chunk = data[off : off + _M115_KEY_LEN]
        if not chunk:
            continue
        ret = pow(int.from_bytes(chunk, "big"), _M115_E, _M115_N).to_bytes(_M115_KEY_LEN, "big").lstrip(b"\x00")
        sep = ret.find(b"\x00", 1)
        if sep >= 0:
            out.extend(ret[sep + 1 :])
    return bytes(out)


def m115_encode(plaintext: bytes, key: bytes) -> str:
    body = bytearray(plaintext)
    _m115_xor_transform(body, _m115_xor_derive_key(key, 4))
    body.reverse()
    _m115_xor_transform(body, _M115_CLIENT_KEY)
    return base64.b64encode(_m115_rsa_encrypt(bytes(key) + bytes(body))).decode("ascii")


def m115_decode(b64_text: str, key: bytes) -> bytes:
    raw = base64.b64decode(b64_text)
    dec = _m115_rsa_decrypt(raw)
    if len(dec) <= 16:
        raise RuntimeError("115 m115 解密结果过短")
    server_key = dec[:16]
    out = bytearray(dec[16:])
    _m115_xor_transform(out, _m115_xor_derive_key(server_key, 12))
    out.reverse()
    _m115_xor_transform(out, _m115_xor_derive_key(key, 4))
    return bytes(out)


class Cloud115Adapter(BaseCloudDriveAdapter):
    """115网盘适配器"""

    DRIVE_TYPE = "115"
    DRIVE_NAME = "115 网盘"
    CONFIG_FORMAT = "raw"
    supports_move: bool = True
    # v2.37.6: 115 删除进原生回收站，完整对接回收站列表/还原/按保留天数或全量清空（webapi.115.com/rb/*）
    delete_semantics: str = "recycle"
    supports_recycle: bool = True
    supports_recycle_clean: bool = True
    default_config = {
        "cookie": "",
        "lsdir_cache_path": "",
        "static_lsdir_cache_path": "",
        "strm_scan_path": "",
        "strm_output_subdir": "",
        "recycle_auto_clean_enabled": False,
        "recycle_keep_days": "30",
        "recycle_password": "",
    }
    config_fields = [
        {
            "key": "cookie",
            "label": "Cookie",
            "description": "115 网盘登录 Cookie 原文。",
            "input_type": "textarea",
            "required": True,
            "secret": True,
            "placeholder": "UID=...; CID=...; SEID=...",
        },
        {
            "key": "lsdir_cache_path",
            "label": "缓存路径",
            "description": "lsdir 缓存刷新与网盘同步默认范围使用的根目录（网盘内路径）。",
            "input_type": "text",
            "required": True,
            "secret": True,
            "placeholder": "/",
        },
        {
            "key": "static_lsdir_cache_path",
            "label": "静态缓存路径",
            "description": "只做一次首扫并生成 lsdir 缓存的静态目录，适合完结类资源；仅在首次成功扫描或修改此配置后重扫，若位于缓存路径子树内会被普通扫描自动忽略。",
            "input_type": "text",
            "required": False,
            "secret": True,
            "placeholder": "/电影库",
        },
        {
            "key": "strm_scan_path",
            "label": "STRM 扫描路径",
            "description": "STRM/CAS 使用的扫描根目录（网盘内路径）；支持英文逗号分隔多路径，为空时默认与缓存路径一致。",
            "input_type": "text",
            "required": False,
            "secret": True,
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
            "key": "recycle_auto_clean_enabled",
            "label": "定时自动清空回收站",
            "description": "默认关闭。开启后，每日定时清理任务（03:15）及手动「清理到期回收站」会自动彻底删除 115 回收站中超过保留天数的文件。",
            "input_type": "switch",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "recycle_keep_days",
            "label": "回收站保留天数",
            "description": "仅永久清理删除超过该天数的回收站条目（默认 30 天）；填 0 表示每次定时任务直接清空全部 115 回收站。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "30",
        },
        {
            "key": "recycle_password",
            "label": "回收站安全密钥（可选）",
            "description": "115 清空/彻底删除回收站所需的 6 位数字安全密钥；若已在 115 App【账号安全 → 安全密钥】中关闭「清空/删除回收站」验证则可留空。",
            "input_type": "password",
            "required": False,
            "secret": True,
            "placeholder": "6 位数字安全密钥（未开启验证可留空）",
        },
    ]
    API_URL = "https://webapi.115.com"
    WEB_URL = "https://115cdn.com"
    PASSPORTAPI_URL = "https://passportapi.115.com"
    QRCODE_API_URL = "https://qrcodeapi.115.com"
    QRCODE_CLIENT_TYPES = (
        "web",
        "android",
        "ios",
        "tv",
        "alipaymini",
        "wechatmini",
        "qandroid",
        "harmony",
    )
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36"
    )
    # 微信小程序 UA（用于 webapi 请求）
    WECHAT_UA = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/107.0.0.0 Safari/537.36 "
        "MicroMessenger/6.8.0(0x16080000) NetType/WIFI MiniProgramEnv/Mac "
        "MacWechat/WMPF MacWechat/3.8.9(0x13080910) XWEB/1227"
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
        # 115 对请求频率更敏感，单独放慢节流区间以降低风控概率。
        self._rate_limit_min_interval = 0.7
        self._rate_limit_max_interval = 1.0

        # ---- 带用户 cookie 的 session（用于操作自己的网盘）----
        self.auth_session = requests.Session()
        self.auth_session.headers.update({
            "User-Agent": self.WECHAT_UA,
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://115.com",
            "Referer": "https://115.com",
        })
        # P1-4 (M-27): 改为判 self.cookie（super().__init__ 已从 config 解析补齐），避免仅传 config 时未装载 Cookie
        if self.cookie:
            for kv in self.cookie.split(";"):
                kv = kv.strip()
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    self.auth_session.cookies.set(k.strip(), v.strip())

    # ----------------------------------------------------------------
    #  HTTP 基础方法
    # ----------------------------------------------------------------

    def _request(self, session: requests.Session, method: str, url: str, **kwargs):
        self._throttle_request()
        return self._request_with_retry(method, url, session=session, **kwargs)

    def _create_share_session(self, share_code: str, receive_code: str = ""):
        """
        创建用于浏览分享链接的独立空 session（不携带用户 cookie）。
        先访问分享页面获取必要的 session cookie，然后用它来请求分享 API。
        """
        share_session = requests.Session()
        share_session.headers.update({
            "User-Agent": self.USER_AGENT,
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": f"{self.WEB_URL}/s/{share_code}",
        })
        # 访问分享页面获取 session cookie
        try:
            self._request(
                share_session,
                "GET",
                f"{self.WEB_URL}/s/{share_code}?password={receive_code}&",
                timeout=15,
            )
        except Exception as e:
            logger.warning(f"[115] 访问分享页面失败: {e}")
        return share_session

    def _safe_json(self, response) -> Dict:
        """安全解析 JSON 响应"""
        try:
            return response.json()
        except Exception as e:
            content = response.text[:400] if response.text else "(empty)"
            logger.warning(f"[115] JSON解析失败: {e}, 响应: {content}")
            return {
                "state": False,
                "code": getattr(response, "status_code", 500),
                "error": "响应解析失败，可能Cookie已失效或被限流",
            }

    def _fake_error(self, msg: str = "request error") -> Dict:
        return {"state": False, "code": 500, "error": msg}

    # ----------------------------------------------------------------
    #  二维码扫码登录（qrcodeapi.115.com）
    # ----------------------------------------------------------------

    @classmethod
    def _normalize_qrcode_client_type(cls, client_type: Optional[str]) -> str:
        val = str(client_type or "web").strip().lower()
        return val if val in cls.QRCODE_CLIENT_TYPES else "web"

    @classmethod
    def start_qrcode_auth(
        cls,
        config: Optional[Dict[str, Any]] = None,
        *,
        client_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """获取 115 官方扫码登录 token 并在本地渲染二维码 SVG。"""
        app_name = cls._normalize_qrcode_client_type(client_type)
        try:
            resp = requests.get(
                f"{cls.QRCODE_API_URL}/api/1.0/web/1.0/token/",
                headers={"User-Agent": cls.USER_AGENT},
                timeout=15,
            )
            payload = resp.json()
        except Exception as exc:
            logger.error("[115] 获取登录二维码失败: %s", exc)
            return {"success": False, "message": f"获取 115 二维码失败: {exc}"}

        if not isinstance(payload, dict) or not payload.get("state"):
            msg = str((payload or {}).get("message") or (payload or {}).get("error") or "获取 115 二维码失败")
            return {"success": False, "message": msg}

        data = payload.get("data") or {}
        uid = str(data.get("uid") or "").strip()
        ts = str(data.get("time") or "").strip()
        sign = str(data.get("sign") or "").strip()
        qr_text = str(data.get("qrcode") or "").strip()
        if not uid or not ts or not sign or not qr_text:
            return {"success": False, "message": "115 返回的二维码参数不完整"}

        from app.utils.qrcode_svg import render_qrcode_data_uri

        qr_image = render_qrcode_data_uri(qr_text)
        return {
            "success": True,
            "data": {
                "status": "NEW",
                "message": "请使用 115 App 扫描二维码",
                "qrcode_url": qr_image,
                "qrcode_image": qr_image,
                "qrcode_text": qr_text,
                "client_type": app_name,
                "_session_meta": {
                    "uid": uid,
                    "time": ts,
                    "sign": sign,
                    "client_type": app_name,
                },
            },
        }

    @classmethod
    def poll_qrcode_auth(cls, session_meta: Optional[Dict[str, Any]] = None, *, timeout: float = 3.5) -> Dict[str, Any]:
        """轮询 115 二维码状态，确认后按选定端型换取完整 Cookie（D-32：短超时避免长轮询占满连接池）。"""
        meta = dict(session_meta or {})
        uid = str(meta.get("uid") or "").strip()
        ts = str(meta.get("time") or "").strip()
        sign = str(meta.get("sign") or "").strip()
        app_name = cls._normalize_qrcode_client_type(meta.get("client_type"))
        if not uid or not ts or not sign:
            return {"success": False, "message": "115 扫码会话参数缺失"}

        read_timeout = min(max(float(timeout or 3.5), 1.0), 10.0)
        try:
            resp = requests.get(
                f"{cls.QRCODE_API_URL}/get/status/",
                params={
                    "uid": uid,
                    "time": ts,
                    "sign": sign,
                    "_": str(int(time.time() * 1000)),
                },
                headers={"User-Agent": cls.USER_AGENT},
                timeout=(min(2.5, read_timeout), read_timeout),
            )
            payload = resp.json()
        except requests.Timeout:
            if str(meta.get("_last_status") or "").strip().upper() == "SCANED":
                return {
                    "success": True,
                    "data": {"status": "SCANED", "message": "已扫码，请在 115 App 确认登录", "client_type": app_name},
                }
            return {
                "success": True,
                "data": {"status": "NEW", "message": "等待扫码", "client_type": app_name},
            }
        except Exception as exc:
            logger.warning("[115] 查询扫码状态异常: %s", exc)
            return {"success": False, "message": f"查询 115 扫码状态失败: {exc}"}

        if not isinstance(payload, dict):
            return {"success": False, "message": "115 扫码状态响应格式异常"}

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        if not payload.get("state"):
            code = payload.get("code")
            if str(code) in ("40199002", "-1"):
                return {
                    "success": True,
                    "data": {"status": "EXPIRED", "message": "二维码已过期，请重新获取", "client_type": app_name},
                }
            return {
                "success": True,
                "data": {
                    "status": "NEW",
                    "message": str(payload.get("message") or "等待扫码"),
                    "client_type": app_name,
                },
            }

        raw_status = data.get("status")
        if raw_status == 0 or raw_status is None:
            return {
                "success": True,
                "data": {"status": "NEW", "message": "等待扫码", "client_type": app_name},
            }
        if raw_status == 1:
            return {
                "success": True,
                "data": {"status": "SCANED", "message": "已扫码，请在 115 App 确认登录", "client_type": app_name},
            }
        if raw_status == -1:
            return {
                "success": True,
                "data": {"status": "EXPIRED", "message": "二维码已过期，请重新获取", "client_type": app_name},
            }
        if raw_status == -2:
            return {
                "success": True,
                "data": {"status": "CANCELED", "message": "已取消登录", "client_type": app_name},
            }
        if raw_status == 2:
            try:
                login_resp = requests.post(
                    f"{cls.PASSPORTAPI_URL}/app/1.0/{app_name}/1.0/login/qrcode/",
                    data={"account": uid, "app": app_name},
                    headers={"User-Agent": cls.USER_AGENT},
                    timeout=15,
                )
                login_payload = login_resp.json()
            except Exception as exc:
                logger.error("[115] 换取扫码 Cookie 失败: %s", exc)
                return {"success": False, "message": f"换取 115 Cookie 失败: {exc}"}

            if not isinstance(login_payload, dict) or not login_payload.get("state"):
                msg = str((login_payload or {}).get("message") or (login_payload or {}).get("error") or "换取 115 Cookie 失败")
                return {"success": False, "message": msg}

            login_data = login_payload.get("data") or {}
            cookie_obj = login_data.get("cookie") if isinstance(login_data.get("cookie"), dict) else {}
            parts = []
            for key in ("UID", "CID", "SEID", "KID"):
                val = str(cookie_obj.get(key) or "").strip()
                if val:
                    parts.append(f"{key}={val}")
            for key, val in cookie_obj.items():
                if key in ("UID", "CID", "SEID", "KID"):
                    continue
                sval = str(val or "").strip()
                if sval:
                    parts.append(f"{key}={sval}")
            cookie_str = "; ".join(parts)
            if not cookie_str:
                return {"success": False, "message": "115 登录成功但未返回 Cookie"}
            return {
                "success": True,
                "data": {
                    "status": "CONFIRMED",
                    "message": "扫码成功，已获取 115 Cookie",
                    "cookie": cookie_str,
                    "client_type": app_name,
                    "config_patch": {"cookie": cookie_str},
                },
            }

        return {
            "success": True,
            "data": {
                "status": "NEW",
                "message": str(data.get("msg") or "等待扫码"),
                "client_type": app_name,
            },
        }

    # ----------------------------------------------------------------
    #  账户相关
    # ----------------------------------------------------------------

    def init(self) -> Any:
        """初始化账户，验证 cookie"""
        account_info = self.get_account_info()
        if account_info:
            self.is_active = True
            self.nickname = account_info.get("user_name", f"115用户{self.index}")
            return account_info
        return False

    def get_account_info(self) -> Any:
        """获取账户信息"""
        try:
            resp = self._request(
                self.auth_session,
                "GET",
                f"{self.PASSPORTAPI_URL}/app/1.0/web/26.0/user/base_info?_t=", timeout=15
            )
            data = self._safe_json(resp)
            if data.get("state"):
                return data.get("data", {})
            return False
        except Exception as e:
            logger.error(f"[115] get_account_info error: {e}")
            return False

    def get_account_config(self) -> Dict[str, Any]:
        """获取115账户配置/容量信息"""
        account_info = self.get_account_info() or {}
        member_data = account_info if isinstance(account_info, dict) else None


        nickname = (
            member_data.get("user_name")
            or self.nickname
            or f"115用户{self.index}"
        )
        if nickname:
            self.nickname = nickname

        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": nickname,
            "username": nickname,
            "used_space": int(member_data.get("size_used_raw")) if isinstance(member_data, dict) else None,
            "total_space": int(member_data.get("size_total_raw")) if isinstance(member_data, dict) else None,
            "member_type": '',
            "member_status": {},
            "raw": {
                "account_info": account_info or None,
                "member_info": member_data,
            },
        }

    def export_runtime_config(self) -> dict[str, Any]:
        config = dict(self.config or {})
        config["cookie"] = str(self.cookie or "")
        return self.normalize_config(config)

    # ----------------------------------------------------------------
    #  分享浏览（使用空 session，不携带用户 cookie）
    # ----------------------------------------------------------------

    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        """
        获取分享信息。
        pwd_id  = share_code
        passcode = receive_code
        使用独立空 session 访问，不携带用户 cookie。
        """
        share_session = self._create_share_session(pwd_id, passcode)
        url = (
            f"{self.WEB_URL}/webapi/share/snap"
            f"?share_code={pwd_id}&offset=0&limit=20&asc=0"
            f"&cid=0&receive_code={passcode}&format=json"
        )
        try:
            resp = self._request(share_session, "GET", url, timeout=15)
            data = self._safe_json(resp)
            if data.get("data", {}).get("shareinfo",{}).get("forbid_reason"):
                return {
                "status": 400,
                "code": 1,
                "message": data.get("data", {}).get("shareinfo",{}).get("forbid_reason","分享链接无效或已失效"),
            }
            if data.get("state") and data.get("data", {}).get("list"):
                return {
                    "status": 200,
                    "code": 0,
                    "data": {
                        "stoken": f"{pwd_id}:{passcode}",
                        "share_code": pwd_id,
                        "receive_code": passcode,
                    },
                    "message": "success",
                }
            return {
                "status": 400,
                "code": 1,
                "message": data.get("error", "分享链接无效或已失效"),
            }
        except Exception as e:
            return {"status": 500, "code": 1, "message": f"网络异常: {e}"}

    def get_detail(
        self,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        _fetch_share: int = 0,
        fetch_share_full_path: int = 0,
    ) -> Dict:
        """
        获取分享文件详情。
        使用独立空 session 访问，不携带用户 cookie。
        """
        parts = stoken.split(":") if stoken else [pwd_id, ""]
        share_code = parts[0]
        receive_code = parts[1] if len(parts) > 1 else ""
        cid = pdir_fid if pdir_fid and str(pdir_fid) != "0" else ""

        share_session = self._create_share_session(share_code, receive_code)

        # 当请求了完整路径且 cid 不为根时，通过 BFS 解析路径
        full_path = []
        if cid and fetch_share_full_path:
            full_path = self._resolve_share_path(
                share_session, share_code, receive_code, cid
            )

        list_merge = []
        offset = 0
        limit = 50

        while True:
            url = (
                f"{self.WEB_URL}/webapi/share/snap"
                f"?share_code={share_code}&offset={offset}&limit={limit}"
                f"&asc=0&cid={cid}&receive_code={receive_code}&format=json"
            )
            try:
                resp = self._request(share_session, "GET", url, timeout=15)
                data = self._safe_json(resp)
                if not data.get("state"):
                    return {
                        "code": 1,
                        "message": data.get("error", "获取分享信息失败"),
                        "data": {"list": []},
                    }
                file_list = data.get("data", {}).get("list", [])
                if not file_list:
                    break
                for item in file_list:
                    list_merge.append(self._convert_share_item(item))
                if len(file_list) < limit:
                    break
                offset += limit
            except Exception as e:
                return {
                    "code": 1,
                    "message": f"获取分享详情失败: {e}",
                    "data": {"list": []},
                }

        return {
            "code": 0,
            "message": "success",
            "data": {
                "list": list_merge,
                "full_path": full_path,
            },
            "metadata": {"_total": len(list_merge)},
        }

    def _resolve_share_path(
        self,
        share_session,
        share_code: str,
        receive_code: str,
        target_cid: str,
        max_depth: int = 5,
    ) -> List[Dict]:
        """
        在分享目录树中 BFS 查找 target_cid 的完整路径。
        返回格式与 Quark full_path 一致: [{"fid": "...", "file_name": "..."}]
        """
        target_cid = str(target_cid)
        # queue 每项: (当前目录cid, 已累计的路径列表)
        queue = [("", [])]

        for _ in range(max_depth):
            next_queue = []
            for current_cid, current_path in queue:
                offset = 0
                limit = 50
                while True:
                    url = (
                        f"{self.WEB_URL}/webapi/share/snap"
                        f"?share_code={share_code}&offset={offset}&limit={limit}"
                        f"&asc=0&cid={current_cid}"
                        f"&receive_code={receive_code}&format=json"
                    )
                    try:
                        resp = self._request(share_session, "GET", url, timeout=15)
                        data = self._safe_json(resp)
                        if not data.get("state"):
                            break
                        file_list = data.get("data", {}).get("list", [])
                        if not file_list:
                            break
                        for item in file_list:
                            is_dir = "fid" not in item
                            if not is_dir:
                                continue
                            item_cid = str(item.get("cid", ""))
                            item_name = item.get("n", "")
                            new_path = current_path + [
                                {"fid": item_cid, "file_name": item_name}
                            ]
                            if item_cid == target_cid:
                                return new_path
                            next_queue.append((item_cid, new_path))
                        if len(file_list) < limit:
                            break
                        offset += limit
                    except Exception as exc:
                        logger.debug("[115] _resolve_share_path 分页中断: %s", exc)
                        break
            if not next_queue:
                break
            queue = next_queue

        logger.warning(
            f"[115] _resolve_share_path: 未找到 cid={target_cid}，"
            f"深度限制={max_depth}"
        )
        return []

    # ----------------------------------------------------------------
    #  用户网盘操作（使用带 cookie 的 auth_session）
    # ----------------------------------------------------------------

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        """列出用户网盘目录内容"""
        list_merge = []
        offset = 0
        limit = 1000

        while True:
            params = {
                "aid": 1,
                "cid": pdir_fid if pdir_fid else "0",
                "o": "user_ptime",
                "asc": 1,
                "offset": offset,
                "show_dir": 1,
                "limit": limit,
                "type": 0,
                "format": "json",
                "star": 0,
                "suffix": "",
                "natsort": 0,
                "snap": 0,
                "record_open_time": 1,
                "fc_mix": 0,
            }
            try:
                resp = self._request(
                    self.auth_session,
                    "GET",
                    f"{self.API_URL}/files",
                    params=params,
                    timeout=15,
                )
                data = self._safe_json(resp)
                if not data.get("state"):
                    return {
                        "code": 1,
                        "message": data.get("error", "获取目录列表失败"),
                        "data": {"list": []},
                    }
                file_list = data.get("data", [])
                if not file_list:
                    break
                for item in file_list:
                    list_merge.append(self._convert_dir_item(item))
                # max_items 限量：达到上限后提前终止分页
                if max_items > 0 and len(list_merge) >= max_items:
                    list_merge = list_merge[:max_items]
                    break
                if len(file_list) < limit:
                    break
                offset += limit
            except Exception as e:
                return {
                    "code": 1,
                    "message": f"获取目录失败: {e}",
                    "data": {"list": []},
                }
        logger.debug(f"[115] ls_dir result: {len(list_merge)} items")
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
        file_names: List[str] = None,
    ) -> Dict:
        """
        转存文件到指定目录。
        转存需要先访问分享页建立 session，再携带用户 cookie 执行 receive。
        转存后通过列目录获取新文件的真实 ID，并按文件名建立映射。

        Args:
            fid_list: 原始文件 fid 列表
            fid_token_list: 分享 token 列表
            to_pdir_fid: 目标目录 fid
            pwd_id: 分享 ID
            stoken: 分享 token
            file_names: 原始文件名列表（用于按文件名匹配新 fid）

        Returns:
            包含 save_as_top_fids（按 file_names 顺序排列的新 fid 列表）
        """
        parts = stoken.split(":") if stoken else [pwd_id, ""]
        share_code = parts[0]
        receive_code = parts[1] if len(parts) > 1 else ""

        # --- 记录转存前目标目录的文件列表 ---
        before_items = self.snapshot_dest_dir_items(to_pdir_fid if to_pdir_fid else "0", max_items=1000)

        # --- 创建转存专用 session ---
        save_session = requests.Session()
        save_session.headers.update({
            "User-Agent": self.USER_AGENT,
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Origin": self.WEB_URL,
            "Referer": f"{self.WEB_URL}/s/{share_code}?password={receive_code}&",
        })
        # 先访问分享页获取 session cookie
        try:
            self._request(
                save_session,
                "GET",
                f"{self.WEB_URL}/s/{share_code}?password={receive_code}&",
                timeout=15,
            )
        except Exception as e:
            return {
                "code": 1,
                "message": f"访问分享页面失败: {e}",
                "data": {},
            }
        # 注入用户 cookie（转存需要登录态）
        for kv in self.cookie.split(";"):
            kv = kv.strip()
            if "=" in kv:
                k, v = kv.split("=", 1)
                save_session.cookies.set(k.strip(), v.strip())

        # --- 执行转存 ---
        url = f"{self.WEB_URL}/webapi/share/receive"
        data = {
            "cid": to_pdir_fid if to_pdir_fid else "0",
            "share_code": share_code,
            "receive_code": receive_code,
            "file_id": ",".join(fid_token_list),
        }
        logger.info(f"[115] receive: {url}, file_id={data['file_id']}")
        errors = []
        try:
            resp = self._request(save_session, "POST", url, data=data, timeout=30)
            result = self._safe_json(resp)
            logger.info(f"[115] receive resp: {result}")
            if not result.get("state"):
                errors.append(result.get("error", "转存失败"))
        except Exception as e:
            errors.append(str(e))

        if errors:
            return {"code": 1, "message": "; ".join(errors), "data": {}}

        saved_fids = self.align_saved_fids_from_dir(
            to_pdir_fid if to_pdir_fid else "0",
            file_names,
            before_items=before_items,
            max_items=1000,
            timeout_seconds=15,
            interval_seconds=1,
            accept_partial_best=True,
        ) if file_names else []

        logger.info(f"[115] 按顺序返回 fids: {saved_fids}")

        return {
            "code": 0,
            "message": "success",
            "data": {
                "task_id": f"115_sync_{int(time.time())}",
                "save_as_top_fids": saved_fids,
                "_sync": True,
            },
        }

    def query_task(self, task_id: str) -> Dict:
        """
        查询任务状态。
        115 的转存是同步的，直接返回成功。
        """
        return {
            "status": 200,
            "code": 0,
            "data": {
                "status": 2,
                "task_title": "转存文件",
                "save_as": {"save_as_top_fids": []},
            },
            "message": "success",
        }

    def mkdir(self, dir_path: str) -> Dict:
        """创建目录"""
        normalized_path = re.sub(r"/{2,}", "/", f"/{str(dir_path or '').strip('/')}")
        if normalized_path == "/":
            return {
                "code": 0,
                "message": "success",
                "data": {
                    "fid": "0",
                    "file_name": "/",
                },
            }

        parts = [part for part in normalized_path.strip("/").split("/") if part]
        current_cid = "0"
        current_path = ""
        try:
            for part in parts:
                current_path = f"{current_path}/{part}" if current_path else f"/{part}"
                listing = self.ls_dir(current_cid, max_items=0)
                if listing.get("code") != 0:
                    return {"code": 1, "message": listing.get("message", "获取目录列表失败")}

                existing_dir = next(
                    (
                        item for item in listing.get("data", {}).get("list", [])
                        if item.get("dir") and item.get("file_name") == part
                    ),
                    None,
                )
                if existing_dir and existing_dir.get("fid"):
                    current_cid = str(existing_dir["fid"])
                    continue

                data = {"pid": current_cid, "cname": part}
                resp = self._request(
                    self.auth_session,
                    "POST",
                    f"{self.API_URL}/files/add",
                    data=data,
                    timeout=15,
                )
                result = self._safe_json(resp)
                if result.get("state"):
                    current_cid = str(result.get("cid") or result.get("file_id") or "")
                    if current_cid:
                        continue

                # 目录可能是并发创建成功，或接口成功但未返回 cid，重新按当前层路径解析一次
                existing = self.get_fids([current_path])
                if existing and existing[0].get("fid"):
                    current_cid = str(existing[0]["fid"])
                    continue

                return {"code": 1, "message": result.get("error", "创建目录失败")}

            return {
                "code": 0,
                "message": "success",
                "data": {
                    "fid": current_cid,
                    "file_name": parts[-1],
                },
            }
        except Exception as e:
            return {"code": 1, "message": f"创建目录失败: {e}"}

    def rename(self, fid: str, file_name: str) -> Dict:
        """重命名文件"""
        data = {f"files_new_name[{fid}]": file_name}
        try:
            resp = self._request(
                self.auth_session,
                "POST",
                f"{self.API_URL}/files/batch_rename",
                data=data,
                timeout=15,
            )
            result = self._safe_json(resp)
            if result.get("state"):
                return {"code": 0, "message": "success"}
            return {"code": 1, "message": result.get("error", "重命名失败")}
        except Exception as e:
            return {"code": 1, "message": f"重命名失败: {e}"}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        """D-43: 115 网盘真实批量移动文件（POST https://webapi.115.com/files/move，pid + fid[i]）。"""
        cleaned_fids = [str(fid).strip() for fid in (fids or []) if str(fid).strip()]
        if not cleaned_fids:
            return {"code": 1, "message": "缺少待移动文件 fid"}
        target_pid = str(to_pdir_fid or "").strip()
        if not target_pid:
            return {"code": 1, "message": "目标目录 pid 不能为空"}

        chunk_size = 200
        last_result: Dict[str, Any] = {}
        try:
            for offset in range(0, len(cleaned_fids), chunk_size):
                batch = cleaned_fids[offset : offset + chunk_size]
                data: Dict[str, str] = {"pid": target_pid}
                for i, fid in enumerate(batch):
                    data[f"fid[{i}]"] = fid
                resp = self._request(
                    self.auth_session,
                    "POST",
                    f"{self.API_URL}/files/move",
                    data=data,
                    timeout=15,
                )
                result = self._safe_json(resp)
                last_result = result if isinstance(result, dict) else {}
                if not last_result.get("state"):
                    err_msg = (
                        last_result.get("error")
                        or last_result.get("message")
                        or last_result.get("errMsg")
                        or f"移动失败（errno={last_result.get('errno', 'unknown')}）"
                    )
                    return {"code": 1, "message": str(err_msg), "data": last_result}
            return {"code": 0, "message": "success", "data": last_result}
        except Exception as e:
            return {"code": 1, "message": f"移动失败: {e}"}

    def delete(self, filelist: List[str]) -> Dict:
        """删除文件"""
        data = {"pid": "0"}
        for i, fid in enumerate(filelist):
            data[f"fid[{i}]"] = fid
        try:
            resp = self._request(
                self.auth_session,
                "POST",
                f"{self.API_URL}/rb/delete",
                data=data,
                timeout=15,
            )
            result = self._safe_json(resp)
            if result.get("state"):
                return {
                    "code": 0,
                    "message": "success",
                    "data": {"task_id": f"115_delete_{int(time.time())}"},
                }
            return {"code": 1, "message": result.get("error", "删除失败")}
        except Exception as e:
            return {"code": 1, "message": f"删除失败: {e}"}

    # ----------------------------------------------------------------
    #  回收站列表 / 还原 / 彻底清空（对齐 SheltonZhu/115driver & p115client）
    # ----------------------------------------------------------------

    def recycle_list(self, page: int = 1, size: int = 30) -> List[Dict[str, Any]]:
        """列出 115 回收站记录（GET https://webapi.115.com/rb?aid=7&cid=0&format=json）。"""
        p = max(1, int(page or 1))
        ps = max(1, min(100, int(size or 30)))
        offset = (p - 1) * ps
        resp = self._request(
            self.auth_session,
            "GET",
            f"{self.API_URL}/rb",
            params={
                "aid": "7",
                "cid": "0",
                "format": "json",
                "offset": str(offset),
                "limit": str(ps),
            },
            timeout=15,
        )
        result = self._safe_json(resp)
        if not isinstance(result, dict):
            return []
        if result.get("state") is False:
            err_msg = str(result.get("error") or result.get("message") or "获取 115 回收站列表失败")
            raise RuntimeError(err_msg)
        raw_data = result.get("data")
        if isinstance(raw_data, dict):
            raw_items = raw_data.get("list") or raw_data.get("data") or []
        elif isinstance(raw_data, list):
            raw_items = raw_data
        else:
            raw_items = []

        from datetime import datetime, timezone

        items: List[Dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            rid = str(raw.get("id") or raw.get("rid") or "").strip()
            if not rid:
                continue
            try:
                sz = int(float(raw.get("file_size") or 0))
            except (TypeError, ValueError):
                sz = 0
            try:
                dtime = int(float(raw.get("dtime") or 0))
            except (TypeError, ValueError):
                dtime = 0
            deleted_at = (
                datetime.fromtimestamp(dtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")
                if dtime > 0
                else None
            )
            # 115 回收站条目：type=="2" 通常为文件夹，或无 file_size/无扩展名时参考 type 字段
            is_dir = str(raw.get("type") or "") == "2" or bool(raw.get("is_dir"))
            items.append(
                {
                    "record_id": rid,
                    "fid": rid,
                    "file_name": str(raw.get("file_name") or rid),
                    "size": sz,
                    "dir": is_dir,
                    "parent_id": str(raw.get("cid") or ""),
                    "parent_name": str(raw.get("parent_name") or ""),
                    "dtime": dtime,
                    "deleted_at": deleted_at,
                }
            )
        return items

    def recycle_restore(self, record_list: List[str]) -> Dict[str, Any]:
        """还原 115 回收站记录（POST https://webapi.115.com/rb/revert，rid[i]）。"""
        cleaned = [str(rid).strip() for rid in (record_list or []) if str(rid).strip()]
        if not cleaned:
            return {"code": 1, "message": "缺少待还原的回收站记录 ID"}
        last_result: Dict[str, Any] = {}
        try:
            for offset in range(0, len(cleaned), 100):
                batch = cleaned[offset : offset + 100]
                data = {f"rid[{i}]": rid for i, rid in enumerate(batch)}
                resp = self._request(
                    self.auth_session,
                    "POST",
                    f"{self.API_URL}/rb/revert",
                    data=data,
                    timeout=15,
                )
                result = self._safe_json(resp)
                last_result = result if isinstance(result, dict) else {}
                if not last_result.get("state"):
                    err_msg = str(last_result.get("error") or last_result.get("message") or "115 回收站还原失败")
                    return {"code": 1, "message": err_msg, "data": last_result}
            return {"code": 0, "message": "success", "data": last_result}
        except Exception as e:
            return {"code": 1, "message": f"115 回收站还原失败: {e}"}

    def recycle_clean(
        self,
        record_ids: Optional[List[str]] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]:
        """彻底清理/清空 115 回收站（POST https://webapi.115.com/rb/secret_del，tid + password）。

        - `record_ids` 非空时分批按 `tid=id1,id2,...` 仅彻底删除指定条目；
        - `record_ids` 为 None/空时传 `tid=""` 清空整个回收站；
        - `password` 为 6 位 115 安全密钥；未填写时按 p115client 约定传 `"000000"`（115 关闭安全密钥校验时直接通过）。
        """
        raw_pwd = str(password if password is not None else (self.config or {}).get("recycle_password") or "").strip()
        pwd_param = f"{raw_pwd:>06}" if raw_pwd else "000000"
        cleaned = [str(rid).strip() for rid in (record_ids or []) if str(rid).strip()]
        batches: List[str] = (
            [",".join(cleaned[i : i + 100]) for i in range(0, len(cleaned), 100)]
            if cleaned
            else [""]
        )
        last_result: Dict[str, Any] = {}
        try:
            for tid_val in batches:
                resp = self._request(
                    self.auth_session,
                    "POST",
                    f"{self.API_URL}/rb/secret_del",
                    data={"tid": tid_val, "password": pwd_param},
                    timeout=20,
                )
                result = self._safe_json(resp)
                last_result = result if isinstance(result, dict) else {}
                if not last_result.get("state"):
                    err_msg = str(
                        last_result.get("error")
                        or last_result.get("message")
                        or last_result.get("errMsg")
                        or f"115 回收站清空失败（errno={last_result.get('errno', 'unknown')}）"
                    )
                    if any(tok in err_msg for tok in ("密码", "密钥", "password", "验证")):
                        err_msg += "（请在 115 账号设置中填写 6 位「回收站安全密钥」，或在 115 App【账号安全 → 安全密钥】中关闭清空回收站校验）"
                    return {"code": 1, "message": err_msg, "data": last_result}
            return {"code": 0, "message": "success", "cleaned_count": len(cleaned), "empty_all": not cleaned, "data": last_result}
        except Exception as e:
            return {"code": 1, "message": f"115 回收站清空失败: {e}"}

    # ----------------------------------------------------------------
    #  路径/文件 ID 解析
    # ----------------------------------------------------------------

    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        """根据路径获取文件 ID（需逐级遍历目录）"""
        results = []
        for path in file_paths:
            path = path.strip("/")
            if not path:
                results.append({"file_path": "/", "fid": "0"})
                continue

            parts = path.split("/")
            current_cid = "0"
            found = True
            for part in parts:
                if not part:
                    continue
                dir_list = self.ls_dir(current_cid)
                if dir_list.get("code") != 0:
                    found = False
                    break
                target = None
                for item in dir_list.get("data", {}).get("list", []):
                    if item.get("file_name") == part:
                        target = item
                        break
                if target:
                    current_cid = target.get("fid", "0")
                else:
                    found = False
                    break
            if found:
                results.append({"file_path": f"/{path}", "fid": current_cid})
        return results

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """
        解析 115 分享链接。
        支持域名: 115.com, 115cdn.com, anxia.com
        """
        match_code = re.search(r"(?:115|anxia|115cdn)\.com/s/([^?#\s&]+)", url)
        share_code = match_code.group(1) if match_code else None
        pdir_fid = 0

        # 提取密码
        passcode = ""
        match_pwd = re.search(r"password=([^&#\s]+)", url)
        if match_pwd:
            passcode = match_pwd.group(1)
        else:
            match_hash = re.search(r"#([^&#\s/]+)", url)
            if match_hash:
                passcode = match_hash.group(1)

        # 提取子目录 ID（去除可能的尾部参数）
        if "#/list/share/" in url:
            raw_fid = url.split("#/list/share/")[-1]
            match_fid = re.match(r"(\w+)", raw_fid)
            if match_fid:
                pdir_fid = match_fid.group(1)

        return share_code, passcode, pdir_fid, []

    # ----------------------------------------------------------------
    #  数据转换工具
    # ----------------------------------------------------------------

    def _convert_share_item(self, item: Dict) -> Dict:
        """
        将 115 分享文件项转换为统一格式。
        115 share/snap API 数据结构：
          - 文件夹: cid=自身ID, n=名称, fc=内含文件数, 无 fid 字段
          - 文件:   fid=自身ID, cid=父文件夹ID, n=名称, s=大小, ico=类型
        """
        is_dir = "fid" not in item
        if is_dir:
            own_id = str(item.get("cid", ""))
        else:
            own_id = str(item.get("fid", ""))
        return {
            "fid": own_id,
            "file_name": item.get("n", ""),
            "file_type": 0 if is_dir else 1,
            "dir": bool(is_dir),
            "size": item.get("s", 0),
            "updated_at": int(item.get("t", 0))*1000,
            "share_fid_token": own_id,
            "obj_category": self._get_category(item.get("ico", "")),
        }

    def _convert_dir_item(self, item: Dict) -> Dict:
        """
        将 115 用户目录项转换为统一格式。
        115 /files API 数据结构：
          - 文件夹: cid=自身ID, n=名称, fc=内含文件数, 无 fid 字段
          - 文件:   fid=自身ID, cid=父文件夹ID, n=名称, s=大小, ico=类型
        """
        is_dir = "fid" not in item
        if is_dir:
            own_id = str(item.get("cid", ""))
        else:
            own_id = str(item.get("fid", ""))
        return {
            "fid": own_id,
            "file_name": item.get("n", ""),
            "file_type": 0 if is_dir else 1,
            "dir": bool(is_dir),
            "size": int(item.get("s", 0)),
            "updated_at": item.get("t", 0) if '-' in item.get("t", 0) else int(item.get("t", 0))*1000 ,
            "obj_category": self._get_category(item.get("ico", "")),
            "pickcode": str(item.get("pc") or ""),
        }

    def _lookup_pickcode_by_fid(self, file_id: str) -> str:
        """根据 115 文件 fid 反查 pick_code（供 /dl2/115 缓存 fid 命中时直取直链）。"""
        fid = str(file_id or "").strip()
        if not fid:
            return ""
        resp = self._request(
            self.auth_session,
            "GET",
            f"{self.API_URL}/files/get_info",
            params={"file_id": fid},
            timeout=15,
        )
        data = self._safe_json(resp)
        if isinstance(data, dict) and data.get("state"):
            info = data.get("data")
            if isinstance(info, list) and info:
                info = info[0]
            if isinstance(info, dict):
                pc = str(info.get("pick_code") or info.get("pc") or "").strip()
                if pc:
                    return pc
        return ""

    def get_download_url_by_fid(self, file_id: str, user_agent: str = "", *, pickcode: str = "") -> str:
        """v2.30.0: 获取 115 网盘 UA 绑定直链（proapi.115.com/app/chrome/downurl + m115 加解密，失败回退 Android 接口）。"""
        pc = str(pickcode or "").strip()
        if not pc:
            pc = self._lookup_pickcode_by_fid(file_id)
        if not pc:
            raise RuntimeError(f"115 未找到文件 pick_code（fid={file_id}）")

        ua = str(user_agent or "").strip() or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        key = os.urandom(16)
        endpoints = [
            ("https://proapi.115.com/app/chrome/downurl", json.dumps({"pickcode": pc}, separators=(",", ":")).encode("utf-8")),
            ("https://proapi.115.com/android/2.0/ufile/download", json.dumps({"pick_code": pc}, separators=(",", ":")).encode("utf-8")),
        ]
        last_err = ""
        for endpoint, raw_params in endpoints:
            try:
                encoded = m115_encode(raw_params, key)
                resp = self._request(
                    self.auth_session,
                    "POST",
                    endpoint,
                    params={"t": str(int(time.time()))},
                    data={"data": encoded},
                    headers={"User-Agent": ua},
                    timeout=20,
                )
                payload = self._safe_json(resp)
                if not isinstance(payload, dict) or not payload.get("state"):
                    last_err = str((payload or {}).get("msg") or (payload or {}).get("error") or "115 downurl 返回失败")
                    continue
                enc_data = str(payload.get("data") or "").strip()
                if not enc_data:
                    last_err = "115 downurl 缺少加密 data"
                    continue
                decoded_bytes = m115_decode(enc_data, key)
                decoded_obj = json.loads(decoded_bytes.decode("utf-8", errors="ignore"))
                if isinstance(decoded_obj, dict):
                    # chrome/downurl 返回 {fid: {file_name, file_size, url: {url: "..."}}}
                    if "url" in decoded_obj:
                        u_obj = decoded_obj.get("url")
                        direct = str(u_obj.get("url") if isinstance(u_obj, dict) else (u_obj or "")).strip()
                        if direct:
                            return direct
                    for item in decoded_obj.values():
                        if not isinstance(item, dict):
                            continue
                        u_obj = item.get("url")
                        if isinstance(u_obj, dict):
                            direct = str(u_obj.get("url") or "").strip()
                            if direct:
                                return direct
                        elif isinstance(u_obj, str) and u_obj.strip():
                            return u_obj.strip()
                last_err = "115 downurl 解密后未包含有效直链"
            except Exception as exc:
                last_err = str(exc)
                logger.debug("[115] downurl endpoint=%s failed: %s", endpoint, exc)
        raise RuntimeError(last_err or f"115 获取直链失败（fid={file_id}）")

    def resolve_download_by_path(self, file_path: str, user_agent: str = "") -> Dict[str, Any]:
        """v2.30.0: 按网盘绝对路径定位 115 文件并获取绑定播放器 UA 的直链（供自研 /dl2/115/ 调用）。"""
        normalized = re.sub(r"/{2,}", "/", f"/{str(file_path or '').strip()}").rstrip("/")
        if normalized in ("", "/"):
            raise RuntimeError("目标路径为根目录，非可播放文件")
        segments = [seg for seg in normalized.split("/") if seg]
        parent_cid = "0"
        target_item: Optional[Dict[str, Any]] = None
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            listing = self.ls_dir(parent_cid, max_items=0)
            if int((listing or {}).get("code", 1)) != 0:
                raise RuntimeError(str((listing or {}).get("message") or "115 列目录失败"))
            items = (((listing or {}).get("data") or {}).get("list") or [])
            matched = next((it for it in items if str(it.get("file_name") or "") == seg), None)
            if matched is None:
                raise RuntimeError(f"路径不存在：{normalized}")
            if not is_last:
                if not matched.get("dir"):
                    raise RuntimeError(f"路径段是文件非目录：{seg}")
                parent_cid = str(matched.get("fid") or "0")
            else:
                if matched.get("dir"):
                    raise RuntimeError(f"目标路径为目录：{normalized}")
                target_item = matched
        if not target_item:
            raise RuntimeError(f"路径不存在：{normalized}")
        fid = str(target_item.get("fid") or "")
        pc = str(target_item.get("pickcode") or "")
        url = self.get_download_url_by_fid(fid, user_agent=user_agent, pickcode=pc)
        return {"fid": fid, "url": url, "file_name": str(target_item.get("file_name") or ""), "pickcode": pc}

    @staticmethod
    def _get_category(ico: str) -> str:
        """根据图标类型判断文件类别"""
        if not ico:
            return ""
        ico = ico.lower()
        categories = {
            "video": {"mp4", "mkv", "avi", "mov", "wmv", "flv", "rmvb", "ts"},
            "audio": {"mp3", "wav", "flac", "aac", "ogg"},
            "image": {"jpg", "jpeg", "png", "gif", "bmp", "webp"},
            "doc": {"doc", "docx", "pdf", "txt", "xls", "xlsx", "ppt", "pptx"},
            "archive": {"zip", "rar", "7z", "tar", "gz"},
        }
        for cat, exts in categories.items():
            if ico in exts:
                return cat
        return ""

    # ── F-067 / D-39: 115 离线下载完整实现（支持 magnet / http / https / ed2k / ftp + 定时轮询 + 整理联动） ──
    supports_offline: bool = True
    offline_supported_schemes: tuple[str, ...] = ("magnet", "http", "https", "ed2k", "ftp")

    def _extract_uid_from_cookie(self) -> str:
        raw = str(self.auth_session.cookies.get("UID") or "")
        if not raw and self.cookie:
            m = re.search(r"(?:^|;\s*)UID=([^;\s]+)", self.cookie)
            if m:
                raw = m.group(1)
        if "_" in raw:
            return raw.split("_", 1)[0].strip()
        return raw.strip()

    def _fetch_offline_sign(self) -> tuple[str, str, str]:
        """获取 115 离线接口所需的 uid / sign / time。"""
        from app.core.http import DEFAULT_HTTP_TIMEOUT

        uid = self._extract_uid_from_cookie()
        resp = self.auth_session.get(
            "https://115.com/?ct=offline&ac=space",
            timeout=DEFAULT_HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json() if resp.text else {}
        sign = str((payload or {}).get("sign") or "").strip()
        ts = str((payload or {}).get("time") or int(time.time())).strip()
        if not uid:
            uid = str((payload or {}).get("uid") or "").strip()
        return uid, sign, ts

    def _resolve_or_create_offline_cid(self, save_dir: str) -> str:
        target = "/" + str(save_dir or "/离线下载").strip().strip("/")
        if target == "/":
            return "0"
        fids = self.get_fids([target])
        if fids and fids[0].get("fid"):
            return str(fids[0]["fid"])
        try:
            mk = self.mkdir(target)
            if isinstance(mk, dict):
                fid = str((mk.get("data") or {}).get("fid") or mk.get("cid") or mk.get("fid") or "").strip()
                if fid:
                    return fid
        except Exception as exc:
            logger.debug("115 离线目标目录创建跳过 %s: %s", target, exc)
        fids_after = self.get_fids([target])
        if fids_after and fids_after[0].get("fid"):
            return str(fids_after[0]["fid"])
        return "0"

    def submit_offline(self, urls: list[str], *, save_dir: str = "/离线下载") -> dict[str, Any]:
        from app.core.http import DEFAULT_HTTP_TIMEOUT

        clean_urls = [str(u or "").strip() for u in (urls or []) if str(u or "").strip()]
        if not clean_urls:
            raise ValueError("OFFLINE_SUBMIT_FAILED: 离线下载链接列表不能为空")
        wp_path_id = self._resolve_or_create_offline_cid(save_dir)
        uid, sign, ts = self._fetch_offline_sign()
        form: dict[str, Any] = {
            "wp_path_id": wp_path_id,
            "uid": uid,
            "sign": sign,
            "time": ts,
            "savepath": "",
        }
        if len(clean_urls) == 1:
            form["url"] = clean_urls[0]
            endpoint = "https://115.com/web/lixian/?ct=lixian&ac=add_task_url"
        else:
            for idx, u in enumerate(clean_urls):
                form[f"url[{idx}]"] = u
            endpoint = "https://115.com/web/lixian/?ct=lixian&ac=add_task_urls"

        resp = self.auth_session.post(endpoint, data=form, timeout=DEFAULT_HTTP_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json() if resp.text else {}
        if not isinstance(payload, dict) or not payload.get("state"):
            err = str((payload or {}).get("error_msg") or (payload or {}).get("errtype") or "115 离线提交失败")
            raise RuntimeError(f"OFFLINE_SUBMIT_FAILED: {err}")

        results = payload.get("result") or []
        first = results[0] if isinstance(results, list) and results else payload
        info_hash = str(first.get("info_hash") or payload.get("info_hash") or "").strip()
        if not info_hash:
            m = re.search(r"btih:([a-zA-Z0-9]{32,40})", clean_urls[0], re.IGNORECASE)
            info_hash = m.group(1).lower() if m else clean_urls[0]
        return {"task_id": info_hash, "wp_path_id": wp_path_id, "raw": payload}

    def list_offline(self) -> list[dict[str, Any]]:
        from app.core.http import DEFAULT_HTTP_TIMEOUT

        uid, sign, ts = self._fetch_offline_sign()
        resp = self.auth_session.post(
            "https://115.com/web/lixian/?ct=lixian&ac=task_lists",
            data={"page": 1, "uid": uid, "sign": sign, "time": ts},
            timeout=DEFAULT_HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json() if resp.text else {}
        tasks = payload.get("tasks") if isinstance(payload, dict) else []
        out: list[dict[str, Any]] = []
        for item in tasks or []:
            if not isinstance(item, dict):
                continue
            status_num = int(item.get("status", 0) or 0)
            pct = float(item.get("percentDone") or 0.0)
            if status_num == 2 or pct >= 100.0:
                state = "done"
            elif status_num < 0:
                state = "failed"
            elif status_num == 1:
                state = "running"
            else:
                state = "pending"
            out.append(
                {
                    "task_id": str(item.get("info_hash") or ""),
                    "url": str(item.get("url") or ""),
                    "name": str(item.get("name") or ""),
                    "state": state,
                    "percent": round(pct, 1),
                    "size": int(item.get("size") or 0),
                    "file_id": str(item.get("file_id") or ""),
                }
            )
        return out

    def query_offline(self, task_id: str) -> dict[str, Any]:
        tid = str(task_id or "").strip().lower()
        for item in self.list_offline():
            item_url = str(item.get("url") or "").strip().lower()
            if item["task_id"].lower() == tid or (item_url and item_url == tid):
                return {
                    "state": item["state"],
                    "percent": item["percent"],
                    "files": [{"name": item["name"], "size": item["size"], "file_id": item["file_id"]}] if item["name"] else [],
                    "error": None if item["state"] != "failed" else "115 离线任务下载失败",
                }
        return {"state": "pending", "percent": 0.0, "files": [], "error": None}
