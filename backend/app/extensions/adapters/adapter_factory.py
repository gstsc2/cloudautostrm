# -*- coding: utf-8 -*-
"""
适配器工厂类
负责根据配置创建不同网盘的适配器实例
"""
import re
import hashlib
import json
import logging
import threading
import time
from contextlib import nullcontext
from typing import Any, Dict, List, Optional, Type
from urllib.parse import urlsplit

from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter, configure_drive_proxy
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.extensions.adapters.baidu_adapter import BaiduAdapter
from app.extensions.adapters.xunlei_adapter import XunleiAdapter
from app.extensions.adapters.aliyun_adapter import AliyunAdapter
from app.extensions.adapters.uc_adapter import UCAdapter
from app.extensions.adapters.pan123_adapter import Pan123Adapter
from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
from app.extensions.adapters.guangya_adapter import GuangyaAdapter
from app.extensions.adapters.openlist_adapter import OpenListAdapter


logger = logging.getLogger(__name__)


_ADAPTER_SESSION_ATTRS: tuple[str, ...] = (
    "session",
    "_session",
    "auth_session",
    "_open_session",
    "_proapi_life_session",
    "_market_session",
    "_oss_upload_session",
)


def iter_adapter_sessions(adapter: Any) -> list[Any]:
    """枚举适配器及其内部子客户端（如 GuangyaAdapter._client._session）持有的全部 HTTP Session。"""
    sessions: list[Any] = []
    seen_ids: set[int] = set()
    targets: list[Any] = [adapter]
    sub_client = getattr(adapter, "_client", None)
    if sub_client is not None:
        targets.append(sub_client)
    for obj in targets:
        for sess_attr in _ADAPTER_SESSION_ATTRS:
            sess_obj = getattr(obj, sess_attr, None)
            if sess_obj is not None and id(sess_obj) not in seen_ids:
                seen_ids.add(id(sess_obj))
                sessions.append(sess_obj)
    return sessions


class AdapterFactory:
    """适配器工厂"""

    # 适配器映射表
    ADAPTER_MAP: Dict[str, Type[BaseCloudDriveAdapter]] = {
        "quark": QuarkAdapter,
        "115": Cloud115Adapter,
        "baidu": BaiduAdapter,
        "xunlei": XunleiAdapter,
        "aliyun": AliyunAdapter,
        "uc": UCAdapter,
        "123pan": Pan123Adapter,
        "cloud189": Cloud189Adapter,
        "cloud139": Cloud139Adapter,
        "guangya": GuangyaAdapter,
    }

    # 可选边缘插件驱动（ADAPTER_MAP 严格保持 10 个原生网盘，默认暗发零感知）
    PLUGIN_ADAPTER_MAP: Dict[str, Type[BaseCloudDriveAdapter]] = {
        "openlist": OpenListAdapter,
    }

    # URL 模式映射
    URL_PATTERNS: Dict[str, str] = {
        r"pan\.quark\.cn": "quark",
        r"(?:115|anxia|115cdn|115vod)\.com": "115",  # 115网盘有多个域名
        r"(?:pan|yun)\.baidu\.com": "baidu",
        r"pan\.xunlei\.com": "xunlei",
        r"(?:alipan|aliyundrive)\.(?:com|cn)": "aliyun",
        r"(?:drive|fast)\.uc\.cn": "uc",
        r"(?:(?:123pan|123865|123864|123684|123685|123952|123912|123592|123565|123242)\.(?:com|cn)|(?:[A-Za-z0-9-]+\.)?share\.(?:123pan|123865|123864|123684|123685|123952|123912|123592|123565|123242)\.(?:com|cn))": "123pan",
        r"(?:(?:[a-z0-9-]+\.)?cloud\.189\.cn|content\.21cn\.com)": "cloud189",
        r"(?:yun|caiyun|mcloud)\.139\.com": "cloud139",
        r"(?:www\.|app\.)?(?:guangyapan\.com|guangya\.cn)": "guangya",
    }

    # 实例缓存: (drive_type, config_hash) -> adapter_instance
    _instance_cache: Dict[str, BaseCloudDriveAdapter] = {}
    _cache_lock: threading.RLock = threading.RLock()

    @classmethod
    def get_adapter_class(
        cls,
        drive_type: str | None,
        *,
        include_plugins: bool | None = None,
    ) -> Optional[Type[BaseCloudDriveAdapter]]:
        """统一解析原生/插件适配器类；默认仅在 ENABLE_OPENLIST_DRIVE_PLUGIN=1 时解析插件驱动。"""
        key = str(drive_type or "").strip().lower()
        if key == "189":
            key = "cloud189"
        adapter_cls = cls.ADAPTER_MAP.get(key)
        if adapter_cls is not None or key not in cls.PLUGIN_ADAPTER_MAP:
            return adapter_cls
        if include_plugins is None:
            from app.core.settings import get_settings

            include_plugins = bool(get_settings().enable_openlist_drive_plugin)
        return cls.PLUGIN_ADAPTER_MAP[key] if include_plugins else None

    @classmethod
    def supports_move(cls, drive_type: str | None) -> bool:
        """R2-128: 查询指定网盘类型是否支持 move_files 能力。"""
        key = str(drive_type or "").strip().lower()
        if key == "local":
            return True
        adapter_cls = cls.get_adapter_class(key, include_plugins=True)
        if adapter_cls is None:
            return False
        return bool(getattr(adapter_cls, "supports_move", False))

    @classmethod
    def supports_sign_in(cls, drive_type: str | None) -> bool:
        """查询指定网盘类型是否支持每日签到（依据适配器类是否覆写 sign_in）。"""
        key = str(drive_type or "").strip().lower()
        if not key or key == "local":
            return False
        adapter_cls = cls.get_adapter_class(key, include_plugins=True)
        if adapter_cls is None:
            return False
        return bool(adapter_cls.supports_sign_in_capability())

    @classmethod
    def sign_in_supported_drive_types(cls) -> List[str]:
        """返回全部支持签到的网盘类型代码列表。"""
        return [
            code
            for code, adapter_cls in cls.ADAPTER_MAP.items()
            if bool(adapter_cls.supports_sign_in_capability())
        ]

    @classmethod
    def _make_cache_key(
        cls,
        drive_type: str,
        config_payload: dict[str, Any],
        account_name: str = "",
        *,
        no_login: bool = False,
    ) -> tuple[str, str, str, str]:
        """P1-4 (M-26): 使用 4 元组作为缓存键，彻底消灭账号名含 ':' 导致的 split 歧义。"""
        raw = json.dumps(config_payload, ensure_ascii=False, sort_keys=True)
        config_hash = hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]
        mode = "no_login" if bool(no_login) else "login"
        return (str(drive_type or ""), str(account_name or ""), mode, config_hash)

    @classmethod
    def register_adapter(cls, drive_type: str, adapter_class: Type[BaseCloudDriveAdapter]):
        """
        注册新的适配器
        Args:
            drive_type: 网盘类型标识
            adapter_class: 适配器类
        """
        cls.ADAPTER_MAP[drive_type] = adapter_class

    @classmethod
    def register_url_pattern(cls, pattern: str, drive_type: str):
        """
        注册 URL 匹配模式
        Args:
            pattern: 正则表达式模式
            drive_type: 网盘类型标识
        """
        cls.URL_PATTERNS[pattern] = drive_type

    @classmethod
    def create_adapter(
        cls,
        drive_type: str,
        cookie: str = "",
        index: int = 0,
        *,
        config: dict[str, Any] | None = None,
        account_name: str = "",
        no_login: bool = False,
        use_cache: bool = True,
        generation: tuple[int, int] | None = None,
    ) -> Optional[BaseCloudDriveAdapter]:
        """
        创建或获取缓存的适配器实例。
        同一 (drive_type, cookie) 组合只创建一次实例，后续返回缓存。
        Args:
            drive_type: 网盘类型（quark, 115, baidu 等）
            cookie: 兼容旧链路的认证字符串
            index: 账户索引
            config: 结构化配置
            account_name: 账户名称
            use_cache: 临时核验传 False，禁止复用、替换或淘汰在线会话
        Returns:
            适配器实例，失败返回 None
        """
        adapter_class = cls.get_adapter_class(drive_type)
        if not adapter_class:
            logger.warning("未知的网盘类型: %s", drive_type)
            return None

        runtime_config = adapter_class.resolve_runtime_config(config=config, cookie=cookie)

        if generation is None:
            from app.extensions.runtime.adapter_credential_store import callback_generation

            generation = callback_generation(drive_type, account_name)
        # 查找缓存（线程安全）
        cache_config = runtime_config if generation is None else {**runtime_config, "_generation": generation}
        cache_key = cls._make_cache_key(drive_type, cache_config, account_name, no_login=no_login)
        with cls._cache_lock if use_cache else nullcontext():
            cached = cls._instance_cache.get(cache_key) if use_cache else None
            if cached is not None:
                return cached

            # 创建新实例并缓存
            try:
                adapter = adapter_class(
                    cookie=cookie,
                    index=index,
                    config=runtime_config,
                    account_name=account_name,
                    no_login=no_login,
                )
                # v2.46.1 / v2.54.0: 统一加固全部网盘适配器 HTTP 连接池（pool_maxsize=32）并按账号绑定独立可选代理
                from app.extensions.runtime.drive_op import configure_session_pool

                raw_proxy = str((runtime_config or {}).get("proxy_url") or "").strip()
                proxies = BaseCloudDriveAdapter.build_proxy_dict_from_url(raw_proxy)

                for sess_obj in iter_adapter_sessions(adapter):
                    if hasattr(sess_obj, "mount"):
                        configure_session_pool(sess_obj, pool_connections=16, pool_maxsize=32)
                        configure_drive_proxy(sess_obj, proxies.copy() if proxies else None)
                setattr(adapter, "account_name", account_name or "")
                if generation is not None:
                    adapter._ingest_generation = generation
                    adapter.account_id, adapter.credential_epoch = generation
                if not use_cache:
                    return adapter
                # v2.54.0 / v3.2.1: 同一 (drive_type, account_name, mode) 新配置覆盖旧缓存键，
                # 既防 50 号 2h 令牌轮换泄漏 Session，又防匿名分享预览(no_login)误逐出已登录实号缓存。
                if account_name:
                    prefix_dt = str(drive_type or "").strip()
                    prefix_an = str(account_name or "").strip()
                    cache_mode = str(cache_key[2] or "")
                    for old_k in list(cls._instance_cache.keys()):
                        if old_k == cache_key:
                            continue
                        if isinstance(old_k, tuple) and len(old_k) >= 3:
                            if (
                                str(old_k[0] or "") == prefix_dt
                                and str(old_k[1] or "") == prefix_an
                                and str(old_k[2] or "") == cache_mode
                            ):
                                cls._instance_cache.pop(old_k, None)
                        else:
                            parts = str(old_k).split(":", 3)
                            if len(parts) >= 3 and parts[0] == prefix_dt and parts[1] == prefix_an and parts[2] == cache_mode:
                                cls._instance_cache.pop(old_k, None)
                cls._instance_cache[cache_key] = adapter
                return adapter
            except Exception as e:
                logger.exception("创建适配器失败: %s", e)
                return None

    @classmethod
    def clear_cache(cls, *, drive_type: str | None = None, account_name: str | None = None) -> int:
        """清空实例缓存（支持按 drive_type / account_name 精确淘汰，无参清空全量）。"""
        dt = str(drive_type or "").strip()
        an = str(account_name or "").strip()
        with cls._cache_lock:
            if not dt and not an:
                removed = len(cls._instance_cache)
                cls._instance_cache.clear()
                return removed
            to_del = []
            for k in list(cls._instance_cache.keys()):
                if isinstance(k, tuple):
                    k_dt = str(k[0] or "") if len(k) > 0 else ""
                    k_an = str(k[1] or "") if len(k) > 1 else ""
                else:
                    parts = str(k).split(":", 3)
                    k_dt = parts[0] if len(parts) > 0 else ""
                    k_an = parts[1] if len(parts) > 1 else ""
                if (not dt or k_dt == dt) and (not an or k_an == an):
                    to_del.append(k)
            for k in to_del:
                cls._instance_cache.pop(k, None)
            return len(to_del)

    @classmethod
    def get_drive_type_by_url(cls, url: str) -> Optional[str]:
        """
        根据 URL 判断网盘类型
        Args:
            url: 分享链接
        Returns:
            网盘类型标识，无法识别返回 None
        """
        raw = str(url or "").strip()
        # 离线下载的 BTIH 标识单独处理，不参与网盘域名匹配。
        if re.match(r"^magnet:\?xt=urn:btih:[a-z0-9]+(?:[&#]|$)", raw, re.I | re.ASCII):
            return "magnet"
        if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", raw):
            raw = ("https:" if raw.startswith("//") else "https://") + raw
        try:
            parsed = urlsplit(raw)
            if parsed.scheme not in ("http", "https") or "@" in parsed.netloc or "\\" in parsed.netloc:
                return None
            host = (parsed.hostname or "").lower().removesuffix(".")
            if parsed.netloc.endswith(":") or parsed.port == 0:
                return None
            if len(host) > 253 or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*", host):
                return None
        except ValueError:
            logger.debug("分享链接的主机或端口无效")
            return None
        for pattern, drive_type in cls.URL_PATTERNS.items():
            if re.search(rf"(?:^|\.)(?:{pattern})\Z", host, re.I | re.ASCII):
                return drive_type
        return None

    @classmethod
    def create_adapter_by_url(
        cls,
        url: str,
        cookie: str = "",
        index: int = 0,
        *,
        config: dict[str, Any] | None = None,
        account_name: str = "",
        no_login: bool = False,
    ) -> Optional[BaseCloudDriveAdapter]:
        """
        根据 URL 自动创建适配器
        Args:
            url: 分享链接
            cookie: 认证 cookie
            index: 账户索引
        Returns:
            适配器实例
        """
        drive_type = cls.get_drive_type_by_url(url)
        if not drive_type:
            logger.warning("无法识别的分享链接: %s", url)
            return None
        return cls.create_adapter(drive_type, cookie, index, config=config, account_name=account_name, no_login=no_login)

    @classmethod
    def get_supported_types(cls) -> List[str]:
        """获取支持的网盘类型列表"""
        return list(cls.ADAPTER_MAP.keys())


class AccountManager:
    """账户管理器"""

    def __init__(self):
        self.adapters: Dict[str, BaseCloudDriveAdapter] = {}
        self.account_meta: dict[str, dict[str, Any]] = {}
        self.last_init_errors: dict[str, str] = {}
        self.initialized_names: set[str] = set()
        self._selection_lock = threading.RLock()
        self._cold_failures: dict[str, int] = {}
        self._retry_after: dict[str, float] = {}
        self.default_adapter: Optional[BaseCloudDriveAdapter] = None
        self.default_adapters_by_type: Dict[str, BaseCloudDriveAdapter] = {}

    def load_accounts(self, config_data: Dict, *, no_login: bool = False) -> bool:
        """
        从配置加载所有账户
        支持新格式（accounts）和旧格式（cookie）
        Args:
            config_data: 配置数据
        Returns:
            是否成功加载
        """
        from app.services.drive_account_roles import get_account_role, is_non_ingest_role

        self.account_meta.clear()
        self.last_init_errors.clear()
        self.initialized_names.clear()
        self.adapters.clear()
        self.default_adapter = None
        self.default_adapters_by_type.clear()

        # 新格式：accounts 列表（F-066: 按 priority 升序 -> default 优先 -> 原序稳定排序）
        if "accounts" in config_data:
            indexed_accounts = list(enumerate(config_data["accounts"]))
            indexed_accounts.sort(
                key=lambda pair: (
                    int(pair[1].get("priority", 100) or 100),
                    0 if bool(pair[1].get("default", False)) else 1,
                    int(pair[1].get("id", pair[0]) or pair[0]),
                )
            )
            for i, account in indexed_accounts:
                if not account.get("enabled", True):
                    continue

                name = account.get("name", f"账户{i+1}")
                drive_type = account.get("drive_type", "quark")
                cookie = account.get("cookie", "")
                config = account.get("config")

                adapter = AdapterFactory.create_adapter(
                    drive_type,
                    cookie,
                    i,
                    config=config,
                    account_name=name,
                    no_login=no_login,
                    generation=(account["id"], account["credential_epoch"]) if "credential_epoch" in account else None,
                )
                if adapter:
                    self.adapters[name] = adapter
                    role = get_account_role(account)
                    self.account_meta[name] = {
                        "account_role": role,
                        "id": int(account.get("id", i) or i),
                        "name": name,
                        "drive_type": str(drive_type or "").strip().lower(),
                        "priority": int(account.get("priority", 100) or 100),
                        "is_default": bool(account.get("default", False)),
                        "runtime_status": str(account.get("runtime_status") or "").strip().lower(),
                        "free_ratio": float(account.get("free_ratio")) if account.get("free_ratio") is not None else 0.5,
                    }
                    # 仅显式按名获取可访问非入库号，不让默认任务插件拿到播放或备份账号。
                    if is_non_ingest_role(role):
                        continue
                    # 已按 priority 升序排列，首个进入的即为该网盘最优先账号
                    self.default_adapters_by_type.setdefault(drive_type, adapter)
                    if self.default_adapter is None:
                        self.default_adapter = adapter

        # 旧格式：cookie 字符串或列表（兼容现有配置）
        elif "cookie" in config_data:
            cookies = config_data["cookie"]
            if isinstance(cookies, str):
                cookies = [cookies] if cookies else []
            elif cookies and "\n" in cookies[0]:
                cookies = cookies[0].split("\n")

            for i, cookie in enumerate(cookies):
                if not cookie.strip():
                    continue

                name = f"夸克账户{i+1}"
                adapter = AdapterFactory.create_adapter("quark", cookie.strip(), i, no_login=no_login)
                if adapter:
                    self.adapters[name] = adapter
                    self.account_meta[name] = {
                        "account_role": "standalone",
                        "id": i,
                        "name": name,
                        "drive_type": "quark",
                        "priority": 100,
                        "is_default": i == 0,
                        "runtime_status": "",
                        "free_ratio": 0.5,
                    }
                    self.default_adapters_by_type.setdefault("quark", adapter)
                    if self.default_adapter is None:
                        self.default_adapter = adapter

        return bool(self.adapters)

    def get_adapter(self, name: str) -> Optional[BaseCloudDriveAdapter]:
        """根据名称获取适配器"""
        return self.adapters.get(name)

    def get_default_adapter(self) -> Optional[BaseCloudDriveAdapter]:
        """获取默认适配器"""
        return self.default_adapter

    def get_adapter_for_task(
        self,
        task: Dict,
        *,
        allow_inactive: bool = False,
        exclude: Optional[set] = None,
    ) -> Optional[BaseCloudDriveAdapter]:
        """
        F-044: 为任务选择适配器（支持多账号负载均衡、冷却跳过与指定账号故障回落）。
        """
        with self._selection_lock:
            return self._select_task_adapter(task, allow_inactive, exclude)

    def _select_task_adapter(self, task, allow_inactive, exclude):
        from app.services import account_selector

        task.pop("_cold_login_limited", None)
        meta_map = getattr(self, "account_meta", {}) or {}
        initialized = getattr(self, "initialized_names", set())
        errors = getattr(self, "last_init_errors", {})
        candidates = []
        for idx, (name, adapter) in enumerate(self.adapters.items()):
            meta = meta_map.get(name) or {}
            dt = str(meta.get("drive_type") or getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
            candidates.append(
                {
                    "id": int(meta.get("id", idx) or idx),
                    "name": name,
                    "drive_type": dt,
                    "priority": int(meta.get("priority", 100) or 100),
                    "is_default": bool(meta.get("is_default", getattr(self, "default_adapters_by_type", {}).get(dt) is adapter)),
                    "runtime_status": str(meta.get("runtime_status") or "").strip().lower(),
                    "free_ratio": float(meta.get("free_ratio")) if meta.get("free_ratio") is not None else 0.5,
                    "account_role": meta.get("account_role"),
                    "is_active": (
                        bool(getattr(adapter, "is_active", False))
                        if task.get("_prewarm")
                        else bool(getattr(adapter, "no_login", False) or getattr(adapter, "is_active", False))
                    ),
                    "pending_init": name not in initialized and name not in errors,
                    "adapter": adapter,
                }
            )
        requested = str(task.get("account_name") or "").strip()
        # 同一管理器内每盘共享预算，退避结束只放行一次探测，避免整批重新遍历。
        while candidates:
            selected = account_selector.select_for_task(
                None, task, exclude=exclude, allow_inactive=allow_inactive, candidates=candidates,
                record_fallback_log=not task.get("_prewarm"),
            )
            if not selected:
                break
            adapter = selected["adapter"]
            if selected["is_active"] or allow_inactive:
                if selected["is_active"]:
                    initialized.add(selected["name"])
                return adapter
            drive, name = selected["drive_type"], selected["name"]
            candidates = [c for c in candidates if c["name"] != name]
            if name != requested and time.monotonic() < self._retry_after.get(drive, 0):
                task["_cold_login_limited"] = True
                candidates = [c for c in candidates if c["drive_type"] != drive or c["is_active"]
                              or c["name"] == requested]
                continue
            if self._init_adapters({name: adapter}):
                return adapter
            failures = self._cold_failures.get(drive, 0) + 1
            self._cold_failures[drive] = failures
            if failures >= 4:
                self._retry_after[drive] = time.monotonic() + 30
            if task.get("_prewarm"):
                break
        return None

    def get_all_adapters(self) -> Dict[str, BaseCloudDriveAdapter]:
        """获取所有适配器"""
        return self.adapters

    def get_adapters_by_type(self, drive_type: str) -> List[BaseCloudDriveAdapter]:
        """获取指定类型的所有适配器"""
        return [
            adapter
            for adapter in self.adapters.values()
            if adapter.DRIVE_TYPE == drive_type
        ]

    def init_all_adapters(self) -> int:
        """
        初始化所有适配器
        Returns:
            成功初始化的数量
        """
        return self._init_adapters(self.adapters)

    def init_adapters_for_tasks(self, tasklist: List[Dict]) -> int:
        """
        仅初始化与任务列表相关的适配器
        根据任务的 shareurl 和 account_name 确定需要的网盘类型和账户
        Args:
            tasklist: 任务列表
        Returns:
            成功初始化的数量
        """
        from app.services import account_selector

        ready = set()
        seen = set()
        for task in tasklist:
            drive = AdapterFactory.get_drive_type_by_url(task.get("shareurl")) or task.get("drive_type")
            key = (task.get("account_name"), drive, tuple(account_selector.preferred_accounts(task)))
            if key in seen:
                continue
            seen.add(key)
            # 同一套选择逻辑同时处理点名、跨盘旧链接和优先级。无匹配时不扩大范围。
            adapter = self.get_adapter_for_task({**task, "_prewarm": True})
            if adapter is not None:
                ready.add(id(adapter))
        return len(ready)

    def _init_adapters(self, adapters: Dict[str, "BaseCloudDriveAdapter"]) -> int:
        """
        初始化指定的适配器集合（已活跃实例跳过重复 init，避免数十账号重复串行探活）
        Args:
            adapters: 需要初始化的适配器字典
        Returns:
            成功初始化的数量
        """
        success_count = 0
        if not hasattr(self, "last_init_errors"):
            self.last_init_errors: Dict[str, str] = {}
        if not hasattr(self, "initialized_names"):
            self.initialized_names = set()
        for name, adapter in adapters.items():
            self.initialized_names.add(name)
            if getattr(adapter, "is_active", False):
                success_count += 1
                self.last_init_errors.pop(name, None)
                continue
            try:
                ok = bool(adapter.init() and adapter.is_active)
            except Exception as exc:
                ok = False
                adapter.last_init_error = str(exc).strip() or type(exc).__name__
            if ok:
                success_count += 1
                self.last_init_errors.pop(name, None)
                logger.info("账户 '%s' (%s) 登录成功: %s", name, adapter.DRIVE_TYPE, getattr(adapter, "nickname", ""))
            else:
                err_msg = str(getattr(adapter, "last_init_error", None) or "登录态校验未通过").strip()
                adapter.last_init_error = err_msg
                self.last_init_errors[name] = err_msg
                logger.warning("账户 '%s' (%s) 登录失败: %s", name, adapter.DRIVE_TYPE, err_msg)
        return success_count

    def get_last_init_error(self, task: dict) -> str | None:
        """R2-120: 返回与任务相关的最近一次适配器初始化失败原因，供外层透传诊断。"""
        acc_name = str((task or {}).get("account_name") or "").strip()
        if acc_name and acc_name in self.adapters:
            err = getattr(self.adapters[acc_name], "last_init_error", None) or getattr(self, "last_init_errors", {}).get(acc_name)
            if err:
                return f"{acc_name}: {err}"
        shareurl = str((task or {}).get("shareurl") or "").strip()
        dt = AdapterFactory.get_drive_type_by_url(shareurl) if shareurl else None
        errors: list[str] = []
        for name, adapter in self.adapters.items():
            if dt and adapter.DRIVE_TYPE != dt:
                continue
            err = getattr(adapter, "last_init_error", None) or getattr(self, "last_init_errors", {}).get(name)
            if err:
                errors.append(f"{name}: {err}")
        return "；".join(errors[:3]) if errors else None
