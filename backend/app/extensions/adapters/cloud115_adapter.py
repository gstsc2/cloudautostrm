# -*- coding: utf-8 -*-
"""
115网盘适配器
参考 CloudSaver 的 Cloud115Service 实现
"""
from datetime import datetime, timedelta, timezone
import base64
import json
import os
import random
import re
import threading
import time
import logging
import requests
from typing import Dict, List, Tuple, Optional, Any

from app.core.http import DEFAULT_HTTP_TIMEOUT
from ._parts_a1a.cloud115 import FlatProgress, download_url, limited, offline_cid, positive_id
from app.core.net_safety import (
    _NON_115_WEB_COOKIE_KEYS as _NET_SAFETY_NON_115_KEYS,
    _REAL_115_WEB_COOKIE_KEYS as _NET_SAFETY_REAL_115_KEYS,
    extract_real_115_web_cookie,
)
from app.extensions.adapters.base_adapter import (
    AdapterProtocolError,
    BaseCloudDriveAdapter,
    PaginationLimitError,
    parse_remote_timestamp_ms,
)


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
    trash_listing_root = "0"
    bind_trash_parent = True
    DRIVE_NAME = "115 网盘"
    CONFIG_FORMAT = "raw"
    supports_move: bool = True
    # v2.37.6: 115 删除进原生回收站，完整对接回收站列表/还原/按保留天数或全量清空（webapi.115.com/rb/*）
    delete_semantics: str = "recycle"
    supports_recycle: bool = True
    supports_recycle_clean: bool = True
    default_config = {
        "cookie": "",
        "open_access_token": "",
        "open_refresh_token": "",
        "life_delta_enabled": False,
        "life_delta_interval_minutes": "5",
        "life_realtime_enabled": False,
        "life_realtime_interval_seconds": "20",
        "life_delete_sync_strm": False,
        "fast_flat_scan_enabled": False,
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
            "description": "115 网盘登录 Cookie 原文（若已配置开放平台 Token 仍建议保留以兼容离线/生活事件/分享转存）。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "UID=...; CID=...; SEID=...",
        },
        {
            "key": "open_access_token",
            "label": "开放平台 Access Token（可选）",
            "description": "115 官方开放平台 OAuth Access Token；配置后列目录与直链获取优先走官方 OpenAPI（proapi.115.com/open/*），大幅降低 Web Cookie 风控。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "可选，115 开放平台 access_token",
        },
        {
            "key": "open_refresh_token",
            "label": "开放平台 Refresh Token（可选）",
            "description": "115 官方开放平台 OAuth Refresh Token；Access Token 即将过期或 401 时自动刷新并加密落库。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "可选，115 开放平台 refresh_token",
        },
        {
            "key": "life_delta_enabled",
            "label": "开启 115 生活事件定时增量轮询（分钟级，可选）",
            "description": "默认关闭。开启后后台按分钟间隔拉取 115 生活日志（需 115 App 开启「最近操作」），仅定向刷新发生变动的目录并联动 STRM；与下方高频实时监听互斥二选一。",
            "input_type": "switch",
            "required": False,
            "secret": False,
        },
        {
            "key": "life_delta_interval_minutes",
            "label": "生活事件增量轮询间隔（分钟）",
            "description": "仅在开启定时增量轮询后生效，建议 3–15 分钟（允许范围 2–60）。",
            "input_type": "number",
            "required": False,
            "secret": False,
            "placeholder": "5",
        },
        {
            "key": "life_realtime_enabled",
            "label": "开启 115 生活事件高频实时监听（15–120 秒级，可选）",
            "description": "默认关闭。开启后启动独立常驻监听按秒级间隔拉取生活事件并直接 O(1) 增量更新本地 STRM 与 Emby 局部刷新（自动接管分钟轮询）；遇 405 自动退避并切 WebAPI 24h 兜底。",
            "input_type": "switch",
            "required": False,
            "secret": False,
        },
        {
            "key": "life_realtime_interval_seconds",
            "label": "实时监听间隔（秒）",
            "description": "仅开启高频实时监听后生效，建议 20–30 秒（允许范围 15–120 秒）。",
            "input_type": "number",
            "required": False,
            "secret": False,
            "placeholder": "20",
        },
        {
            "key": "life_delete_sync_strm",
            "label": "生活事件删除时同步清理本地 STRM",
            "description": "默认关闭（保护存量不误删）。开启后收到 115 删除事件（22）时同步删除本地对应 .strm 并通知 Emby 局部刷新；关闭则仅清理缓存不动磁盘 .strm。",
            "input_type": "switch",
            "required": False,
            "secret": False,
        },
        {
            "key": "fast_flat_scan_enabled",
            "label": "开启 115 扁平拉取全量极速建库（show_dir=0，实验加速）",
            "description": "默认关闭。开启后全量扫盘优先使用 show_dir=0 跨子目录一次拉取 1,150 个文件并自动拼接目录树，深层大库首扫提速 10×–100×；触顶或异常自动 Fail-Closed 回退标准逐目录扫描。",
            "input_type": "switch",
            "required": False,
            "secret": False,
        },
        {
            "key": "lsdir_cache_path",
            "label": "缓存路径",
            "description": "目录缓存刷新与网盘同步默认范围使用的根目录（网盘内路径）。",
            "input_type": "text",
            "required": True,
            "secret": True,
            "placeholder": "/",
        },
        {
            "key": "static_lsdir_cache_path",
            "label": "静态缓存路径",
            "description": "只做一次首扫并生成目录缓存的静态目录，适合完结类资源；仅在首次成功扫描或修改此配置后重扫，若位于缓存路径子树内会被普通扫描自动忽略。",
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
            "description": "请填写 1 到 365 的整数，默认 30 天。只清理已满指定天数的条目，填写无效时停止自动清理。",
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
    OPEN_API_URL = "https://proapi.115.com"
    LIFE_API_URL = "https://life.115.com"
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
        if self.get_protocol_override("min_interval_ms") is None:
            self._rate_limit_min_interval, self._rate_limit_max_interval = 0.7, 1.0
        self._account_name: str = str(account_name or "").strip()
        self.account_name = self._account_name

        # v2.47.0: 115 官方开放平台 OAuth 令牌状态（可选，优先于 Web Cookie 列目录/取直链）
        cfg_map = self.config if isinstance(self.config, dict) else {}
        self._open_access_token: str = str(cfg_map.get("open_access_token") or "").strip()
        self._open_refresh_token: str = str(cfg_map.get("open_refresh_token") or "").strip()
        try:
            self._open_token_expires_at: float = float(cfg_map.get("open_token_expires_at") or 0.0)
        except (TypeError, ValueError):
            self._open_token_expires_at = 0.0
        self._open_token_lock = threading.Lock()

        # ---- 带用户 cookie 的 session（用于操作自己的网盘）----
        self._open_session = self._apply_proxy_to_session(requests.Session(), pool_connections=16, pool_maxsize=32)
        self._open_session.headers.update({
            "User-Agent": self.USER_AGENT,
            "Accept": "application/json, */*",
        })

        self.auth_session = self._apply_proxy_to_session(requests.Session(), pool_connections=16, pool_maxsize=32)
        self.auth_session.headers.update({
            "User-Agent": self.WECHAT_UA,
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": "https://115.com",
            "Referer": "https://115.com",
        })
        # v2.50.0 (B-03): 严格区分真实 115 Web Cookie（含 UID/CID/SEID）与 BaseAdapter.serialize_config 拼出的 open_* 凭据串，
        # 绝不将 open_access_token / open_refresh_token 装载进 auth_session.cookies 或回写 config["cookie"]！
        self._web_cookie: str = self._extract_real_web_cookie(
            str(cfg_map.get("cookie") or ""),
            fallback_cookie=str(self.cookie or ""),
        )
        self.cookie = self._web_cookie
        if self._web_cookie:
            for kv in self._web_cookie.split(";"):
                kv = kv.strip()
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    k_clean = k.strip()
                    if k_clean and k_clean not in self._NON_WEB_COOKIE_KEYS:
                        self.auth_session.cookies.set(k_clean, v.strip())

        # v2.50.0 (m-07): ProAPI iOS 生活事件专用纯净会话（仅携带真实 Web Cookie，不带 Web Origin/Referer/Form Content-Type）
        self._proapi_life_session = self._apply_proxy_to_session(requests.Session(), pool_connections=8, pool_maxsize=16)
        self._proapi_life_session.headers.update({
            "User-Agent": self.IOS_LIFE_USER_AGENT,
            "Accept": "application/json, */*",
        })
        if self._web_cookie:
            for kv in self._web_cookie.split(";"):
                kv = kv.strip()
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    k_clean = k.strip()
                    if k_clean and k_clean not in self._NON_WEB_COOKIE_KEYS:
                        self._proapi_life_session.cookies.set(k_clean, v.strip())

    _REAL_WEB_COOKIE_KEYS = _NET_SAFETY_REAL_115_KEYS
    _NON_WEB_COOKIE_KEYS = _NET_SAFETY_NON_115_KEYS

    @classmethod
    def _extract_real_web_cookie(cls, cfg_cookie: str, *, fallback_cookie: str = "") -> str:
        """提取真实的 115 Web Cookie（委托 app.core.net_safety 单一真相源）。"""
        return extract_real_115_web_cookie(cfg_cookie, fallback_cookie=fallback_cookie)

    def _has_web_cookie(self) -> bool:
        return bool(self._web_cookie)

    # ----------------------------------------------------------------
    #  HTTP 基础方法
    # ----------------------------------------------------------------

    def _request(self, session: requests.Session, method: str, url: str, *, idempotent: bool | None = None, **kwargs):
        # v2.46.1: 去除外层重复 _throttle_request()（_request_with_retry 内已统一节流），彻底消除 115 三重叠睡
        if idempotent is None:
            idempotent = method.upper() in {"GET", "HEAD", "OPTIONS"}
        return self._request_with_retry(method, url, session=session, idempotent=idempotent, **kwargs)

    @classmethod
    def clear_share_cookie_cache(cls) -> None:
        from app.extensions.adapters.cloud115_share_cookie_cache import clear_share_cookie_cache

        clear_share_cookie_cache()

    def _create_share_session(self, share_code: str, receive_code: str = "", *, force_refresh: bool = False):
        """创建浏览分享的独立空 session，按账号隔离复用 180s 分享页 cookie 短缓存。"""
        from app.extensions.adapters.cloud115_share_cookie_cache import (
            get_cached_share_cookies,
            make_cookie_cache_key,
            set_cached_share_cookies,
        )

        share_session = requests.Session()
        self._apply_proxy_to_session(share_session)
        share_session.headers.update({
            "User-Agent": self.USER_AGENT, "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded", "Referer": f"{self.WEB_URL}/s/{share_code}",
        })
        cache_key = make_cookie_cache_key(self, share_code, receive_code)
        cached = None if force_refresh else get_cached_share_cookies(cache_key)
        if cached:
            share_session.cookies.update(cached)
            setattr(share_session, "_casx_from_cookie_cache", True)
            return share_session
        try:
            self._request(share_session, "GET", f"{self.WEB_URL}/s/{share_code}?password={receive_code}&", timeout=15)
            set_cached_share_cookies(cache_key, {str(k): str(v) for k, v in share_session.cookies.get_dict().items() if k and v is not None})
        except Exception as e:
            logger.warning("[115] 访问分享页面失败: %s", type(e).__name__)
        setattr(share_session, "_casx_from_cookie_cache", False)
        return share_session

    def _safe_json(self, response) -> Dict:
        """安全解析 JSON 响应（复用 API-4 _safe_json_dict 拦 HTML 风控页与非 dict）。"""
        try:
            return self._safe_json_dict(response, context="115")
        except AdapterProtocolError as exc:
            logger.warning("[115] JSON解析失败: %s", exc)
            return {
                "state": False,
                "code": exc.status_code or 500,
                "uncertain": True,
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
        proxy_url = str((config or {}).get("proxy_url") or "").strip() or None
        try:
            resp = cls.request_with_proxy(
                "GET",
                f"{cls.QRCODE_API_URL}/api/1.0/web/1.0/token/",
                proxy_url=proxy_url,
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
                    "proxy_url": proxy_url or "",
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
        proxy_url = str(meta.get("proxy_url") or "").strip() or None
        if not uid or not ts or not sign:
            return {"success": False, "message": "115 扫码会话参数缺失"}

        read_timeout = min(max(float(timeout or 3.5), 1.0), 10.0)
        try:
            resp = cls.request_with_proxy(
                "GET",
                f"{cls.QRCODE_API_URL}/get/status/",
                proxy_url=proxy_url,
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
                login_resp = cls.request_with_proxy(
                    "POST",
                    f"{cls.PASSPORTAPI_URL}/app/1.0/{app_name}/1.0/login/qrcode/",
                    proxy_url=proxy_url,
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
    #  v2.47.0: 115 官方 Open API（OAuth Token 自动续期 / 列目录 / 直链）
    # ----------------------------------------------------------------

    def _has_openapi_credentials(self) -> bool:
        return bool(self._open_access_token or self._open_refresh_token)

    @staticmethod
    def _is_openapi_auth_error(status_code: int, payload: Any) -> bool:
        if int(status_code or 0) == 401:
            return True
        if not isinstance(payload, dict):
            return False
        code = str(payload.get("code") or payload.get("errno") or "").strip()
        if code in {"401", "40140125", "40140126", "40140119", "40140116"}:
            return True
        msg = str(payload.get("message") or payload.get("error") or "").lower()
        return any(tok in msg for tok in ("access_token", "token expired", "invalid token", "unauthorized"))

    def _persist_openapi_tokens(self) -> None:
        if isinstance(self.config, dict):
            self.config["open_access_token"] = self._open_access_token
            self.config["open_refresh_token"] = self._open_refresh_token
            if self._open_token_expires_at > 0:
                self.config["open_token_expires_at"] = self._open_token_expires_at
        try:
            from app.extensions.runtime.adapter_credential_store import persist_adapter_runtime_config

            persist_adapter_runtime_config(
                self.DRIVE_TYPE,
                getattr(self, "account_name", None) or self._account_name or None,
                self.export_runtime_config(),
            )
        except Exception as exc:
            logger.debug("[115] persist openapi tokens skipped: %s", exc)

    def _ensure_open_access_token(self, *, force_refresh: bool = False, failed_token: str = "") -> str:
        """v2.50.0 (M-09): 接入跨进程 token_refresh_lock_context 与 failed_token 双检，防止 :8000/:8001 双进程并发消耗单次 refreshToken。"""
        with self._open_token_lock:
            now = time.time()
            if (
                not force_refresh
                and self._open_access_token
                and (self._open_token_expires_at <= 0 or now < self._open_token_expires_at - 300.0)
            ):
                return self._open_access_token
            if force_refresh and failed_token and self._open_access_token and self._open_access_token != failed_token:
                return self._open_access_token
            if not self._open_refresh_token:
                return "" if force_refresh else self._open_access_token

            from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

            acc_name = getattr(self, "account_name", None) or self._account_name or None
            with token_refresh_lock_context(self.DRIVE_TYPE, acc_name) as latest_cfg:
                if isinstance(latest_cfg, dict):
                    db_acc = str(latest_cfg.get("open_access_token") or "").strip()
                    db_ref = str(latest_cfg.get("open_refresh_token") or "").strip()
                    try:
                        db_exp = float(latest_cfg.get("open_token_expires_at") or 0.0)
                    except (TypeError, ValueError):
                        db_exp = 0.0
                    if db_ref and db_ref != self._open_refresh_token:
                        self._open_refresh_token = db_ref
                    if db_acc and db_acc != failed_token and (db_exp <= 0 or time.time() < db_exp - 300.0):
                        if db_acc != self._open_access_token or not force_refresh:
                            self._open_access_token = db_acc
                            if db_exp > 0:
                                self._open_token_expires_at = db_exp
                            return self._open_access_token
                    if latest_cfg.get("__lock_timeout__"):
                        logger.warning("[115] OpenAPI refreshToken 跨进程锁超时，跳过并发刷新 account=%s", acc_name or self.index)
                        return "" if force_refresh else self._open_access_token

                try:
                    from app.extensions.runtime.adapter_credential_store import (
                        record_refresh_dispatch,
                        record_refresh_unknown_outcome,
                    )

                    if not record_refresh_dispatch(self.DRIVE_TYPE, acc_name, self._open_refresh_token):
                        logger.warning("[115] 单次刷新派发留痕落库失败，已中止外发刷新请求 account=%s", acc_name or self.index)
                        return "" if force_refresh else self._open_access_token
                    resp = self._request(
                        self._open_session,
                        "POST",
                        f"{self.PASSPORTAPI_URL}/open/refreshToken",
                        data={"refresh_token": self._open_refresh_token},
                        timeout=(10, 20),
                    )
                    payload = self._safe_json(resp)
                except Exception as exc:
                    from app.extensions.runtime.adapter_credential_store import record_refresh_unknown_outcome

                    record_refresh_unknown_outcome(
                        self.DRIVE_TYPE,
                        acc_name,
                        self._open_refresh_token,
                        reason=f"115 OpenAPI 单次刷新令牌请求异常（{type(exc).__name__}），结果未知，已停止自动重放",
                    )
                    logger.warning("[115] OpenAPI refreshToken request failed: %s", exc)
                    return "" if force_refresh else self._open_access_token

                data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
                new_access = str(data.get("access_token") or "").strip()
                new_refresh = str(data.get("refresh_token") or "").strip()
                if payload.get("state") and new_access:
                    self._open_access_token = new_access
                    if new_refresh:
                        self._open_refresh_token = new_refresh
                    try:
                        expires_in = int(data.get("expires_in") or 7200)
                    except (TypeError, ValueError):
                        expires_in = 7200
                    self._open_token_expires_at = time.time() + max(600, expires_in)
                    self._persist_openapi_tokens()
                    logger.info("[115] OpenAPI access_token refreshed account=%s expires_in=%s", self._account_name or self.index, expires_in)
                    return self._open_access_token

                logger.warning(
                    "[115] OpenAPI refreshToken failed account=%s msg=%s",
                    self._account_name or self.index,
                    (payload or {}).get("message") or (payload or {}).get("error") or "unknown",
                )
                return "" if force_refresh else self._open_access_token

    def _openapi_request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Any = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Any = (10, 25),
    ):
        """v2.50.0 (B-05): 115 官方 OpenAPI 统一请求入口（自动附带 Bearer Token + 401 刷新单次重试）。"""
        token = self._ensure_open_access_token(force_refresh=False)
        if not token:
            raise RuntimeError("115 OpenAPI Access Token 不可用")
        url = path if path.startswith(("http://", "https://")) else f"{self.OPEN_API_URL}/{path.lstrip('/')}"
        refreshed_once = False
        while True:
            req_headers = {"User-Agent": self.USER_AGENT, **(headers or {}), "Authorization": f"Bearer {token}"}
            resp = self._request(
                self._open_session,
                method,
                url,
                params=params,
                data=data,
                headers=req_headers,
                timeout=timeout,
            )
            payload = self._safe_json(resp)
            if (
                self._is_openapi_auth_error(getattr(resp, "status_code", 200), payload)
                and not refreshed_once
                and self._open_refresh_token
            ):
                refreshed_once = True
                new_tok = self._ensure_open_access_token(force_refresh=True, failed_token=token)
                if new_tok:
                    token = new_tok
                    continue
            return resp

    @staticmethod
    def _parse_115_time_ms(raw_t: Any) -> int:
        """统一解析 115 时间戳或无时区 CST(UTC+8) 日期串为 UTC 毫秒，非正数返回 0 防误落库 1970。"""
        return parse_remote_timestamp_ms(raw_t)

    @staticmethod
    def _parent_fields(item, is_dir):
        # Web 文件夹的 cid 是自身 ID。保留所有父目录证据，不能用请求参数填补缺失字段。
        keys = ("pid", "parent_id", "pdir_fid", "parent_fid")
        if not is_dir and item.get("fid"):
            keys += ("cid",)
        return {key: str(item[key]).strip() for key in keys if key in item}

    def _convert_open_dir_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """将 115 OpenAPI `/open/ufile/files` 条目转换为统一格式（fc='0' 为文件夹，'1' 为文件）。"""
        fc = str(item.get("fc") if item.get("fc") is not None else "")
        if fc in ("0", "1"):
            is_dir = fc == "0"
        else:
            is_dir = bool(item.get("is_dir")) or ("fid" not in item)
        own_id = str(item.get("fid") or (item.get("cid") if is_dir else "") or "").strip()
        raw_t = item.get("upt") or item.get("uet") or item.get("uppt") or item.get("t") or 0
        updated_val = self._parse_115_time_ms(raw_t)
        try:
            size_val = int(item.get("fs") if item.get("fs") is not None else (item.get("s") or 0))
        except (TypeError, ValueError):
            size_val = 0
        return {
            **self._parent_fields(item, is_dir),
            "fid": own_id,
            "file_name": str(item.get("fn") or item.get("n") or ""),
            "file_type": 0 if is_dir else 1,
            "dir": bool(is_dir),
            "size": size_val,
            "updated_at": updated_val,
            "obj_category": self._get_category(str(item.get("ico") or "")),
            "pickcode": str(item.get("pc") or ""),
            "sha1": str(item.get("sha1") or item.get("sha") or ""),
        }

    @staticmethod
    def _directory_hints(*layers):
        counts, flags = [0], []
        for layer in layers:
            try:
                counts.extend(int(layer[k]) for k in ("count", "total", "total_count") if layer.get(k) is not None)
            except (ValueError, TypeError, OverflowError) as exc:
                raise AdapterProtocolError("invalid directory count", reason="invalid_total", protocol_drift=True) from exc
            for key in ("has_more", "hasMore", "truncated"):
                if layer.get(key) is not None:
                    value = str(layer[key]).strip().lower() not in ("0", "false", "")
                    if key != "truncated" or value:
                        flags.append(value)
        return max(counts), any(flags) if flags else None

    @staticmethod
    def _directory_result(items, info, *, max_items=0, **metadata):
        total = max(info.get("total", 0), len(items))
        partial = not max_items and bool(info.get("has_more") or total > len(items))
        return {
            "code": int(partial),
            "message": "目录不完整，请稍后重试" if partial else "success",
            "data": {"list": items, "total": total, "has_more": bool(info.get("has_more") or total > len(items))},
            "metadata": {"_total": total, **metadata},
        }

    def _ls_dir_openapi(self, pdir_fid: str, max_items: int = 0) -> Optional[Dict[str, Any]]:
        """通过 115 官方 OpenAPI `/open/ufile/files` 分页列目录（复用 API-4 offset 分页器；满 500 页 Fail-Closed）。"""
        token = self._ensure_open_access_token(force_refresh=False)
        if not token:
            return None if self._has_web_cookie() else {"code": 401, "message": "115 OpenAPI Access Token 不可用", "data": {"list": []}}

        cid = str(pdir_fid) if pdir_fid else "0"
        limit = self.get_effective_page_size(200, max_size=200)
        max_pages = 500
        state: Dict[str, Any] = {"token": token, "refreshed": False, "early": None}

        def _fetch(offset: int, lim: int) -> tuple[list[Any], Optional[int], Optional[bool]]:
            params = {
                "cid": cid, "limit": lim, "offset": offset,
                "show_dir": 1, "cur": 1, "asc": 1, "o": "user_ptime",
            }
            for _ in range(2):
                try:
                    resp = self._request(
                        self._open_session,
                        "GET",
                        f"{self.OPEN_API_URL}/open/ufile/files",
                        params=params,
                        headers={"Authorization": f"Bearer {state['token']}", "User-Agent": self.get_effective_user_agent(self.USER_AGENT)},
                        timeout=(10, 25),
                    )
                    payload = self._safe_json(resp)
                except Exception as exc:
                    if code := limited(getattr(exc, "response", None), {}):
                        state["early"] = {"code": code, "message": "115 请求过于频繁，请稍后重试", "data": {"list": []}}
                        raise StopIteration() from exc
                    logger.warning("[115] OpenAPI ls_dir request failed cid=%s err=%s", cid, exc)
                    state["early"] = None if self._has_web_cookie() else {"code": 1, "message": f"115 OpenAPI 获取目录失败: {exc}", "data": {"list": []}}
                    raise StopIteration()
                if self._is_openapi_auth_error(getattr(resp, "status_code", 200), payload) and not state["refreshed"] and self._open_refresh_token:
                    state["refreshed"] = True
                    new_tok = self._ensure_open_access_token(force_refresh=True, failed_token=state["token"])
                    if new_tok:
                        state["token"] = new_tok
                        continue
                break
            if code := limited(resp, payload):
                state["early"] = {"code": code, "message": "115 请求过于频繁，请稍后重试", "data": {"list": []}}
                raise StopIteration()
            if not isinstance(payload, dict) or not payload.get("state"):
                err_msg = str((payload or {}).get("message") or (payload or {}).get("error") or "115 OpenAPI 获取目录列表失败")
                if self._has_web_cookie() and offset == 0:
                    logger.warning("[115] OpenAPI ls_dir failed cid=%s msg=%s, falling back to Web API", cid, err_msg)
                    state["early"] = None
                else:
                    state["early"] = {"code": 1, "message": err_msg, "data": {"list": []}}
                raise StopIteration()
            if "data" not in payload:
                raise AdapterProtocolError("protocol_drift: 115 OpenAPI 列目录响应缺少 data 字段", reason="missing_data", protocol_drift=True)
            raw_items = payload.get("data")
            if isinstance(raw_items, dict):
                if "list" in raw_items and isinstance(raw_items.get("list"), list):
                    raw_items = raw_items["list"]
                elif "data" in raw_items and isinstance(raw_items.get("data"), list):
                    raw_items = raw_items["data"]
                else:
                    raise AdapterProtocolError("protocol_drift: 115 OpenAPI 列目录 data 对象缺少 list/data 列表字段", reason="missing_data_list", protocol_drift=True)
            elif not isinstance(raw_items, list):
                raise AdapterProtocolError("protocol_drift: 115 OpenAPI 列目录响应 data 字段类型非 list", reason="invalid_data_type", protocol_drift=True)
            nested = payload["data"] if isinstance(payload["data"], dict) else {}
            return raw_items, *self._directory_hints(payload, nested)

        info = {}
        try:
            list_merge = self._paginate_by_offset(
                _fetch, page_info=info,
                convert_item=lambda it: self._convert_open_dir_item(it) if isinstance(it, dict) else None,
                limit=limit,
                max_pages=max_pages,
                max_items=max_items,
                drive_label="115 OpenAPI",
            )
        except StopIteration:
            return state["early"]
        except PaginationLimitError:
            return {
                "code": 1,
                "truncated": True,
                "message": f"115 OpenAPI 目录条目超过单目录 {max_pages * limit} 上限（cid={cid}），拒绝返回不完整列表",
                "data": {"list": []},
            }
        except AdapterProtocolError as exc:
            return exc.to_error_response()

        return self._directory_result(list_merge, info, max_items=max_items, _api="openapi")

    def _get_downurl_openapi(self, pickcode: str, user_agent: str) -> str:
        """通过 115 官方 OpenAPI `/open/ufile/downurl` 获取直链（遇 401 自动刷新一次）。"""
        token = self._ensure_open_access_token(force_refresh=False)
        if not token:
            raise RuntimeError("115 OpenAPI Access Token 不可用")
        refreshed_once = False
        while True:
            resp = self._request(
                self._open_session,
                "POST",
                f"{self.OPEN_API_URL}/open/ufile/downurl",
                data={"pick_code": pickcode},
                headers={"Authorization": f"Bearer {token}", "User-Agent": user_agent},
                timeout=20,
            )
            payload = self._safe_json(resp)
            if self._is_openapi_auth_error(getattr(resp, "status_code", 200), payload) and not refreshed_once and self._open_refresh_token:
                refreshed_once = True
                new_tok = self._ensure_open_access_token(force_refresh=True, failed_token=token)
                if new_tok:
                    token = new_tok
                    continue
            if code := limited(resp, payload):
                raise RuntimeError(f"115 请求过于频繁，请稍后重试（{code}）")
            if not isinstance(payload, dict) or not payload.get("state"):
                http_status = int(getattr(resp, "status_code", 0) or 0)
                biz_code = (
                    (payload.get("code") or payload.get("errno") or payload.get("errNo"))
                    if isinstance(payload, dict)
                    else None
                )
                err_msg = str((payload or {}).get("message") or (payload or {}).get("error") or "115 OpenAPI downurl 返回失败")
                # M-13: 将 HTTP 状态码与业务错误码编入异常文本，确保 405/429 命中 _is_115_risk_or_ratelimit 绝不二次回退 Web
                raise RuntimeError(f"115 OpenAPI downurl 失败 (http={http_status}, code={biz_code}): {err_msg}")
            if direct := download_url(payload.get("data")):
                return direct
            raise RuntimeError("115 OpenAPI downurl 未包含有效直链")

    # 115 生活事件类型编码映射（对齐 p115client / P115StrmHelper 完整规范）
    LIFE_BEHAVIOR_TYPE_NAMES: Dict[int, str] = {
        1: "upload_image_file",
        2: "upload_file",
        3: "star_image",
        4: "star_file",
        5: "move_image_file",
        6: "move_file",
        7: "browse_image",
        8: "browse_video",
        9: "browse_audio",
        10: "browse_document",
        14: "receive_files",
        17: "new_folder",
        18: "copy_folder",
        19: "folder_label",
        20: "folder_rename",
        22: "delete_file",
        23: "copy_file",
        24: "file_rename",
    }
    LIFE_IGNORE_BEHAVIOR_TYPES = frozenset({3, 4, 7, 8, 9, 10, 19})
    IOS_LIFE_USER_AGENT = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 115Browser/35.3.0"
    )

    def ensure_life_calendar_enabled(self) -> Dict[str, Any]:
        """v2.48.1: 调用 115 `calendar/setoption` 确保账号开启「最近操作 / 生活事件」记录（对齐 p115client::life_show）。"""
        if not self.cookie:
            return {"ok": False, "error": "115 生活事件开关设置需要有效 Cookie"}
        url = f"{self.LIFE_API_URL}/api/1.0/web/1.0/calendar/setoption"
        try:
            resp = self._request(
                self.auth_session,
                "POST",
                url,
                data={"locus": 1, "open_life": 1},
                timeout=(10, 15),
            )
            data = self._safe_json(resp)
            if isinstance(data, dict) and data.get("state"):
                return {"ok": True, "message": "已确认开启 115 生活事件（最近操作）"}
            err = str((data or {}).get("error") or (data or {}).get("message") or f"HTTP {getattr(resp, 'status_code', '?')}")
            return {"ok": False, "error": err}
        except Exception as exc:
            return {"ok": False, "error": f"设置 115 生活事件开关失败: {exc}"}

    @staticmethod
    def _sleep_cancelable(seconds: float, cancel_event: Any = None) -> bool:
        """可中断退避等待；被取消返回 True，正常到期返回 False。"""
        delay = max(0.0, float(seconds or 0.0))
        if delay <= 0.0 or os.getenv("XXM_TESTING") == "1":
            return bool(cancel_event is not None and callable(getattr(cancel_event, "is_set", None)) and cancel_event.is_set())
        deadline = time.monotonic() + delay
        while True:
            if cancel_event is not None and callable(getattr(cancel_event, "is_set", None)) and cancel_event.is_set():
                return True
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return False
            time.sleep(min(0.2, rem))

    @staticmethod
    def _is_transient_115_failure(data: Any, status_code: int = 200) -> bool:
        """区分 115 瞬时 502/503/504/429/网络限流 与 不可重试的 Auth/风控/NotFound。"""
        from app.extensions.runtime.drive_op import DriveErrorKind, classify_drive_error

        if int(status_code or 200) in (408, 425, 429, 500, 502, 503, 504):
            return True
        if not isinstance(data, dict):
            return True
        err_code = int(data.get("errNo") or data.get("errno") or data.get("code") or 0)
        err_msg = str(data.get("error") or data.get("message") or "").strip()
        if err_code in (429, 500, 502, 503, 504):
            return True
        # 20130827 由调用方切换 order 字段处理，不走通用退避
        if err_code == 20130827:
            return False
        classified = classify_drive_error(RuntimeError(f"code={err_code} {err_msg}"), drive_type="115")
        if classified.kind in (DriveErrorKind.AUTH, DriveErrorKind.RISK_CONTROL, DriveErrorKind.NOT_FOUND):
            return False
        return classified.kind in (DriveErrorKind.TRANSIENT, DriveErrorKind.RATE_LIMIT)

    def get_dir_path_by_cid(self, cid: str, *, cancel_event: Any = None) -> Optional[Dict[str, Any]]:
        """v2.48.1 / v2.53.0: 通过单次轻量 `/files?cid=<cid>&limit=1` 读取响应 `path` 面包屑反查任意目录完整路径与祖先链（内置 502/断连退避重试）。"""
        cid_s = str(cid or "").strip()
        if not cid_s or cid_s == "0":
            return {"cid": "0", "path": "/", "ancestors": [("0", "/")]}
        if not self._has_web_cookie():
            return None
        from app.extensions.runtime.drive_op import is_115_risk_dir_name

        retry_backoffs = (1.2, 3.0, 6.5)
        for attempt in range(len(retry_backoffs) + 1):
            if cancel_event is not None and callable(getattr(cancel_event, "is_set", None)) and cancel_event.is_set():
                return None
            try:
                resp = self._request(
                    self.auth_session,
                    "GET",
                    f"{self.API_URL}/files",
                    params={
                        "aid": 1,
                        "cid": cid_s,
                        "limit": 1,
                        "offset": 0,
                        "show_dir": 1,
                        "format": "json",
                        "record_open_time": 0,
                    },
                    timeout=(10, 15),
                )
                status_code = int(getattr(resp, "status_code", 200) or 200)
                data = self._safe_json(resp)
            except Exception as exc:
                if attempt < len(retry_backoffs):
                    delay = retry_backoffs[attempt] + random.uniform(0.15, 0.55)
                    logger.warning("[115] get_dir_path_by_cid(%s) 网络异常重试 %d/%d err=%s", cid_s, attempt + 1, len(retry_backoffs), exc)
                    if self._sleep_cancelable(delay, cancel_event):
                        return None
                    continue
                logger.debug("[115] get_dir_path_by_cid(%s) 失败: %s", cid_s, exc)
                return None

            if not isinstance(data, dict) or not data.get("state"):
                if attempt < len(retry_backoffs) and self._is_transient_115_failure(data, status_code):
                    delay = retry_backoffs[attempt] + random.uniform(0.15, 0.55)
                    logger.warning(
                        "[115] get_dir_path_by_cid(%s) 瞬时异常重试 %d/%d status=%s err=%s",
                        cid_s,
                        attempt + 1,
                        len(retry_backoffs),
                        status_code,
                        (data or {}).get("error") if isinstance(data, dict) else "",
                    )
                    if self._sleep_cancelable(delay, cancel_event):
                        return None
                    continue
                return None

            raw_path = data.get("path")
            if not isinstance(raw_path, list) or not raw_path:
                return None

            parts: List[str] = []
            ancestors: List[Tuple[str, str]] = [("0", "/")]
            for node in raw_path:
                if not isinstance(node, dict):
                    continue
                ncid = str(node.get("cid") or "").strip()
                nname = str(node.get("name") or "").strip().strip("/")
                if not ncid or ncid == "0":
                    continue
                if is_115_risk_dir_name(nname):
                    logger.warning("[115] get_dir_path_by_cid(%s) 检测到风控目录段 %r，拒绝使用", cid_s, nname)
                    return None
                if nname:
                    parts.append(nname)
                    ancestors.append((ncid, "/" + "/".join(parts)))
            # v2.50.0 (B-14): 115 对已删/无效目录退化返回根面包屑 [{"cid": 0, "name": "根目录"}]，
            # 必须严格断言 parts 非空且末级祖先 cid == cid_s，严禁把无效目录误映射为 "/" 劫持根目录！
            if not parts or not ancestors or ancestors[-1][0] != cid_s:
                logger.debug("[115] get_dir_path_by_cid(%s) 面包屑未落至目标目录（ancestors=%s），视为未解析", cid_s, ancestors[-1:] if ancestors else [])
                return None
            full_path = "/" + "/".join(parts)
            return {"cid": cid_s, "path": full_path, "ancestors": ancestors}
        return None

    @staticmethod
    def _is_http_405(resp: Any = None, payload: Any = None, exc: Exception | None = None) -> bool:
        if resp is not None and int(getattr(resp, "status_code", 0) or 0) == 405:
            return True
        if isinstance(payload, dict):
            code_val = str(payload.get("errno") or payload.get("code") or payload.get("errNo") or "").strip()
            msg_val = str(payload.get("error") or payload.get("message") or "").lower()
            if code_val == "405" or "405" in msg_val or "method not allowed" in msg_val:
                return True
        if exc is not None:
            text = str(exc).lower()
            if "405" in text or "method not allowed" in text:
                return True
        return False

    def _pull_behavior_detail_channel(
        self,
        *,
        channel: str,
        app: str,
        start_ts: int,
        end_ts: int,
        from_id: int,
        first_batch_size: int,
        date_filter: str,
        cooldown: float,
        max_pages: int,
        include_ignored: bool,
    ) -> Dict[str, Any]:
        """按 p115client::iter_life_behavior_once 协议从单个通道（proapi / webapi）逆序分页拉取明细事件。"""
        if channel == "webapi":
            url = f"{self.API_URL}/behavior/detail"
            headers: Dict[str, str] = {}
            life_session = self.auth_session
        else:
            app_seg = str(app or "ios").strip().lower()
            if app_seg not in ("ios", "android", "115ios", "115android"):
                app_seg = "ios"
            url = f"{self.OPEN_API_URL}/{app_seg}/behavior/detail"
            headers = {"User-Agent": self.IOS_LIFE_USER_AGENT}
            life_session = self._proapi_life_session

        offset = 0
        page_limit = first_batch_size
        events: List[Dict[str, Any]] = []
        raw_total_fetched = 0
        max_ts = start_ts
        max_id = from_id
        truncated = False
        pages = 0
        last_call_ts = 0.0

        while pages < max_pages:
            if pages > 0 and cooldown > 0:
                wait_s = last_call_ts + cooldown - time.monotonic()
                if wait_s > 0:
                    time.sleep(min(wait_s, 5.0))
            params: Dict[str, Any] = {
                "type": "",
                "limit": page_limit,
                "offset": offset,
            }
            if date_filter:
                params["date"] = date_filter
            last_call_ts = time.monotonic()
            pages += 1
            resp: Any = None
            try:
                req_kwargs: Dict[str, Any] = {"params": params, "timeout": (10, 20)}
                if headers:
                    req_kwargs["headers"] = headers
                resp = self._request(life_session, "GET", url, **req_kwargs)
                if int(getattr(resp, "status_code", 0) or 0) == 405:
                    return {"ok": False, "http_405": True, "error": f"{channel} 返回 HTTP 405（频率/接口风控）", "events": []}
                cand = self._safe_json(resp)
            except Exception as exc:
                return {
                    "ok": False,
                    "http_405": self._is_http_405(resp=resp, exc=exc),
                    "error": f"115 生活事件请求失败({channel}): {exc}",
                    "events": [],
                }

            if not isinstance(cand, dict) or not cand.get("state"):
                err_msg = str((cand or {}).get("error") or (cand or {}).get("message") or f"115 生活事件返回异常({channel})")
                return {
                    "ok": False,
                    "http_405": self._is_http_405(resp=resp, payload=cand),
                    "error": err_msg,
                    "events": [],
                }

            raw_data = cand.get("data")
            if isinstance(raw_data, dict):
                raw_list = raw_data.get("list") or raw_data.get("items") or []
                total_count = int(raw_data.get("count") or 0)
            elif isinstance(raw_data, list):
                raw_list = raw_data
                total_count = len(raw_list)
            else:
                raw_list = []
                total_count = 0

            if not raw_list:
                break

            raw_total_fetched += len(raw_list)
            reached_cutoff = False
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                try:
                    ev_id_int = int(item.get("id") or 0)
                except (TypeError, ValueError):
                    ev_id_int = 0
                try:
                    btype = int(item.get("type") if item.get("type") is not None else (item.get("behavior_type") or 0))
                except (TypeError, ValueError):
                    btype = 0
                try:
                    utime = int(item.get("update_time") or item.get("create_time") or item.get("time") or 0)
                except (TypeError, ValueError):
                    utime = 0

                # v2.50.0 (B-13): from_id 为主精确单调游标；当 ev_id > from_id 时保留 180s 复制延迟宽容窗，
                # 绝不被 utime < start_ts 误杀已新生成但时间戳略晚于上游时钟的事件！
                if from_id > 0 and ev_id_int > 0:
                    if ev_id_int <= from_id:
                        reached_cutoff = True
                        break
                    if start_ts > 0 and utime > 0 and utime < max(0, start_ts - 180):
                        reached_cutoff = True
                        break
                elif start_ts > 0 and utime > 0 and utime < start_ts:
                    reached_cutoff = True
                    break
                if end_ts > 0 and utime > end_ts:
                    continue

                if ev_id_int > max_id:
                    max_id = ev_id_int
                if utime > max_ts:
                    max_ts = utime

                if not include_ignored and btype in self.LIFE_IGNORE_BEHAVIOR_TYPES:
                    continue

                file_id = str(item.get("file_id") or item.get("fid") or "").strip()
                parent_id = str(item.get("parent_id") or item.get("pid") or item.get("cid") or "").strip()
                file_name = str(item.get("file_name") or item.get("name") or "").strip()
                try:
                    file_size = int(item.get("file_size") or item.get("size") or 0)
                except (TypeError, ValueError):
                    file_size = 0
                raw_cat = item.get("file_category")
                is_dir = (str(raw_cat) == "0") if raw_cat is not None and str(raw_cat) != "" else bool(item.get("is_dir"))
                events.append(
                    {
                        "id": str(item.get("id") or ""),
                        "event_id": ev_id_int,
                        "behavior_type": btype,
                        "event_name": self.LIFE_BEHAVIOR_TYPE_NAMES.get(btype, f"type_{btype}"),
                        "file_id": file_id,
                        "parent_id": parent_id,
                        "file_name": file_name,
                        "file_size": file_size,
                        "sha1": str(item.get("sha1") or "").strip(),
                        "update_time": utime,
                        "is_dir": is_dir,
                        "pick_code": str(item.get("pick_code") or item.get("pc") or "").strip(),
                    }
                )

            if reached_cutoff:
                break
            offset += len(raw_list)
            if total_count > 0 and offset >= total_count:
                break
            if len(raw_list) < page_limit:
                break
            page_limit = 500
            if pages >= max_pages:
                truncated = True
                break

        return {
            "ok": True,
            "http_405": False,
            "source": channel,
            "channel": channel,
            "events": events,
            "raw_count": raw_total_fetched,
            "max_time": max_ts,
            "max_id": max_id,
            "pages": pages,
            "truncated": truncated,
        }

    def list_life_behavior_events(
        self,
        *,
        begin_time: int,
        end_time: int = 0,
        limit: int = 100,
        from_id: int = 0,
        prefer_channel: str = "proapi",
        app: str = "ios",
        date: str = "",
        cooldown: float = 1.5,
        max_pages: int = 8,
        include_ignored: bool = False,
    ) -> Dict[str, Any]:
        """v2.48.1: 按 p115client / P115StrmHelper 真实协议拉取 115 生活事件明细。

        - 主通道 ProAPI (`https://proapi.115.com/ios/behavior/detail`)，快且无 1 万条上限；
        - 兜底通道 WebAPI (`https://webapi.115.com/behavior/detail`)，风控更轻；
        - 支持 `from_id + begin_time` 双游标精确去重、当天 `date` 加速参数、分页冷却与双向 HTTP 405 自动故障转移。
        """
        if not self._has_web_cookie():
            return {
                "ok": False,
                "error": "115 生活事件接口需要有效 Web Cookie（UID/CID/SEID）",
                "events": [],
                "max_time": int(begin_time or 0),
                "max_id": int(from_id or 0),
            }

        # v2.50.0 (B-13): end_time=0 时不设上界截断（防 115 服务器时钟略快丢事件），date 参数显式按 UTC+8 北京时间 + 180s 跨零点安全缓冲
        raw_end = int(end_time or 0)
        eff_end_ts = raw_end if raw_end > 0 else 0
        now_wall_ts = raw_end if raw_end > 0 else int(time.time())
        start_ts = max(0, int(begin_time or 0))
        cur_from_id = max(0, int(from_id or 0))
        eff_limit = max(1, min(int(limit or 100), 1000))
        first_batch_size = min(eff_limit, 64) if (cur_from_id > 0 or start_ts > 0) else eff_limit
        eff_cooldown = max(0.0, min(float(cooldown or 0.0), 5.0))
        eff_max_pages = max(1, min(int(max_pages or 8), 20))

        # 显式北京时间（UTC+8）当天快路径 + 跨零点 180s 安全缓冲，杜绝 TZ=UTC 容器每日 00:00-07:59 漏事件
        bj_tz = timezone(timedelta(hours=8))
        date_filter = str(date or "").strip()
        if not date_filter and start_ts > 0:
            try:
                now_bj = datetime.fromtimestamp(now_wall_ts, tz=bj_tz)
                start_bj = datetime.fromtimestamp(start_ts, tz=bj_tz)
                bj_midnight_ts = int(now_bj.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
                if start_bj.date() == now_bj.date() and start_ts >= bj_midnight_ts + 180:
                    date_filter = now_bj.date().isoformat()
            except (OSError, OverflowError, ValueError) as exc:
                logger.debug("[115] life date fast-path skipped: %s", exc)

        primary = "webapi" if str(prefer_channel or "").strip().lower() == "webapi" else "proapi"
        secondary = "proapi" if primary == "webapi" else "webapi"

        res = self._pull_behavior_detail_channel(
            channel=primary,
            app=app,
            start_ts=start_ts,
            end_ts=eff_end_ts,
            from_id=cur_from_id,
            first_batch_size=first_batch_size,
            date_filter=date_filter,
            cooldown=eff_cooldown,
            max_pages=eff_max_pages,
            include_ignored=include_ignored,
        )
        if res.get("ok"):
            res["proapi_405"] = False
            res["webapi_405"] = False
            res["fallback_triggered"] = False
            return res

        first_was_405 = bool(res.get("http_405"))
        logger.warning("[115] 生活事件主通道 %s 失败（405=%s），尝试切换 %s: %s", primary, first_was_405, secondary, res.get("error"))
        fb = self._pull_behavior_detail_channel(
            channel=secondary,
            app=app,
            start_ts=start_ts,
            end_ts=eff_end_ts,
            from_id=cur_from_id,
            first_batch_size=first_batch_size,
            date_filter=date_filter,
            cooldown=eff_cooldown,
            max_pages=eff_max_pages,
            include_ignored=include_ignored,
        )
        if fb.get("ok"):
            fb["proapi_405"] = (primary == "proapi" and first_was_405)
            fb["webapi_405"] = (primary == "webapi" and first_was_405)
            fb["fallback_triggered"] = True
            return fb

        return {
            "ok": False,
            "error": str(fb.get("error") or res.get("error") or "115 生活事件查询失败"),
            "events": [],
            "max_time": start_ts,
            "max_id": cur_from_id,
            "proapi_405": (primary == "proapi" and first_was_405) or (secondary == "proapi" and bool(fb.get("http_405"))),
            "webapi_405": (primary == "webapi" and first_was_405) or (secondary == "webapi" and bool(fb.get("http_405"))),
            "fallback_triggered": True,
        }

    # ----------------------------------------------------------------
    #  账户相关
    # ----------------------------------------------------------------

    def init(self) -> Any:
        """初始化账户，验证真实 Web Cookie 或 OpenAPI 令牌（绝不将 OAuth 令牌塞入 Web Cookie 探测）。"""
        if self._has_web_cookie():
            account_info = self.get_account_info()
            if account_info:
                self.is_active = True
                self.nickname = account_info.get("user_name", f"115用户{self.index}")
                return account_info
        if self._has_openapi_credentials():
            probe = self._ls_dir_openapi("0", max_items=1)
            if isinstance(probe, dict) and probe.get("code") == 0:
                self.is_active = True
                self.nickname = self.nickname or self._account_name or f"115Open用户{self.index}"
                return {"user_name": self.nickname, "openapi": True}
        return False

    def get_account_info(self) -> Any:
        """获取账户信息（纯 OpenAPI 账号走 `/open/user/info`，绝不携带 OAuth 令牌请求 Web Cookie 端点）。"""
        if not self._has_web_cookie():
            if self._has_openapi_credentials():
                try:
                    resp = self._openapi_request("GET", "/open/user/info", timeout=15)
                    data = self._safe_json(resp)
                    if isinstance(data, dict) and data.get("state"):
                        info = data.get("data") or {}
                        if isinstance(info, dict):
                            space = info.get("rt_space_info") if isinstance(info.get("rt_space_info"), dict) else {}
                            all_used = space.get("all_use") if isinstance(space.get("all_use"), dict) else {}
                            all_total = space.get("all_total") if isinstance(space.get("all_total"), dict) else {}
                            return {
                                "user_name": info.get("user_name") or self.nickname or self._account_name or f"115Open用户{self.index}",
                                "size_used_raw": all_used.get("size"),
                                "size_total_raw": all_total.get("size"),
                                "openapi": True,
                            }
                except Exception as exc:
                    logger.debug("[115] OpenAPI /open/user/info fallback: %s", exc)
                return {"user_name": self.nickname or self._account_name or f"115Open用户{self.index}", "openapi": True}
            return False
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
        """获取115账户配置/容量信息（v2.50.0 B-03：安全判空 size_used_raw/size_total_raw 防纯 OpenAPI 抛 TypeError）。"""
        account_info = self.get_account_info() or {}
        member_data = account_info if isinstance(account_info, dict) else {}

        nickname = (
            member_data.get("user_name")
            or self.nickname
            or self._account_name
            or f"115用户{self.index}"
        )
        if nickname:
            self.nickname = nickname

        def _safe_int(val: Any) -> int | None:
            if val is None or val == "":
                return None
            try:
                return int(val)
            except (TypeError, ValueError) as exc:
                self.logger.debug("115 account_config int parse skipped val=%r err=%s", val, exc)
                return None

        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": nickname,
            "username": nickname,
            "used_space": _safe_int(member_data.get("size_used_raw")),
            "total_space": _safe_int(member_data.get("size_total_raw")),
            "member_type": '',
            "member_status": {},
            "raw": {
                "account_info": account_info or None,
                "member_info": member_data or None,
            },
        }

    def export_runtime_config(self) -> dict[str, Any]:
        config = dict(self.config or {})
        # v2.50.0 (B-03): 仅回写真实 Web Cookie，严禁将 open_* 凭据写坏 config["cookie"]
        config["cookie"] = str(self._web_cookie or "")
        if self._open_access_token:
            config["open_access_token"] = self._open_access_token
        if self._open_refresh_token:
            config["open_refresh_token"] = self._open_refresh_token
        if self._open_token_expires_at > 0:
            config["open_token_expires_at"] = self._open_token_expires_at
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
            payload = data.get("data") or {}
            share_info = payload.get("shareinfo") if isinstance(payload.get("shareinfo"), dict) else {}
            user_info = payload.get("userinfo") if isinstance(payload.get("userinfo"), dict) else {}
            if share_info.get("forbid_reason"):
                return {"status": 400, "code": 1, "message": share_info["forbid_reason"]}
            if data.get("state") and payload.get("list"):
                return {
                    "status": 200,
                    "code": 0,
                    "data": {
                        "stoken": f"{pwd_id}:{passcode}",
                        "share_code": pwd_id,
                        "receive_code": passcode,
                        "title": str(share_info.get("share_title") or "").strip(),
                        "create_time": share_info.get("create_time"),
                        "expire_time": share_info.get("expire_time"),
                        "user_id": user_info.get("user_id"),
                    },
                    "message": "success",
                }
            return {
                "status": 400,
                "code": 1,
                "message": data.get("error") or "获取分享信息失败",
            }
        except Exception:
            return {"status": 500, "code": 1, "message": "无法读取分享，请稍后重试"}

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

        from app.extensions.adapters.cloud115_share_cookie_cache import evict_cached_share_cookies, make_cookie_cache_key

        share_session = self._create_share_session(share_code, receive_code)
        used_cached_cookie = bool(getattr(share_session, "_casx_from_cookie_cache", False))
        for attempt in range(2):
            try:
                full_path = self._resolve_share_path(share_session, share_code, receive_code, cid) if (cid and fetch_share_full_path) else []
                rows = self._share_snap_rows(share_session, share_code, receive_code, cid)
                return {"code": 0, "message": "success", "data": {"list": rows, "full_path": full_path}, "metadata": {"_total": len(rows)}}
            except Exception as exc:
                if isinstance(exc, PaginationLimitError):
                    return {"code": 1, "truncated": True, "message": "分享目录不完整，请稍后重试", "data": {"list": []}}
                if attempt == 0 and used_cached_cookie:
                    evict_cached_share_cookies(make_cookie_cache_key(self, share_code, receive_code))
                    share_session = self._create_share_session(share_code, receive_code, force_refresh=True)
                    used_cached_cookie = False
                    continue
                if isinstance(exc, AdapterProtocolError):
                    return exc.to_error_response()
                return {"code": 1, "message": "获取分享详情失败，请稍后重试", "data": {"list": []}}
        return {"code": 1, "message": "获取分享详情失败", "data": {"list": []}}

    def _share_snap_rows(self, session, share_code: str, receive_code: str, cid: str) -> List[Dict]:
        def fetch(offset: int, limit: int):
            url = (
                f"{self.WEB_URL}/webapi/share/snap"
                f"?share_code={share_code}&offset={offset}&limit={limit}"
                f"&asc=0&cid={cid}&receive_code={receive_code}&format=json"
            )
            resp = self._request(session, "GET", url, timeout=15)
            body = self._safe_json_dict(resp, required_keys=("state",), context="115 share")
            if not body["state"]:
                raise AdapterProtocolError(body.get("error") or "获取分享信息失败", reason="api_state_false")
            rows = self._safe_json_dict(body, required_keys=("data.list",), context="115 share")["data"]["list"]
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not row.get("n") or not row.get("fid", row.get("cid")) for row in rows
            ):
                raise AdapterProtocolError("115 分享列表格式异常", reason="invalid_share_list", protocol_drift=True)
            return rows, *self._directory_hints(body, body["data"])

        return self._paginate_by_offset(fetch, convert_item=self._convert_share_item, limit=50, drive_label="115 分享")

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
                for item in self._share_snap_rows(share_session, share_code, receive_code, current_cid):
                    if not item["dir"]:
                        continue
                    new_path = current_path + [{"fid": item["fid"], "file_name": item["file_name"]}]
                    if item["fid"] == target_cid:
                        return new_path
                    next_queue.append((item["fid"], new_path))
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
        """列出用户网盘目录内容（OpenAPI 优先，失败平滑回退 Web `/files`，复用 API-4 offset 分页器）。"""
        if self._has_openapi_credentials():
            open_res = self._ls_dir_openapi(pdir_fid, max_items=max_items)
            if open_res is not None:
                return open_res
        limit = self.get_effective_page_size(1150, max_size=1150)
        api_base = self.get_effective_base_url(self.API_URL)

        def _fetch(offset: int, lim: int) -> tuple[list[Any], Optional[int], Optional[bool]]:
            params = {
                "aid": 1,
                "cid": pdir_fid if pdir_fid else "0",
                "o": "user_ptime",
                "asc": 1,
                "offset": offset,
                "show_dir": 1,
                "limit": lim,
                "type": 0,
                "format": "json",
                "star": 0,
                "suffix": "",
                "natsort": 0,
                "snap": 0,
                "record_open_time": 0,
                "fc_mix": 0,
            }
            resp = self._request(self.auth_session, "GET", f"{api_base}/files", params=params, timeout=(10, 25))
            data = self._safe_json(resp)
            if not data.get("state"):
                raise AdapterProtocolError(str(data.get("error") or "获取目录列表失败"), reason="api_state_false", code=limited(resp, data) or 1)
            if "data" not in data or not isinstance(data.get("data"), list):
                raise AdapterProtocolError(
                    "protocol_drift: 115 Web 列目录响应缺少 data 列表字段",
                    reason="missing_data_list",
                    code=1,
                    protocol_drift=True,
                )
            return data["data"], *self._directory_hints(data)

        info = {}
        try:
            list_merge = self._paginate_by_offset(
                _fetch, page_info=info,
                convert_item=self._convert_dir_item,
                limit=limit,
                max_pages=500,
                max_items=max_items,
                drive_label="115 网盘",
            )
        except AdapterProtocolError as exc:
            return exc.to_error_response()
        except Exception as exc:
            return {"code": 1, "message": f"获取目录失败: {exc}", "data": {"list": []}}
        logger.debug("[115] ls_dir result: %d items", len(list_merge))
        return self._directory_result(list_merge, info, max_items=max_items)

    def list_subtree_files_flat(
        self,
        root_cid: str,
        *,
        max_pages: int = 2000,
        max_items: int = 0,
        start_offset: int = 0,
        on_page_progress: Any = None,
        on_page_items: Any = None,
        cancel_event: Any = None,
    ) -> Dict[str, Any]:
        """v2.49.0 / v2.51.0 / v2.53.0: 115 PB 级扁平流式拉取子树全部文件（`show_dir=0 & cur=0`）。

        v2.53.0 升级要点：
        1. 默认页上限提升至 `2000`（Web 支持 230 万+ 文件 / OpenAPI 40 万+ 文件）；
        2. 支持 `start_offset` 断点续页与 `on_page_items(pages, page_items, next_offset, total_count)` 流式逐页回调（零全量常驻内存）；
        3. 每页内置 HTTP 502/503/504/429/断连/瞬时 `state=False` 指数退避带抖动重试（最多 3 次重试），单页抖动不再白废前几十页进度。
        """
        target_cid = str(root_cid or "0").strip() or "0"
        use_open = self._has_openapi_credentials()
        limit = 200 if use_open else 1150
        offset = max(0, int(start_offset or 0))
        pages = 0
        total_fetched = 0
        total_count, promised = 0, False
        progress = FlatProgress()
        streaming_cb = callable(on_page_items)
        items_out: List[Dict[str, Any]] = []
        truncated = False
        web_order_field = "user_ptime"
        page_retry_backoffs = (1.5, 4.0, 9.0)
        eff_max_pages = max(1, int(max_pages or 2000))

        while pages < eff_max_pages:
            pages += 1
            data: Any = None
            last_err_msg = ""

            for attempt in range(len(page_retry_backoffs) + 1):
                if cancel_event is not None and callable(getattr(cancel_event, "is_set", None)) and cancel_event.is_set():
                    return {
                        "code": 0,
                        "message": "paused",
                        "data": {"list": items_out},
                        "truncated": False,
                        "paused": True,
                        "pages": pages - 1,
                        "fetched": total_fetched,
                        "next_offset": offset,
                        "total_count": total_count,
                        "source": "openapi" if use_open else "web",
                    }
                status_code = 200
                try:
                    if use_open:
                        resp = self._openapi_request(
                            "GET",
                            "/open/ufile/files",
                            params={
                                "cid": target_cid,
                                "limit": limit,
                                "offset": offset,
                                "show_dir": 0,
                                "cur": 0,
                                "type": 0,
                                "o": "user_ptime",
                                "asc": 1,
                            },
                            timeout=(10, 25),
                        )
                        status_code = int(getattr(resp, "status_code", 200) or 200)
                        data = self._safe_json(resp)
                    else:
                        def _fetch_web_flat_page(order_key: str) -> tuple[int, Any]:
                            r = self._request(
                                self.auth_session,
                                "GET",
                                f"{self.API_URL}/files",
                                params={
                                    "aid": 1,
                                    "cid": target_cid,
                                    "o": order_key,
                                    "asc": 1,
                                    "offset": offset,
                                    "show_dir": 0,
                                    "cur": 0,
                                    "limit": limit,
                                    "type": 0,
                                    "format": "json",
                                    "star": 0,
                                    "suffix": "",
                                    "natsort": 0,
                                    "snap": 0,
                                    "record_open_time": 0,
                                    "fc_mix": 0,
                                },
                                timeout=(10, 25),
                            )
                            return int(getattr(r, "status_code", 200) or 200), self._safe_json(r)

                        status_code, data = _fetch_web_flat_page(web_order_field)
                        # U-7: 115 Web 遇目录自定义排序返 errNo=20130827 且带 order 建议值时自动重选并重试 1 次
                        if (
                            isinstance(data, dict)
                            and not data.get("state")
                            and int(data.get("errNo") or data.get("errno") or 0) == 20130827
                            and str(data.get("order") or "").strip()
                            and str(data.get("order") or "").strip() != web_order_field
                        ):
                            web_order_field = str(data["order"]).strip()
                            status_code, data = _fetch_web_flat_page(web_order_field)
                except Exception as exc:
                    last_err_msg = f"115 {'OpenAPI' if use_open else 'Web'} 扁平拉取失败(offset={offset}): {exc}"
                    if attempt < len(page_retry_backoffs):
                        delay = page_retry_backoffs[attempt] + random.uniform(0.2, 0.8)
                        logger.warning("[115] 扁平第 %d 页(offset=%d) 网络异常，%.1fs 后重试 %d/%d: %s", pages, offset, delay, attempt + 1, len(page_retry_backoffs), exc)
                        if self._sleep_cancelable(delay, cancel_event):
                            return {
                                "code": 0,
                                "message": "paused",
                                "data": {"list": items_out},
                                "truncated": False,
                                "paused": True,
                                "pages": pages - 1,
                                "fetched": total_fetched,
                                "next_offset": offset,
                                "total_count": total_count,
                                "source": "openapi" if use_open else "web",
                            }
                        continue
                    return {
                        "code": 1,
                        "message": last_err_msg,
                        "data": {"list": []},
                        "truncated": True,
                        "pages": pages - 1,
                        "fetched": total_fetched,
                        "next_offset": offset,
                        "total_count": total_count,
                    }

                if isinstance(data, dict) and data.get("state"):
                    break

                last_err_msg = str(
                    (data or {}).get("error")
                    or (data or {}).get("message")
                    or f"115 {'OpenAPI' if use_open else 'Web'} 扁平拉取失败(status={status_code})"
                )
                if attempt < len(page_retry_backoffs) and self._is_transient_115_failure(data, status_code):
                    delay = page_retry_backoffs[attempt] + random.uniform(0.2, 0.8)
                    logger.warning(
                        "[115] 扁平第 %d 页(offset=%d) 瞬时异常(status=%s)，%.1fs 后重试 %d/%d: %s",
                        pages,
                        offset,
                        status_code,
                        delay,
                        attempt + 1,
                        len(page_retry_backoffs),
                        last_err_msg,
                    )
                    if self._sleep_cancelable(delay, cancel_event):
                        return {
                            "code": 0,
                            "message": "paused",
                            "data": {"list": items_out},
                            "truncated": False,
                            "paused": True,
                            "pages": pages - 1,
                            "fetched": total_fetched,
                            "next_offset": offset,
                            "total_count": total_count,
                            "source": "openapi" if use_open else "web",
                        }
                    continue
                return {
                    "code": 1,
                    "message": last_err_msg,
                    "data": {"list": []},
                    "truncated": True,
                    "pages": pages - 1,
                    "fetched": total_fetched,
                    "next_offset": offset,
                    "total_count": total_count,
                }
            raw_list = data.get("data")
            declared, more = self._directory_hints(data)
            total_count = max(declared, total_count)
            if not isinstance(raw_list, list) or not raw_list:
                truncated = bool(not isinstance(raw_list, list) or offset < total_count or more or promised)
                break
            promised = more
            page_converted: List[Dict[str, Any]] = []
            for raw in raw_list:
                if not isinstance(raw, dict):
                    continue
                if use_open:
                    if str(raw.get("fc")) == "0":
                        continue
                    fid_val = str(raw.get("fid") or "").strip()
                    pfid_val = str(raw.get("pid") or raw.get("cid") or target_cid).strip()
                    fname_val = str(raw.get("fn") or raw.get("n") or "").strip()
                    if not fid_val or not fname_val:
                        continue
                    page_converted.append(
                        {
                            "fid": fid_val,
                            "parent_fid": pfid_val,
                            "file_name": fname_val,
                            "file_type": 1,
                            "dir": False,
                            "size": int(raw.get("fs") or raw.get("s") or 0),
                            "updated_at": parse_remote_timestamp_ms(raw.get("upt") or raw.get("te")),
                            "pickcode": str(raw.get("pc") or "").strip(),
                            "sha1": str(raw.get("sha1") or raw.get("sha") or "").strip(),
                        }
                    )
                else:
                    if "fid" not in raw:
                        continue
                    conv = self._convert_dir_item(raw)
                    conv["parent_fid"] = str(raw.get("cid") or raw.get("pid") or target_cid).strip()
                    page_converted.append(conv)

            if not progress.accept(data, page_converted, offset):
                truncated = True
                break
            offset += len(raw_list)
            total_fetched += len(page_converted)
            if max_items > 0 and total_fetched >= max_items:
                keep = max(0, len(page_converted) - (total_fetched - max_items))
                page_converted = page_converted[:keep]
                total_fetched = max_items
                truncated = True

            if streaming_cb:
                cb_res = on_page_items(pages, page_converted, offset, int(total_count or 0))
                if cb_res is False:
                    return {
                        "code": 0,
                        "message": "stopped_by_consumer",
                        "data": {"list": []},
                        "truncated": True,
                        "paused": bool(cancel_event is not None and callable(getattr(cancel_event, "is_set", None)) and cancel_event.is_set()),
                        "pages": pages,
                        "fetched": total_fetched,
                        "next_offset": offset,
                        "total_count": total_count,
                        "source": "openapi" if use_open else "web",
                    }
            else:
                items_out.extend(page_converted)

            if callable(on_page_progress):
                try:
                    on_page_progress(pages, total_fetched, int(total_count or 0))
                except Exception as prog_exc:
                    logger.debug("115 flat page progress callback skipped: %s", prog_exc)
            if truncated:
                break
            if (total_count and offset >= total_count) or len(raw_list) < limit or more is False:
                truncated = bool(more or offset < total_count)
                break
            if pages >= eff_max_pages:
                truncated = True
                break

        return {
            "code": int(bool(truncated and not max_items)),
            "message": "文件列表不完整，请稍后重新扫描" if truncated else "success",
            "data": {"list": items_out},
            "truncated": truncated,
            "pages": pages,
            "fetched": total_fetched,
            "next_offset": offset,
            "total_count": total_count,
            "source": "openapi" if use_open else "web",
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
        self._apply_proxy_to_session(save_session)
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
        except Exception:
            return {
                "code": 1,
                "message": "访问分享页面失败，请稍后重试",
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
        try:
            resp = self._request(save_session, "POST", url, data=data, timeout=30, idempotent=False)
            result = self._safe_json(resp)
        except Exception as exc:
            logger.warning("115 receive unconfirmed error=%s", type(exc).__name__)
            return {"code": -1, "uncertain": True, "message": type(exc).__name__, "data": {}}
        if not result.get("state"):
            if result.get("uncertain") or "state" not in result or resp.status_code >= 500 or resp.status_code == 408:
                return {"code": -1, "uncertain": True, "message": "115 转存回执不确定", "data": {}}
            return {"code": 1, "message": result.get("error") or "转存失败", "data": {}}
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
                if existing_dir:
                    current_cid = positive_id(existing_dir.get("fid"))
                    if not current_cid:
                        return {"code": 1, "message": "无法确认上级目录，已停止创建"}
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
                    current_cid = positive_id(result.get("cid") or result.get("file_id"))
                    if current_cid:
                        continue

                # 目录可能是并发创建成功，或接口成功但未返回 cid，重新按当前层路径解析一次
                existing = self.get_fids([current_path])
                if existing and existing[0].get("dir") and positive_id(existing[0].get("fid")):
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

    def delete(self, filelist: List[str], *, expected_parent_fid: str = "0") -> Dict:
        """Bind managed deletes to the parent observed in the fresh listing."""
        if not isinstance(filelist, list) or not filelist or not all(positive_id(fid) for fid in filelist):
            return {"code": 1, "message": "无法确认要回收的文件，已停止删除"}
        if str(expected_parent_fid) != "0" and not positive_id(expected_parent_fid):
            return {"code": 1, "message": "无法确认文件所在的目录，已停止删除"}
        data = {"pid": str(expected_parent_fid)}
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

        from datetime import datetime, timedelta, timezone, timezone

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
        - `record_ids` 仅为 None 时传 `tid=""` 清空整个回收站；
        - `password` 为 6 位 115 安全密钥；未填写时按 p115client 约定传 `"000000"`（115 关闭安全密钥校验时直接通过）。
        """
        raw_pwd = str(password if password is not None else (self.config or {}).get("recycle_password") or "").strip()
        pwd_param = f"{raw_pwd:>06}" if raw_pwd else "000000"
        cleaned = [str(rid).strip() for rid in (record_ids or []) if str(rid).strip()]
        if record_ids is not None and (not isinstance(record_ids, list) or not cleaned
                                       or len(cleaned) != len(record_ids)
                                       or any(r in {"0", "None", "False", "True"} or not re.fullmatch(r"[A-Za-z0-9_-]+", r) for r in cleaned)):
            return {"code": 1, "message": "请选择有效的回收站记录，已停止清理"}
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

    def list_replica_directory(self, path: str) -> list[dict]:
        from .replica_directory import replica_directory
        chain, rows = replica_directory(self, path)
        return [dict(row, verified_parent_fid=chain[-1]) for row in rows]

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
            for idx, part in enumerate(parts):
                listing = self.ls_dir(current_cid)
                if listing.get("code") != 0 or listing.get("truncated"):
                    break
                matches = [it for it in listing["data"]["list"] if it.get("file_name") == part]
                if len(matches) != 1:
                    break
                target = matches[0]
                if any(str(target[k]) != current_cid for k in ("pid", "parent_fid", "parent_id", "pdir_fid", "cid") if k in target):
                    break
                current_cid = positive_id(target.get("fid"))
                if not current_cid or (idx < len(parts) - 1 and not target.get("dir")):
                    break
            else:
                results.append({"file_path": f"/{path}", "fid": current_cid, "dir": target.get("dir")})
        return results

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """解析 115 分享链接（委托单一真相源 extract_share_url_for_adapter）。"""
        from app.services.resource_share_identity import extract_share_url_for_adapter

        return extract_share_url_for_adapter(url, drive_type="115", default_pdir_fid=0)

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
        digests = {}
        if not is_dir:
            for algo, length, keys in (("md5", 32, ("md5", "MD5")), ("sha1", 40, ("sha1", "sha", "Sha1", "SHA1"))):
                for key in keys:
                    value = str(item.get(key) or "").strip().lower()
                    if value.startswith('"') and value.endswith('"'):
                        value = value[1:-1]
                    if len(value) == length and re.fullmatch("[a-f0-9]+", value):
                        digests[algo] = value
                        break
        return {
            **digests,
            "fid": own_id,
            "file_name": item.get("n", ""),
            "file_type": 0 if is_dir else 1,
            "dir": bool(is_dir),
            "size": item.get("s", 0),
            "updated_at": parse_remote_timestamp_ms(item.get("t")),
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
        raw_t = item.get("te") or item.get("t") or 0
        updated_val = self._parse_115_time_ms(raw_t)
        return {
            **self._parent_fields(item, is_dir),
            "fid": own_id,
            "file_name": item.get("n", ""),
            "file_type": 0 if is_dir else 1,
            "dir": bool(is_dir),
            "size": int(item.get("s", 0) or 0),
            "updated_at": updated_val,
            "obj_category": self._get_category(item.get("ico", "")),
            "pickcode": str(item.get("pc") or ""),
            "sha1": str(item.get("sha") or item.get("sha1") or ""),
        }

    def _lookup_pickcode_by_fid(self, file_id: str) -> str:
        """根据 115 文件 fid 反查 pick_code（v2.50.0 M-13 / v2.61.3 PB-07：风控/鉴权异常直抛禁吞错防退化扫盘放大 405）。"""
        fid = str(file_id or "").strip()
        if not fid:
            return ""

        def _is_pickcode_auth_or_risk(msg: Any = "", errno_val: Any = None, status_code: Any = None) -> bool:
            if status_code is not None:
                sc_str = str(status_code).strip()
                if sc_str.isdigit() and int(sc_str) in (401, 403, 405, 429):
                    return True
            code_s = str(errno_val or "").strip()
            if code_s in ("401", "403", "405", "40501", "429", "99"):
                return True
            low = str(msg or "").lower()
            return any(
                kw in low
                for kw in (
                    "401",
                    "403",
                    "405",
                    "40501",
                    "429",
                    "err=99",
                    "errno\":99",
                    "风控",
                    "频控",
                    "限流",
                    "登录",
                    "重新登录",
                    "unauthorized",
                    "forbidden",
                    "too many requests",
                    "rate limit",
                    "captcha",
                    "验证码",
                )
            )

        if self._has_openapi_credentials() and not self._has_web_cookie():
            try:
                resp = self._openapi_request("GET", "/open/folder/get_info", params={"file_id": fid}, timeout=15)
                status_code = int(getattr(resp, "status_code", 0) or 0)
                data = self._safe_json(resp)
                if isinstance(data, dict) and data.get("state"):
                    info = data.get("data")
                    if isinstance(info, list) and info:
                        info = info[0]
                    if isinstance(info, dict):
                        pc = str(info.get("pick_code") or info.get("pc") or "").strip()
                        if pc:
                            return pc
                errno_val = data.get("errno") or data.get("code") if isinstance(data, dict) else None
                err_msg = str(
                    (data.get("error") or data.get("message") or data.get("msg") or "")
                    if isinstance(data, dict)
                    else ""
                ).strip()
                if _is_pickcode_auth_or_risk(err_msg, errno_val=errno_val, status_code=status_code):
                    raise RuntimeError(
                        f"115 OpenAPI 查询 pick_code 触发鉴权/风控 (HTTP {status_code}, errno={errno_val}): {err_msg}"
                    )
            except RuntimeError:
                raise
            except Exception as exc:
                if _is_pickcode_auth_or_risk(str(exc)):
                    raise
                logger.debug("[115] OpenAPI lookup pick_code failed fid=%s err=%s", fid, exc)
            return ""
        if not self._has_web_cookie():
            return ""
        resp = self._request(
            self.auth_session,
            "GET",
            f"{self.API_URL}/files/get_info",
            params={"file_id": fid},
            timeout=15,
        )
        status_code = int(getattr(resp, "status_code", 0) or 0)
        data = self._safe_json(resp)
        if isinstance(data, dict) and data.get("state"):
            info = data.get("data")
            if isinstance(info, list) and info:
                info = info[0]
            if isinstance(info, dict):
                pc = str(info.get("pick_code") or info.get("pc") or "").strip()
                if pc:
                    return pc
        errno_val = data.get("errno") or data.get("errNo") or data.get("code") if isinstance(data, dict) else None
        err_msg = str(
            (data.get("error") or data.get("message") or data.get("msg") or "")
            if isinstance(data, dict)
            else ""
        ).strip()
        if _is_pickcode_auth_or_risk(err_msg, errno_val=errno_val, status_code=status_code):
            raise RuntimeError(
                f"115 查询 pick_code 触发鉴权/风控 (HTTP {status_code}, errno={errno_val}): {err_msg}"
            )
        return ""

    def get_download_url_by_fid(self, file_id: str, user_agent: str = "", *, pickcode: str = "") -> str:
        """v2.30.0 / v2.50.0: 获取 115 网盘 UA 绑定直链（优先 OpenAPI，仅当具备真 Web Cookie 时才回退 m115）。"""
        pc = str(pickcode or "").strip()
        if not pc:
            pc = self._lookup_pickcode_by_fid(file_id)
        if not pc:
            raise RuntimeError(f"115 未找到文件 pick_code（fid={file_id}）")

        from app.core.playback_contract import DEFAULT_115_DOWNLOAD_UA

        ua = str(user_agent or "").strip() or DEFAULT_115_DOWNLOAD_UA
        def _is_115_risk_or_ratelimit(msg: str, errno_val: Any = None) -> bool:
            low = str(msg or "").lower()
            code_s = str(errno_val or "").strip()
            if code_s in ("405", "40501", "429", "99", "40140121") or "40140121" in low:
                return True
            return any(
                kw in low
                for kw in (
                    "405",
                    "40501",
                    "429",
                    "验证码",
                    "captcha",
                    "风控",
                    "频控",
                    "限流",
                    "频繁",
                    "稍后再试",
                    "账号异常",
                    "rate limit",
                    "too many requests",
                )
            )

        if self._has_openapi_credentials():
            try:
                open_url = self._get_downurl_openapi(pc, ua)
                if open_url:
                    return open_url
            except Exception as exc:
                if _is_115_risk_or_ratelimit(str(exc)):
                    raise RuntimeError(f"115 OpenAPI 触发风控或频控（fid={file_id}）: {exc}") from exc
                if not self._has_web_cookie():
                    raise RuntimeError(f"115 OpenAPI 获取直链失败（fid={file_id}）: {exc}") from exc
                logger.warning("[115] OpenAPI downurl failed fid=%s, falling back to m115: %s", file_id, exc)
        if not self._has_web_cookie():
            raise RuntimeError(f"115 纯 OpenAPI 账号无法回退 Web m115 直链（fid={file_id}）")
        key = os.urandom(16)
        endpoints = [
            ("https://proapi.115.com/app/chrome/downurl", json.dumps({"pickcode": pc}, separators=(",", ":")).encode("utf-8")),
            ("https://proapi.115.com/android/2.0/ufile/download", json.dumps({"pick_code": pc}, separators=(",", ":")).encode("utf-8")),
        ]
        last_err = ""
        class _Cloud115RateLimitError(RuntimeError):
            """M-13: 115 风控/频控专用异常，立即跳出多端点回退循环避免连打 2 次加倍触发 405/429。"""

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
                    retry_on=(500, 502, 503, 504),
                    raise_on_retry_exhausted=False,
                )
                http_status = int(getattr(resp, "status_code", 0) or 0)
                payload = self._safe_json(resp)
                if not isinstance(payload, dict) or not payload.get("state"):
                    err_no = (payload or {}).get("errno") or (payload or {}).get("errNo") or (payload or {}).get("code") if isinstance(payload, dict) else http_status
                    last_err = str((payload or {}).get("msg") or (payload or {}).get("error") or f"115 downurl 返回失败 (http={http_status}, code={err_no})")
                    if http_status in (405, 429) or _is_115_risk_or_ratelimit(last_err, err_no):
                        raise _Cloud115RateLimitError(
                            f"115 m115 触发风控/频控（http={http_status}, code={err_no}）: {last_err}"
                        )
                    continue
                enc_data = str(payload.get("data") or "").strip()
                if not enc_data:
                    last_err = "115 downurl 缺少加密 data"
                    continue
                decoded_bytes = m115_decode(enc_data, key)
                decoded_obj = json.loads(decoded_bytes.decode("utf-8", errors="ignore"))
                if direct := download_url(decoded_obj):
                    return direct
                last_err = "115 downurl 解密后未包含有效直链"
            except _Cloud115RateLimitError:
                raise
            except Exception as exc:
                last_err = str(exc)
                exc_status = int(getattr(getattr(exc, "response", None), "status_code", 0) or 0)
                if exc_status in (405, 429) or _is_115_risk_or_ratelimit(last_err, exc_status):
                    raise _Cloud115RateLimitError(
                        f"115 m115 触发风控/频控（http={exc_status}）: {last_err}"
                    ) from exc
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
        return {
            "fid": fid,
            "url": url,
            "file_name": str(target_item.get("file_name") or ""),
            "pickcode": pc,
            "size": int(target_item.get("size") or 0),
        }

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
        from app.core.cloud115_identity import extract_115_uid

        return extract_115_uid({"UID": self.auth_session.cookies.get("UID")}) or extract_115_uid(self.cookie)

    def _fetch_offline_sign(self) -> tuple[str, str, str]:
        """获取 115 离线接口所需的 uid / sign / time。"""
        uid = self._extract_uid_from_cookie()
        resp = self.auth_session.get("https://115.com/?ct=offline&ac=space", timeout=DEFAULT_HTTP_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json() if resp.text else {}
        sign = str((payload or {}).get("sign") or "").strip()
        ts = str((payload or {}).get("time") or int(time.time())).strip()
        if not uid:
            uid = str((payload or {}).get("uid") or "").strip()
        return uid, sign, ts

    def _resolve_or_create_offline_cid(self, save_dir: str) -> str:
        return offline_cid(self, save_dir)

    def submit_offline(self, urls: list[str], *, save_dir: str = "/离线下载") -> dict[str, Any]:
        clean_urls = [str(u or "").strip() for u in (urls or []) if str(u or "").strip()]
        if not clean_urls:
            raise ValueError("OFFLINE_SUBMIT_FAILED: 离线下载链接列表不能为空")
        wp_path_id = positive_id(self._resolve_or_create_offline_cid(save_dir))
        if not wp_path_id:
            raise RuntimeError("OFFLINE_SUBMIT_FAILED: 无法确认离线下载文件夹，已停止提交")
        uid, sign, ts = self._fetch_offline_sign()
        form: dict[str, Any] = {"wp_path_id": wp_path_id, "uid": uid, "sign": sign, "time": ts, "savepath": ""}
        if len(clean_urls) == 1:
            form["url"] = clean_urls[0]
            endpoint = "https://115.com/web/lixian/?ct=lixian&ac=add_task_url"
        else:
            for idx, u in enumerate(clean_urls):
                form[f"url[{idx}]"] = u
            endpoint = "https://115.com/web/lixian/?ct=lixian&ac=add_task_urls"

        resp = self.auth_session.post(endpoint, data=form, timeout=DEFAULT_HTTP_TIMEOUT, allow_redirects=False)
        resp.raise_for_status()
        payload = resp.json() if resp.text else {}
        if not isinstance(payload, dict):
            raise RuntimeError("OFFLINE_SUBMIT_FAILED: 115 未确认离线任务是否提交成功")
        if payload.get("state") not in (True, 1):
            err = str((payload or {}).get("error_msg") or (payload or {}).get("errtype") or "115 离线提交失败")
            raise RuntimeError(f"OFFLINE_SUBMIT_FAILED: {err}")

        results = payload.get("result") or []
        if not isinstance(results, list) or any(not isinstance(r, dict) or r.get("state", True) not in (True, 1) for r in results):
            raise RuntimeError("OFFLINE_SUBMIT_FAILED: 115 未确认离线任务是否提交成功")
        first = results[0] if results else payload
        info_hash = str(first.get("info_hash") or payload.get("info_hash") or "").strip()
        # URL 或本地提取的 BTIH 只供查询。删文件还需要提交回执与远端结果一致。
        receipt = {}
        if info_hash and len(clean_urls) == 1 and first.get("state", True) and len(results) <= 1:
            receipt = {"hash": info_hash, "file_id": str(first.get("file_id") or ""),
                       "task_id": str(first.get("task_id") or "")}
        if not info_hash:
            m = re.search(r"^magnet:.*?btih:([a-zA-Z0-9]{32,40})", clean_urls[0], re.IGNORECASE)
            info_hash = m.group(1).lower() if m else clean_urls[0]
        return {"task_id": info_hash, "wp_path_id": wp_path_id, "receipt": receipt, "raw": payload}

    def list_offline(self) -> list[dict[str, Any]]:
        uid, sign, ts = self._fetch_offline_sign()
        resp = self.auth_session.post(
            "https://115.com/web/lixian/?ct=lixian&ac=task_lists",
            data={"page": 1, "uid": uid, "sign": sign, "time": ts},
            timeout=DEFAULT_HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = self._safe_json_dict(resp, required_keys=("tasks",), context="115 offline")
        tasks = payload["tasks"]
        if not isinstance(tasks, list):
            raise AdapterProtocolError("115 离线列表格式异常", reason="invalid_tasks", protocol_drift=True)
        out: list[dict[str, Any]] = []
        for item in tasks or []:
            if not isinstance(item, dict):
                continue
            status_num = int(item.get("status", 0) or 0)
            pct = float(item.get("percentDone") or 0.0)
            if status_num < 0:
                state = "failed"
            elif status_num == 2 or pct >= 100.0:
                state = "done"
            else:
                state = "running" if status_num == 1 else "pending"
            out.append({"task_id": str(item.get("info_hash") or ""), "url": str(item.get("url") or ""),
                        "remote_id": str(item.get("task_id") or ""), "wp_path_id": item.get("wp_path_id"),
                        "name": str(item.get("name") or ""), "state": state, "percent": round(pct, 1),
                        "size": int(item.get("size") or 0), "file_id": str(item.get("file_id") or "")})
        return out

    @staticmethod
    def _offline_key(value):
        value = str(value or "").strip()
        # 仅协议和主机允许忽略大小写。用户信息、路径、查询及片段按原文比较。
        match = re.match(r"^([\w+.-]+://)([^/?#]*)(.*)$", value)
        if match:
            user, sep, host = match[2].rpartition("@")
            return match[1].lower() + user + sep + host.lower() + match[3]
        return value.lower() if ":" not in value else value

    def query_offline(self, task_id: str) -> dict[str, Any]:
        key = self._offline_key(task_id)
        matches = [item for item in self.list_offline() if key and key in (
            self._offline_key(item.get("task_id")), self._offline_key(item.get("url")))]
        if len(matches) != 1:
            done = bool(matches) and all(m["state"] == "done" for m in matches)
            return {"state": "done" if done else "pending", "percent": 0.0, "files": [], "ambiguous": bool(matches), "error": None}
        item = matches[0]
        return {"state": item["state"], "percent": item.get("percent", 0.0),
                "matched_hash": item.get("task_id"), "remote_id": item.get("remote_id"),
                "wp_path_id": item.get("wp_path_id"),
                "files": [{"name": item["name"], "size": item.get("size"), "file_id": item.get("file_id")}]
                if item.get("name") else [], "error": None if item["state"] != "failed" else "115 离线任务下载失败"}

    supports_create_share: bool = True

    def create_share(self, fids: List[str], *, expire_days: int = 1, password: str = "") -> Dict[str, Any]:
        from app.extensions.adapters.drive_share_ops import cloud115_create_share
        return cloud115_create_share(self, fids, expire_days=expire_days, password=password)

    def list_created_shares(self, *, since, until, ids_only=False):
        from app.extensions.adapters.drive_share_ops import cloud115_list_shares
        return cloud115_list_shares(self, since=since, until=until, ids_only=ids_only)

    def delete_share(self, share_id: str) -> Dict[str, Any]:
        from app.extensions.adapters.drive_share_ops import cloud115_delete_share
        return cloud115_delete_share(self, share_id)
