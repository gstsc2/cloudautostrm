# -*- coding: utf-8 -*-
"""
云盘适配器基类
定义所有网盘适配器必须实现的接口
"""
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional, Tuple
import hashlib
import logging
import random
import re
import threading
import time


logger = logging.getLogger(__name__)

# v2.37.1: 按网盘驱动默认安全请求间隔（秒）——覆盖基类过激的 0.05-0.10s，防高频风控/封号
_DEFAULT_DRIVE_RATE_LIMITS: dict[str, tuple[float, float]] = {
    "115": (0.70, 1.00),
    "aliyun": (0.25, 0.45),
    "quark": (0.20, 0.35),
    "uc": (0.20, 0.35),
    "baidu": (0.20, 0.35),
    "xunlei": (0.20, 0.35),
    "cloud189": (0.15, 0.28),
    "cloud139": (0.15, 0.28),
    "123pan": (0.15, 0.28),
    "guangya": (0.12, 0.22),
}
_FALLBACK_DRIVE_RATE_LIMIT: tuple[float, float] = (0.10, 0.20)

# v2.37.1: 进程级「驱动 + 账号指纹」共享节流槽位，避免多线程各 new 适配器导致实例级锁失效
_GLOBAL_RATE_LIMIT_GUARD = threading.Lock()
_GLOBAL_RATE_LIMIT_SLOTS: dict[str, tuple[threading.Lock, list[float]]] = {}


def _get_global_rate_limit_slot(key: str) -> tuple[threading.Lock, list[float]]:
    with _GLOBAL_RATE_LIMIT_GUARD:
        slot = _GLOBAL_RATE_LIMIT_SLOTS.get(key)
        if slot is None:
            slot = (threading.Lock(), [0.0])
            _GLOBAL_RATE_LIMIT_SLOTS[key] = slot
        return slot


def reset_global_rate_limit_slots() -> None:
    """清理进程级节流状态（仅供测试隔离使用）。"""
    from app.extensions.runtime.drive_op import account_health_gatekeeper, reset_drive_pacers

    with _GLOBAL_RATE_LIMIT_GUARD:
        _GLOBAL_RATE_LIMIT_SLOTS.clear()
    reset_drive_pacers()
    account_health_gatekeeper.reset()


class BaseCloudDriveAdapter(ABC):
    """云盘适配器抽象基类"""

    # 网盘类型标识
    DRIVE_TYPE = "base"
    DRIVE_NAME = "基础网盘"
    CONFIG_FORMAT = "raw"
    # 网盘签到附加说明（仅实现 sign_in 的子类按需填写，如夸克需手机 App 参数）
    SIGN_IN_NOTE: str = ""
    # F-067: 离线下载能力标记（子类按支持度覆盖）
    supports_offline: bool = False
    offline_supported_schemes: tuple[str, ...] = ("magnet",)
    # R2-128: 文件移动能力标记（子类实现 move_files 后必须置 True；基类默认不支持并抛 NotImplementedError）
    supports_move: bool = False
    # R2-149 / R2-151: 删除语义与原生回收站能力位（子类按真实行为覆盖）
    # delete_semantics: "recycle" | "permanent" | "unknown"
    delete_semantics: str = "unknown"
    supports_recycle: bool = False
    default_config: dict[str, Any] = {"cookie": ""}
    config_fields: list[dict[str, Any]] = [
        {
            "key": "cookie",
            "label": "Cookie",
            "description": "登录态原文，按驱动要求填写。",
            "input_type": "textarea",
            "required": True,
            "secret": True,
            "placeholder": "",
        }
    ]

    def __init__(
        self,
        cookie: str = "",
        index: int = 0,
        config: dict[str, Any] | None = None,
        *,
        no_login: bool = False,
    ):
        self.config = self.resolve_runtime_config(config=config, cookie=cookie)
        self.cookie = self.serialize_config(self.config)
        self.index = index + 1
        self.is_active = False
        self.nickname = ""
        self.no_login = bool(no_login)
        self.last_init_error: str | None = None

        min_iv, max_iv = _DEFAULT_DRIVE_RATE_LIMITS.get(
            str(self.DRIVE_TYPE or "").strip().lower(),
            _FALLBACK_DRIVE_RATE_LIMIT,
        )
        self._rate_limit_min_interval = min_iv
        self._rate_limit_max_interval = max_iv
        cookie_text = str(self.cookie or "").strip()
        if cookie_text:
            fp = hashlib.sha256(cookie_text.encode("utf-8", errors="ignore")).hexdigest()[:12]
            self._rate_limit_key = f"{str(self.DRIVE_TYPE or 'base').lower()}:{fp}"
            self._rate_limit_lock, self._global_last_request_box = _get_global_rate_limit_slot(
                self._rate_limit_key
            )
        else:
            self._rate_limit_key = f"{str(self.DRIVE_TYPE or 'base').lower()}:anon:{id(self)}"
            self._rate_limit_lock = threading.Lock()
            self._global_last_request_box = [0.0]
        self._last_request_at = self._global_last_request_box[0]

        self.savepath_fid: Dict[str, str] = {"/": "0"}

    def _throttle_request(self) -> None:
        from app.extensions.runtime.drive_op import (
            get_current_drive_priority,
            get_drive_pacer,
            is_adapter_throttle_bypassed,
        )

        # v2.46.1: 扫盘引擎接管统一令牌桶时跳过适配器内层 sleep，彻底消除双/三重叠睡
        if is_adapter_throttle_bypassed():
            return
        min_iv = max(0.02, float(getattr(self, "_rate_limit_min_interval", 0.1) or 0.1))
        max_iv = max(min_iv, float(getattr(self, "_rate_limit_max_interval", min_iv) or min_iv))
        avg_iv = (min_iv + max_iv) / 2.0
        pacer = get_drive_pacer(
            self._rate_limit_key,
            base_rps=max(0.2, 1.0 / max(avg_iv, 0.05)),
            min_rps=0.1,
            max_rps=max(4.0, 1.0 / max(min_iv, 0.05)),
            jitter_ratio=0.15,
        )
        # 锁外 sleep + 播放高优抢占后台扫盘
        interval_override = random.uniform(min_iv, max_iv)
        pacer.acquire(
            priority=get_current_drive_priority(),
            min_interval_override=interval_override,
        )
        now = time.monotonic()
        self._last_request_at = now
        self._global_last_request_box[0] = now

    def _apply_proxy_to_session(self, sess_obj: Any, *, pool_connections: int = 16, pool_maxsize: int = 32) -> None:
        """M-09: 统一为适配器持久 Session 装配连接池与单账号独立代理（如已配置）。"""
        if sess_obj is None or not hasattr(sess_obj, "mount"):
            return
        from app.core.net_safety import normalize_account_proxy_url
        from app.extensions.runtime.drive_op import configure_session_pool

        configure_session_pool(sess_obj, pool_connections=pool_connections, pool_maxsize=pool_maxsize)
        raw_proxy = str((self.config or {}).get("proxy_url") or "").strip()
        norm_proxy = normalize_account_proxy_url(raw_proxy) if raw_proxy else ""
        if norm_proxy:
            sess_obj.trust_env = False
            sess_obj.proxies = {"http": norm_proxy, "https": norm_proxy}

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        session: Any = None,
        attempts: int = 3,
        retry_on: tuple[int, ...] = (429, 500, 502, 503, 504),
        backoff: tuple[float, ...] = (0.6, 1.4),
        jitter: tuple[float, float] | None = None,
        throttle: bool = True,
        should_retry_response: Optional[Callable[[Any], bool]] = None,
        raise_on_retry_exhausted: bool = True,
        **kw,
    ) -> Any:
        """R2-148 / Batch A2 / P1-4 (M-30): 统一可重试 HTTP 请求入口（默认节流与 30s 超时、抖动指数退避、业务码重试）。"""
        import requests

        kw.setdefault("timeout", 30)

        max_attempts = max(1, int(attempts))
        retry_codes = set(int(c) for c in retry_on)
        url_tail = str(url or "").split("?", 1)[0][-80:]
        eff_session = session if session is not None else getattr(self, "_session", None)
        caller = eff_session.request if eff_session is not None else requests.request

        def _compute_delay(attempt_num: int) -> float:
            if jitter is not None:
                lo, hi = float(jitter[0]), float(jitter[1])
                if hi < lo:
                    lo, hi = hi, lo
                return max(0.0, random.uniform(lo, hi) * (2 ** (attempt_num - 1)))
            if backoff:
                return max(0.0, float(backoff[min(attempt_num - 1, len(backoff) - 1)]))
            return 0.6 * attempt_num

        transient_errors = (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError,
            requests.exceptions.ProxyError,
        )

        for attempt in range(1, max_attempts + 1):
            if throttle:
                self._throttle_request()
            try:
                resp = caller(method, url, **kw)
            except transient_errors as exc:
                if attempt < max_attempts:
                    delay = _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 网络异常重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs",
                        self.DRIVE_TYPE,
                        url_tail,
                        type(exc).__name__,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise

            status_code = getattr(resp, "status_code", None)
            if status_code in retry_codes:
                from app.extensions.runtime.drive_op import (
                    account_health_gatekeeper,
                    get_drive_pacer,
                    parse_retry_after,
                )

                resp_headers = getattr(resp, "headers", None) or {}
                retry_after_sec = parse_retry_after(resp_headers.get("Retry-After"))
                if status_code == 429:
                    get_drive_pacer(self._rate_limit_key).record_rate_limit(retry_after=retry_after_sec)
                    account_health_gatekeeper.record_rate_limit(
                        self._rate_limit_key,
                        cooldown_sec=retry_after_sec or 30.0,
                        reason=f"http_429:{url_tail}",
                    )
                if attempt < max_attempts:
                    delay = retry_after_sec if (retry_after_sec is not None and retry_after_sec <= 30.0) else _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 状态重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs retry_after=%s",
                        self.DRIVE_TYPE,
                        url_tail,
                        status_code,
                        attempt,
                        max_attempts,
                        delay,
                        retry_after_sec,
                    )
                    time.sleep(delay)
                    continue
                if raise_on_retry_exhausted and hasattr(resp, "raise_for_status"):
                    resp.raise_for_status()
                return resp

            if should_retry_response is not None and should_retry_response(resp):
                if attempt < max_attempts:
                    delay = _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 业务限流重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs",
                        self.DRIVE_TYPE,
                        url_tail,
                        status_code,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                return resp

            return resp
        raise RuntimeError(f"HTTP 请求重试耗尽 url_tail={url_tail}")

    @classmethod
    def supports_sign_in_capability(cls) -> bool:
        """动态检测子类是否覆写了 sign_in，作为前后端/调度层签到能力的唯一真实来源。"""
        return cls.sign_in is not BaseCloudDriveAdapter.sign_in

    @classmethod
    def get_config_meta(cls) -> dict[str, Any]:
        return {
            "drive_name": getattr(cls, "DRIVE_NAME", getattr(cls, "DRIVE_TYPE", "base")),
            "config_format": getattr(cls, "CONFIG_FORMAT", "raw"),
            "default_config": dict(getattr(cls, "default_config", {}) or {}),
            "config_fields": list(getattr(cls, "config_fields", []) or []),
            "supports_sign_in": cls.supports_sign_in_capability(),
            "sign_in_note": str(getattr(cls, "SIGN_IN_NOTE", "") or ""),
        }

    @classmethod
    def normalize_config(cls, config: dict[str, Any] | None) -> dict[str, Any]:
        result = dict(getattr(cls, "default_config", {}) or {})
        for key, value in (config or {}).items():
            result[key] = value
        return result

    _NON_CREDENTIAL_CONFIG_KEYS = {
        "lsdir_cache_path",
        "static_lsdir_cache_path",
        "strm_scan_path",
        "strm_output_subdir",
        "302_path",
        "302Path",
        "cas_root_dir",
        "family_id",
        "familyId",
        "scan_rps",
        "scan_concurrency",
        "proxy_url",
        "dl2_weight",
        "dl2_max_qps",
        "dl2_daily_redirect_limit",
        "account_group",
        "recycle_password",
        "default_transfer_dir",
        "default_library_root",
    }

    @classmethod
    def sanitize_cookie_header_pairs(
        cls,
        pairs: dict[str, Any],
        *,
        reserved_keys: set[str] | None = None,
    ) -> tuple[dict[str, str], str]:
        """R2-30 + R2-34: 过滤非 Cookie 配置键并保证 HTTP Cookie 头严格满足 latin-1 编码安全。"""
        from urllib.parse import quote

        skip = set(cls._NON_CREDENTIAL_CONFIG_KEYS) | set(reserved_keys or ())
        safe_dict: dict[str, str] = {}
        for raw_k, raw_v in (pairs or {}).items():
            k = str(raw_k or "").strip()
            if not k or k in skip:
                continue
            v = str(raw_v or "").strip()
            if not v:
                continue
            try:
                k.encode("latin-1")
            except UnicodeEncodeError:
                logger.warning("[%s] 跳过含非 ASCII 字符的 Cookie 键名: %r", cls.DRIVE_TYPE, k)
                continue
            try:
                v.encode("latin-1")
                safe_v = v
            except UnicodeEncodeError:
                logger.warning("[%s] Cookie 键 %s 含非 ASCII 字符，已自动 URL 编码防 latin-1 崩溃", cls.DRIVE_TYPE, k)
                safe_v = quote(v, safe="!$&'()*+,-./:;=?@_~")
            safe_dict[k] = safe_v
        header = "; ".join(f"{k}={v}" for k, v in safe_dict.items())
        header = header.encode("latin-1", "ignore").decode("latin-1")
        return safe_dict, header
    _ALT_CREDENTIAL_KEYS = (
        "refresh_token",
        "access_token",
        "query_token",
        "token",
        "ssoncookie",
        "cookiejar",
        "password",
    )

    @classmethod
    def _parse_kv_pairs(cls, raw: str) -> dict[str, str]:
        parsed: dict[str, str] = {}
        for chunk in raw.split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            key, value = chunk.split("=", 1)
            parsed[key.strip()] = value.strip()
        return parsed

    @classmethod
    def _looks_like_alt_kv_cookie(cls, raw_cookie: str, config: dict[str, Any], primary_key: str) -> bool:
        first_chunk = raw_cookie.split(";", 1)[0].strip()
        if "=" not in first_chunk:
            return False
        first_key = first_chunk.split("=", 1)[0].strip()
        if not first_key or first_key == primary_key:
            return False
        return first_key in config or first_key in cls._ALT_CREDENTIAL_KEYS

    @classmethod
    def deserialize_cookie(cls, cookie: str | None) -> dict[str, Any]:
        config = cls.normalize_config(None)
        raw_cookie = str(cookie or "").strip()
        if not raw_cookie:
            return config
        primary_key = cls.primary_config_key()
        if getattr(cls, "CONFIG_FORMAT", "raw") == "kv" or cls._looks_like_alt_kv_cookie(raw_cookie, config, primary_key):
            parsed = cls._parse_kv_pairs(raw_cookie)
            for key, default_value in config.items():
                if key not in parsed:
                    continue
                if isinstance(default_value, bool):
                    config[key] = str(parsed[key]).strip().lower() in ("1", "true", "yes", "on")
                elif isinstance(default_value, int) and not isinstance(default_value, bool):
                    try:
                        config[key] = int(parsed[key])
                    except ValueError:
                        config[key] = parsed[key]
                else:
                    config[key] = parsed[key]
            for key, value in parsed.items():
                if key not in config:
                    config[key] = value
            return config
        config[primary_key] = raw_cookie
        return config

    @classmethod
    def resolve_runtime_config(
        cls,
        *,
        config: dict[str, Any] | None = None,
        cookie: str | None = None,
    ) -> dict[str, Any]:
        if config is not None:
            return cls.normalize_config(config)
        return cls.deserialize_cookie(cookie)

    @classmethod
    def _has_alt_credentials(cls, payload: dict[str, Any], primary_key: str) -> bool:
        secret_keys = {
            str(f.get("key") or "")
            for f in (getattr(cls, "config_fields", []) or [])
            if f.get("secret") and str(f.get("key") or "") not in cls._NON_CREDENTIAL_CONFIG_KEYS
        }
        candidate_keys = (set(cls._ALT_CREDENTIAL_KEYS) | secret_keys) - {primary_key}
        return any(cls.keep_value(payload.get(key)) for key in candidate_keys if key in payload)

    @classmethod
    def serialize_config(cls, config: dict[str, Any] | None) -> str:
        payload = cls.normalize_config(config)
        if getattr(cls, "CONFIG_FORMAT", "raw") == "kv":
            parts: list[str] = []
            for key, value in payload.items():
                if key in cls._NON_CREDENTIAL_CONFIG_KEYS:
                    continue
                if not cls.keep_value(value):
                    continue
                parts.append(f"{key}={str(value).strip() if not isinstance(value, bool) else str(value)}")
            return ";".join(parts)
        primary_key = cls.primary_config_key()
        primary_value = str(payload.get(primary_key, "") or "").strip()
        if primary_value:
            return primary_value
        # raw 模式主键为空（如夸克/UC TV 扫码仅返回 refresh_token/device_id/query_token）时，
        # 若其它凭据字段非空，则回退为 kv 序列化，避免误判为空配置；空对象仍返回 "" 触发 400 校验。
        if cls._has_alt_credentials(payload, primary_key):
            parts = []
            for key, value in payload.items():
                if key == primary_key or key in cls._NON_CREDENTIAL_CONFIG_KEYS:
                    continue
                if not cls.keep_value(value):
                    continue
                parts.append(f"{key}={str(value).strip() if not isinstance(value, bool) else str(value)}")
            return ";".join(parts)
        return ""

    @classmethod
    def primary_config_key(cls) -> str:
        fields = getattr(cls, "config_fields", []) or []
        if fields and fields[0].get("key"):
            return str(fields[0]["key"])
        defaults = getattr(cls, "default_config", {}) or {}
        if defaults:
            return next(iter(defaults.keys()))
        return "cookie"

    @staticmethod
    def keep_value(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return True
        return str(value or "").strip() != ""

    # ── F-067: 磁力/离线下载阶段二统一抽象（支持离线的驱动覆写） ──

    def submit_offline(self, urls: list[str], *, save_dir: str = "/离线下载") -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线下载提交")

    def query_offline(self, task_id: str) -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线任务状态查询")

    def list_offline(self) -> list[dict[str, Any]]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线任务列表")

    # ── F-078: 网盘回收站列表与还原抽象（支持回收站的驱动覆写） ──

    def recycle_list(self, page: int = 1, size: int = 30) -> list[dict[str, Any]]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持查询回收站列表")

    def recycle_restore(self, record_list: list[str]) -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持从回收站还原文件")

    @abstractmethod
    def init(self) -> Any:
        """
        初始化账户，验证 cookie 有效性
        Returns:
            成功返回账户信息 dict，失败返回 False
        """
        pass

    @abstractmethod
    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        """
        获取分享令牌，验证资源有效性
        Args:
            pwd_id: 分享ID
            passcode: 提取码
        Returns:
            响应字典，包含 status, data, message 等字段
        """
        pass

    @abstractmethod
    def get_detail(
        self,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        _fetch_share: int = 0,
        fetch_share_full_path: int = 0,
    ) -> Dict:
        """
        获取分享文件详情列表
        Args:
            pwd_id: 分享ID
            stoken: 分享令牌
            pdir_fid: 父目录ID
            _fetch_share: 是否获取分享信息
            fetch_share_full_path: 是否获取完整路径
        Returns:
            响应字典，包含 code, data.list 等字段
        """
        pass

    @abstractmethod
    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        """
        列出目录内容
        Args:
            pdir_fid: 目录ID
            max_items: 最大返回条目数，0 表示不限制（全量加载）
        Returns:
            响应字典，包含 code, data.list 等字段
        """
        pass

    @abstractmethod
    def save_file(
        self,
        fid_list: List[str],
        fid_token_list: List[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
    ) -> Dict:
        """
        转存文件到指定目录
        Args:
            fid_list: 文件ID列表
            fid_token_list: 文件token列表
            to_pdir_fid: 目标目录ID
            pwd_id: 分享ID
            stoken: 分享令牌
        Returns:
            响应字典，包含 code, data.task_id 等字段
        """
        pass

    @abstractmethod
    def query_task(self, task_id: str) -> Dict:
        """
        查询转存任务状态
        Args:
            task_id: 任务ID
        Returns:
            响应字典，包含任务状态信息
        """
        pass

    @abstractmethod
    def mkdir(self, dir_path: str) -> Dict:
        """
        创建目录
        Args:
            dir_path: 目录路径
        Returns:
            响应字典，包含 code, data.fid 等字段
        """
        pass

    @abstractmethod
    def rename(self, fid: str, file_name: str) -> Dict:
        """
        重命名文件
        Args:
            fid: 文件ID
            file_name: 新文件名
        Returns:
            响应字典
        """
        pass

    @abstractmethod
    def delete(self, filelist: List[str]) -> Dict:
        """
        删除文件
        Args:
            filelist: 文件ID列表
        Returns:
            响应字典
        """
        pass

    @abstractmethod
    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        """
        根据路径获取文件ID
        Args:
            file_paths: 文件路径列表
        Returns:
            包含 file_path 和 fid 的字典列表
        """
        pass

    @abstractmethod
    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """
        解析分享链接
        Args:
            url: 分享链接
        Returns:
            (pwd_id, passcode, pdir_fid, paths) 元组
        """
        pass

    def unarchive(self, fid: str, to_pdir_fid: str) -> Dict:
        """
        云解压文件（可选实现）
        Args:
            fid: 压缩包文件ID
            to_pdir_fid: 解压到的目录ID
        Returns:
            响应字典，包含 code, data.task_id 等字段
        """
        return {"code": 0, "message": "success", "data": {"task_id": ""}}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        """
        批量移动文件（R2-128: 子类需显式实现并置 supports_move = True；未实现默认抛 NotImplementedError，不再伪造成功）。
        Args:
            fids: 文件ID列表
            to_pdir_fid: 目标目录ID
        Returns:
            响应字典
        """
        raise NotImplementedError(f"{self.DRIVE_NAME or self.DRIVE_TYPE or type(self).__name__} 不支持 move_files，请改用转存直落")

    def get_account_info(self) -> Any:
        """获取账户信息（可选实现）"""
        return False

    def get_account_config(self) -> Dict[str, Any]:
        """获取账号配置/概览信息（用于管理页展示）"""
        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": self.nickname or "",
            "username": "",
            "used_space": None,
            "total_space": None,
            "raw": None,
        }

    def sign_in(self) -> Dict[str, Any]:
        return {"supported": False, "message": "not supported"}

    def export_runtime_config(self) -> dict[str, Any]:
        return self.deserialize_cookie(self.cookie)

    def update_savepath_fid(self, tasklist: List[Dict]) -> bool:
        """
        更新保存路径的 fid 映射
        Args:
            tasklist: 任务列表
        Returns:
            是否成功
        """
        # 通用实现，子类可重写
        import re
        from datetime import datetime

        dir_paths = [
            re.sub(r"/{2,}", "/", f"/{item['savepath']}")
            for item in tasklist
            if not item.get("enddate")
            or (
                datetime.now().date()
                <= datetime.strptime(item["enddate"], "%Y-%m-%d").date()
            )
        ]
        if not dir_paths:
            return False

        dir_paths_exist_arr = self.get_fids(dir_paths)
        dir_paths_exist = [item["file_path"] for item in dir_paths_exist_arr]

        # 创建不存在的目录
        dir_paths_unexist = list(set(dir_paths) - set(dir_paths_exist) - set(["/"]))
        for dir_path in dir_paths_unexist:
            mkdir_return = self.mkdir(dir_path)
            if mkdir_return.get("code") == 0:
                new_dir = mkdir_return["data"]
                dir_paths_exist_arr.append(
                    {"file_path": dir_path, "fid": new_dir["fid"]}
                )
                logger.info("创建文件夹：%s", dir_path)
            else:
                logger.warning("创建文件夹：%s 失败, %s", dir_path, mkdir_return.get("message", "未知错误"))

        # 储存目标目录的fid
        for dir_path in dir_paths_exist_arr:
            self.savepath_fid[dir_path["file_path"]] = dir_path["fid"]

        return True

    @staticmethod
    def _extract_dir_item_fid(item: dict[str, Any]) -> str:
        if not isinstance(item, dict):
            return ""
        for key in ("fid", "file_id", "id", "fileId", "fs_id"):
            value = str(item.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _extract_dir_item_name(item: dict[str, Any]) -> str:
        if not isinstance(item, dict):
            return ""
        for key in ("file_name", "name", "server_filename", "fileName", "title"):
            value = str(item.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _normalize_saved_name(name: str) -> str:
        text = str(name or "").strip()
        if not text:
            return ""
        return re.sub(r"[^\w\s\.]", "", text)

    def snapshot_dest_dir_items(self, pdir_fid: str, *, max_items: int = 1000) -> dict[str, str]:
        try:
            payload = self.ls_dir(pdir_fid, max_items=max_items) or {}
        except Exception as exc:
            logger.debug("ls_dir fallback failed for pdir_fid=%s: %s", pdir_fid, exc)
            return {}
        if payload.get("code") not in (0, "0", None):
            return {}
        items = ((payload.get("data") or {}).get("list") or [])
        result: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            fid = self._extract_dir_item_fid(item)
            if not fid:
                continue
            result[fid] = self._extract_dir_item_name(item)
        return result

    def align_saved_fids_from_dir(
        self,
        pdir_fid: str,
        file_names: List[str] | None,
        *,
        before_items: dict[str, str] | None = None,
        max_items: int = 1000,
        timeout_seconds: float = 0.0,
        interval_seconds: float = 1.0,
        accept_partial_best: bool = True,
    ) -> list[str]:
        ordered_names = [str(name or "") for name in (file_names or [])]
        if not ordered_names:
            return []

        before_fids = set((before_items or {}).keys())
        best_aligned: list[str] = []
        best_matched = -1
        deadline = time.time() + max(0.0, float(timeout_seconds or 0.0))

        while True:
            current_items = self.snapshot_dest_dir_items(pdir_fid, max_items=max_items)
            if current_items:
                name_to_fids: dict[str, list[str]] = {}
                normalized_name_to_fids: dict[str, list[str]] = {}
                for fid, name in current_items.items():
                    if not fid or fid in before_fids:
                        continue
                    raw_name = str(name or "").strip()
                    if not raw_name:
                        continue
                    name_to_fids.setdefault(raw_name, []).append(fid)
                    normalized = self._normalize_saved_name(raw_name)
                    if normalized:
                        normalized_name_to_fids.setdefault(normalized, []).append(fid)

                aligned: list[str] = []
                used: set[str] = set()
                for file_name in ordered_names:
                    matched_fid = ""
                    raw_name = str(file_name or "").strip()
                    for candidate in name_to_fids.get(raw_name, []):
                        if candidate and candidate not in used:
                            matched_fid = candidate
                            break
                    if not matched_fid:
                        normalized = self._normalize_saved_name(raw_name)
                        for candidate in normalized_name_to_fids.get(normalized, []):
                            if candidate and candidate not in used:
                                matched_fid = candidate
                                break
                    if matched_fid:
                        used.add(matched_fid)
                    aligned.append(matched_fid)

                matched = sum(1 for fid in aligned if fid)
                if matched > best_matched:
                    best_aligned = aligned
                    best_matched = matched
                if matched >= len(ordered_names):
                    return aligned

            if time.time() >= deadline:
                break
            time.sleep(max(0.1, float(interval_seconds or 0.0)))

        if accept_partial_best:
            if best_aligned:
                return best_aligned
            return ["" for _ in ordered_names]
        return []
