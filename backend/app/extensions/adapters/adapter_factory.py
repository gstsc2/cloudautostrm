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
from typing import Any, Dict, List, Optional, Type

from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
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


logger = logging.getLogger(__name__)


_ADAPTER_SESSION_ATTRS: tuple[str, ...] = (
    "session",
    "_session",
    "auth_session",
    "_open_session",
    "_proapi_life_session",
    "_market_session",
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

    # URL 模式映射
    URL_PATTERNS: Dict[str, str] = {
        r"pan\.quark\.cn": "quark",
        r"(?:115|anxia|115cdn)\.com": "115",  # 115网盘有多个域名
        r"pan\.baidu\.com": "baidu",
        r"pan\.xunlei\.com": "xunlei",
        r"(?:alipan|aliyundrive)\.com": "aliyun",
        r"drive\.uc\.cn": "uc",
        r"(?:(?:123pan|123865|123684|123952|123912)\.(?:com|cn)|(?:[A-Za-z0-9-]+\.)?share\.123pan\.cn)": "123pan",
        r"(?:cloud|m\.cloud)\.189\.cn": "cloud189",
        r"(?:yun|caiyun)\.139\.com": "cloud139",
        r"(?:www\.|app\.)?guangyapan\.com": "guangya",
        r"^magnet:\?xt=urn:btih:": "magnet",
    }

    # 实例缓存: (drive_type, config_hash) -> adapter_instance
    _instance_cache: Dict[str, BaseCloudDriveAdapter] = {}
    _cache_lock: threading.RLock = threading.RLock()

    @classmethod
    def supports_move(cls, drive_type: str | None) -> bool:
        """R2-128: 查询指定网盘类型是否支持 move_files 能力。"""
        key = str(drive_type or "").strip().lower()
        if key == "local":
            return True
        if key == "189":
            key = "cloud189"
        adapter_cls = cls.ADAPTER_MAP.get(key)
        if adapter_cls is None:
            return False
        return bool(getattr(adapter_cls, "supports_move", False))

    @classmethod
    def supports_sign_in(cls, drive_type: str | None) -> bool:
        """查询指定网盘类型是否支持每日签到（依据适配器类是否覆写 sign_in）。"""
        key = str(drive_type or "").strip().lower()
        if not key or key == "local":
            return False
        if key == "189":
            key = "cloud189"
        adapter_cls = cls.ADAPTER_MAP.get(key)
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
        Returns:
            适配器实例，失败返回 None
        """
        adapter_class = cls.ADAPTER_MAP.get(drive_type)
        if not adapter_class:
            logger.warning("未知的网盘类型: %s", drive_type)
            return None

        runtime_config = adapter_class.resolve_runtime_config(config=config, cookie=cookie)

        # 查找缓存（线程安全）
        cache_key = cls._make_cache_key(drive_type, runtime_config, account_name, no_login=no_login)
        with cls._cache_lock:
            cached = cls._instance_cache.get(cache_key)
            if cached is not None:
                setattr(cached, "account_name", account_name or "")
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
                from app.core.net_safety import normalize_account_proxy_url
                from app.extensions.runtime.drive_op import configure_session_pool

                raw_proxy = str((runtime_config or {}).get("proxy_url") or "").strip()
                norm_proxy = normalize_account_proxy_url(raw_proxy) if raw_proxy else ""

                for sess_obj in iter_adapter_sessions(adapter):
                    if hasattr(sess_obj, "mount"):
                        configure_session_pool(sess_obj, pool_connections=16, pool_maxsize=32)
                        if norm_proxy:
                            sess_obj.trust_env = False
                            sess_obj.proxies = {"http": norm_proxy, "https": norm_proxy}
                setattr(adapter, "account_name", account_name or "")
                # v2.54.0: 同一 (drive_type, account_name) 新配置覆盖旧缓存键，防止 50 号 2h 令牌轮换泄漏 Session
                if account_name:
                    prefix_dt = str(drive_type or "").strip()
                    prefix_an = str(account_name or "").strip()
                    for old_k in list(cls._instance_cache.keys()):
                        if old_k == cache_key:
                            continue
                        if isinstance(old_k, tuple) and len(old_k) >= 2:
                            if str(old_k[0] or "") == prefix_dt and str(old_k[1] or "") == prefix_an:
                                cls._instance_cache.pop(old_k, None)
                        else:
                            parts = str(old_k).split(":", 3)
                            if len(parts) >= 2 and parts[0] == prefix_dt and parts[1] == prefix_an:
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
        for pattern, drive_type in cls.URL_PATTERNS.items():
            if re.search(pattern, url):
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
                )
                if adapter:
                    self.adapters[name] = adapter
                    if not hasattr(self, "account_meta"):
                        self.account_meta = {}
                    self.account_meta[name] = {
                        "id": int(account.get("id", i) or i),
                        "name": name,
                        "drive_type": str(drive_type or "").strip().lower(),
                        "priority": int(account.get("priority", 100) or 100),
                        "is_default": bool(account.get("default", False)),
                        "runtime_status": str(account.get("runtime_status") or "").strip().lower(),
                        "free_ratio": float(account.get("free_ratio")) if account.get("free_ratio") is not None else 0.5,
                    }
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
                    if not hasattr(self, "account_meta"):
                        self.account_meta = {}
                    self.account_meta[name] = {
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
        from app.services import account_selector

        meta_map = getattr(self, "account_meta", {}) or {}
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
                    "is_default": bool(meta.get("is_default", self.default_adapters_by_type.get(dt) is adapter)),
                    "runtime_status": str(meta.get("runtime_status") or "").strip().lower(),
                    "free_ratio": float(meta.get("free_ratio")) if meta.get("free_ratio") is not None else 0.5,
                    "is_active": True if bool(getattr(adapter, "no_login", False)) else bool(getattr(adapter, "is_active", False)),
                    "adapter": adapter,
                }
            )
        selected = account_selector.select_for_task(
            None,
            task,
            exclude=exclude,
            allow_inactive=allow_inactive,
            candidates=candidates,
        )
        if selected is not None:
            return selected.get("adapter")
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
        needed_names = set()
        needed_types = set()

        for task in tasklist:
            # 任务已显式指定账户名时精准只初始化该账户，避免 40 个同类型账号串行重登风暴
            account_name = str(task.get("account_name") or "").strip()
            if account_name:
                needed_names.add(account_name)
                continue
            # 未指定账户名时再根据分享链接判断网盘类型
            if shareurl := task.get("shareurl", ""):
                if drive_type := AdapterFactory.get_drive_type_by_url(shareurl):
                    needed_types.add(drive_type)

        # 筛选需要初始化的适配器
        needed_adapters = {
            name: adapter
            for name, adapter in self.adapters.items()
            if name in needed_names or adapter.DRIVE_TYPE in needed_types
        }

        if not needed_adapters:
            # 没有匹配到任何适配器，回退到全部初始化
            return self._init_adapters(self.adapters)

        return self._init_adapters(needed_adapters)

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
        for name, adapter in adapters.items():
            if getattr(adapter, "is_active", False):
                success_count += 1
                self.last_init_errors.pop(name, None)
                continue
            try:
                ok = bool(adapter.init())
            except Exception as exc:
                ok = False
                adapter.last_init_error = str(exc).strip() or type(exc).__name__
            if ok:
                success_count += 1
                self.last_init_errors.pop(name, None)
                logger.info("账户 '%s' (%s) 登录成功: %s", name, adapter.DRIVE_TYPE, adapter.nickname)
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
