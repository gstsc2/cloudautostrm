# -*- coding: utf-8 -*-
"""
迅雷网盘适配器
基于 xinyue-search 项目的 API 实现方式
使用 requests 直接调用迅雷网盘 API
"""
import re
import json
import time
import logging
import hashlib
import threading
from typing import Dict, List, Tuple, Optional, Any
from datetime import datetime

import requests

from app.core.net_safety import scrub_sensitive_text
from app.extensions.adapters.adapter_pagination import stalled_page, truncated_listing
from ._parts_a1b import thunder
from ._parts_a1b.ownership import valid_id, validate_receipt
from app.extensions.adapters.base_adapter import AdapterProtocolError, BaseCloudDriveAdapter
from app.extensions.adapters.xunlei_download import XunleiDownloadMixin
from app.extensions.adapters.xunlei_qrcode_auth import XunleiQrcodeAuthMixin


logger = logging.getLogger(__name__)


# ==================== 常量定义 ====================
API_BASE = "https://api-pan.xunlei.com"
AUTH_BASE = "https://xluser-ssl.xunlei.com"

CLIENT_ID = "Xqp0kJBXWhwaTpB6"

XUNLEI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
)

XUNLEI_HEADERS = {
    "Accept": "*/*",
    "Content-Type": "application/json",
    "Origin": "https://pan.xunlei.com",
    "Referer": "https://pan.xunlei.com/",
    "User-Agent": XUNLEI_UA,
    "x-client-id": CLIENT_ID,
}

# 固定设备 ID 和 captcha 签名（三者配套，不可单独修改）
DEVICE_ID = "925b7631473a13716b791d7f28289cad"
CAPTCHA_SIGN = "1.fe2108ad808a74c9ac0243309242726c"
CAPTCHA_TIMESTAMP = "1645241033384"

# 文件列表过滤条件
FILE_LIST_FILTERS = json.dumps({
    "phase": {"eq": "PHASE_TYPE_COMPLETE"},
    "trashed": {"eq": False},
})

# 错误码映射
ERROR_CODES = {
    "ALREADY_EXISTED": "文件已存在",
    "FORBIDDEN": "无权限操作",
    "NOT_FOUND": "资源不存在",
    "INVALID_ARGUMENT": "参数错误",
    "UNAUTHENTICATED": "认证失败，请重新登录",
    "PERMISSION_DENIED": "权限不足",
    "RESOURCE_EXHAUSTED": "配额已用尽",
    "SENSITIVE_RESOURCE": "该分享内容可能涉及违规信息，无法访问",
    "WRONG_PASS_CODE": "提取码错误",
}

# 全局配置保存函数
_global_config_saver = None


def _config_saver_factory(config_path: str):
    """创建配置保存函数"""
    def save_config(new_refresh_token: str, account_name: str = None):
        """保存新的 refresh_token 到配置文件"""
        try:
            from quark_auto_save import Config
            config = Config.read_json(config_path)
            if not config:
                logger.warning("[Xunlei] 无法读取配置文件")
                return False

            accounts = config.get("accounts", [])
            updated = False
            current_time = time.time()
            for acc in accounts:
                if acc.get("drive_type") == "xunlei":
                    if account_name and acc.get("name") != account_name:
                        continue
                    acc["cookie"] = new_refresh_token
                    acc["_token_updated_at"] = current_time
                    updated = True
                    logger.debug(f"[Xunlei] 已更新账户 {acc.get('name', 'unknown')} 的 refresh_token (时间戳: {current_time})")
                    if account_name:
                        break

            if updated:
                Config.write_json(config_path, config)
                logger.debug("[Xunlei] refresh_token 已保存到配置文件")
                return True
            else:
                logger.warning("[Xunlei] 未找到需要更新的迅雷网盘账户")
                return False
        except Exception as e:
            logger.error(f"[Xunlei] 保存 refresh_token 失败: {e}")
            return False

    return save_config


def set_config_saver(config_path: str):
    """设置配置保存函数"""
    global _global_config_saver
    if callable(config_path):
        _global_config_saver = config_path
    else:
        _global_config_saver = _config_saver_factory(config_path)


class XunleiAdapter(XunleiQrcodeAuthMixin, XunleiDownloadMixin, BaseCloudDriveAdapter):
    """迅雷网盘适配器"""

    DRIVE_TYPE = "xunlei"
    DRIVE_NAME = "迅雷网盘"
    delete_semantics = "permanent"
    CONFIG_FORMAT = "raw"
    default_config = {
        "refresh_token": "",
        "download_user_agent": "",
        "lsdir_cache_path": "",
        "static_lsdir_cache_path": "",
        "strm_scan_path": "",
        "strm_output_subdir": "",
    }
    config_fields = [
        {
            "key": "refresh_token",
            "label": "Refresh Token",
            "description": "迅雷网盘刷新令牌；系统内部仍兼容存入原有 cookie 字段。",
            "input_type": "textarea",
            "required": True,
            "secret": True,
            "placeholder": "refresh_token",
        },
        {
            "key": "download_user_agent",
            "label": "下载 User-Agent（可选）",
            "description": "仅用于服务器中转播放，留空使用默认下载标识。",
            "input_type": "text", "required": False, "secret": False,
        },
        {
            "key": "lsdir_cache_path",
            "label": "缓存路径",
            "description": "定时扫盘的云盘变动目录（云盘内路径）；留空自动沿用上方「默认转存目录」。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/转存目录",
        },
        {
            "key": "static_lsdir_cache_path",
            "label": "静态缓存路径",
            "description": "已整理归档的云盘大库（只首扫一次、日常不反复全扫）；留空自动沿用上方「默认媒体库根目录」。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/媒体库",
        },
        {
            "key": "strm_scan_path",
            "label": "STRM 扫描路径",
            "description": "需要扫描的云盘目录（支持多行或英文逗号分隔）；留空自动沿用「默认媒体库根目录」→「静态缓存路径」→「动态缓存路径」。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/媒体库",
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
        self._session: requests.Session = self._apply_proxy_to_session(requests.Session())
        self._session.headers.update(XUNLEI_HEADERS)
        self._verified_paths = threading.local()
        self._save_task_contexts: dict[str, tuple] = {}

        # refresh_token 存储在 cookie 字段中
        self._refresh_token: str = str(self.config.get("refresh_token") or self.cookie or "").strip()

        # 账户名称（用于多账户配置保存）
        self._account_name: str = account_name

        # 双 Token（access_token 随刷新落库，重启后从配置恢复复用）
        self._access_token: str = str(self.config.get("access_token") or "").strip()
        try:
            self._access_token_expire: float = float(self.config.get("access_token_expire") or 0)
        except (TypeError, ValueError):
            self._access_token_expire = 0
        self._captcha_token: str = ""
        self._captcha_token_expire: float = 0

        # token 更新时间戳（用于防回滚）
        self._token_updated_at: float = time.time()

        # 设备 ID（使用固定值，与 captcha_sign 配套）
        self._device_id: str = DEVICE_ID

        # 用户信息（随 token 一并落库恢复）
        self._user_id: str = str(self.config.get("user_id") or "")
        self._user_name: str = str(self.config.get("user_name") or "")

        # 恢复的 access_token 仍在有效期内时直接挂到会话头，避免重启后额外刷新
        if self._access_token and time.time() < self._access_token_expire:
            self._session.headers["Authorization"] = f"Bearer {self._access_token}"
            self._session.headers["x-device-id"] = self._device_id

        # 线程可重入锁（_ensure_valid_token 与 _refresh_access_token 共用）
        self._token_lock = threading.RLock()

    # ==================== Token 管理 ====================

    def _refresh_access_token(self, *, failed_token: str = "") -> bool:
        """刷新 access_token（v2.42.1 / Phase 4-3：进程内 RLock + 内存双检 + 前置跨进程锁 + 任一令牌更新即复用）"""
        # 下载组件在收到 401 后调用无参刷新，仍在有效期内的旧令牌也必须淘汰。
        failed_token = failed_token or self._access_token
        with self._token_lock:
            if failed_token and self._access_token and self._access_token != failed_token and time.time() < self._access_token_expire:
                return True
            if not self._refresh_token:
                logger.error("[Xunlei] 没有 refresh_token，无法刷新")
                return False

            from app.extensions.runtime.adapter_credential_store import (
                record_refresh_dispatch,
                record_refresh_unknown_outcome,
                token_refresh_lock_context,
            )

            acc_name = str(getattr(self, "account_name", "") or self._account_name or "").strip() or None
            with token_refresh_lock_context("xunlei", acc_name) as latest_cfg:
                if isinstance(latest_cfg, dict):
                    db_refresh = str(latest_cfg.get("refresh_token") or "").strip()
                    db_access = str(latest_cfg.get("access_token") or "").strip()
                    if db_access and db_access != failed_token and (
                        db_access != self._access_token or (db_refresh and db_refresh != self._refresh_token)
                    ):
                        self._access_token = db_access
                        if db_refresh:
                            self._refresh_token = db_refresh
                        self._access_token_expire = time.time() + 3600
                        self._session.headers["Authorization"] = f"Bearer {self._access_token}"
                        logger.info("[Xunlei] 检测到同账号已被其他进程刷新，直接复用最新令牌")
                        return True
                    if db_refresh and db_refresh != self._refresh_token:
                        self._refresh_token = db_refresh
                    if latest_cfg.get("__lock_timeout__"):
                        logger.warning("[Xunlei] 获取跨进程令牌刷新锁超时，放弃并发重复刷新")
                        return False

                try:
                    url = f"{AUTH_BASE}/v1/auth/token"
                    data = {
                        "client_id": CLIENT_ID,
                        "grant_type": "refresh_token",
                        "refresh_token": self._refresh_token,
                    }
                    # Token 刷新请求不需要 Authorization 和 captcha
                    headers = {
                        "Content-Type": "application/json",
                        "User-Agent": XUNLEI_UA,
                    }

                    if not record_refresh_dispatch("xunlei", acc_name, self._refresh_token):
                        logger.warning("[Xunlei] 单次刷新派发留痕落库失败，已中止外发刷新请求 account=%s", acc_name)
                        return False
                    resp = self._request_with_account_proxy("POST", url, json=data, headers=headers, timeout=30, allow_redirects=False)
                    result = resp.json()

                    if not result.get("access_token") or result["access_token"] == failed_token:
                        logger.error("%s", scrub_sensitive_text("[Xunlei] 刷新授权失败"))
                        return False

                    self._access_token = result["access_token"]
                    self._access_token_expire = time.time() + int(result.get("expires_in", 7200)) - 120

                    # 更新 refresh_token（迅雷会轮转）
                    new_refresh = result.get("refresh_token", "")
                    if new_refresh and new_refresh != self._refresh_token:
                        self._refresh_token = new_refresh
                        logger.debug("[Xunlei] refresh_token 已轮转")

                    # 提取用户信息
                    self._user_id = str(result.get("user_id", ""))
                    self._user_name = result.get("user_name", "")

                    # 更新 session headers
                    self._session.headers["Authorization"] = f"Bearer {self._access_token}"
                    self._session.headers["x-device-id"] = self._device_id

                    # access_token 与轮转后的 refresh_token 一并落库，重启后可直接复用
                    self._save_refresh_token()

                    logger.debug("[Xunlei] 刷新授权成功")
                    return True

                except Exception as e:
                    record_refresh_unknown_outcome(
                        "xunlei",
                        acc_name,
                        self._refresh_token,
                        reason=f"迅雷云盘单次刷新令牌请求异常（{type(e).__name__}），结果未知，已停止自动重放",
                    )
                    logger.error("%s", scrub_sensitive_text(f"[Xunlei] 刷新授权异常 {type(e).__name__}"))
                    return False

    def _refresh_captcha_token(self) -> bool:
        """刷新 captcha_token"""
        try:
            url = f"{AUTH_BASE}/v1/shield/captcha/init"
            data = {
                "client_id": CLIENT_ID,
                "action": "get:/drive/v1/share",
                "device_id": self._device_id,
                "meta": {
                    "username": "",
                    "phone_number": "",
                    "email": "",
                    "package_name": "pan.xunlei.com",
                    "client_version": "1.45.0",
                    "captcha_sign": CAPTCHA_SIGN,
                    "timestamp": CAPTCHA_TIMESTAMP,
                    "user_id": self._user_id or "0",
                },
            }
            headers = {
                "Content-Type": "application/json",
                "User-Agent": XUNLEI_UA,
            }

            resp = self._request_with_account_proxy("POST", url, json=data, headers=headers, timeout=30, allow_redirects=False)
            result = resp.json()

            if "captcha_token" not in result:
                logger.error("%s", scrub_sensitive_text("[Xunlei] 获取验证信息失败"))
                return False

            self._captcha_token = result["captcha_token"]
            self._captcha_token_expire = time.time() + int(result.get("expires_in", 300)) - 10

            # 更新 session headers
            self._session.headers["x-captcha-token"] = self._captcha_token

            logger.debug("[Xunlei] captcha_token 获取成功")
            return True

        except Exception as e:
            logger.error("%s", scrub_sensitive_text(f"[Xunlei] 获取验证信息异常 {type(e).__name__}"))
            return False

    def _ensure_tokens_valid(self) -> bool:
        """确保双 Token 都有效"""
        access_ok = self._access_token and time.time() < self._access_token_expire
        captcha_ok = self._captcha_token and time.time() < self._captcha_token_expire

        if access_ok and captcha_ok:
            return True

        with self._token_lock:
            # 双重检查
            access_ok = self._access_token and time.time() < self._access_token_expire
            captcha_ok = self._captcha_token and time.time() < self._captcha_token_expire

            if not access_ok:
                if not self._refresh_access_token():
                    return False

            if not captcha_ok:
                if not self._refresh_captcha_token():
                    return False

        return True

    def _save_refresh_token(self):
        """持久化最新 token（由启动时注入的 DB saver 写回 drive_accounts）"""
        global _global_config_saver
        if not _global_config_saver:
            return
        try:
            acc_name = str(getattr(self, "account_name", "") or self._account_name or "").strip()
            _global_config_saver(self.export_runtime_config(), acc_name)
            self._token_updated_at = time.time()
        except Exception as e:
            logger.warning("%s", scrub_sensitive_text(f"[Xunlei] 保存授权异常 {type(e).__name__}"))

    def _sync_runtime_config(self) -> None:
        self.config["refresh_token"] = self._refresh_token
        self.config["access_token"] = self._access_token
        self.config["access_token_expire"] = self._access_token_expire
        if self._user_id:
            self.config["user_id"] = self._user_id
        if self._user_name:
            self.config["user_name"] = self._user_name
        self.cookie = self.serialize_config(self.config)

    def export_runtime_config(self) -> dict[str, Any]:
        self._sync_runtime_config()
        return dict(self.config)

    # ==================== 请求方法 ====================

    def _request(self, method: str, url: str, body: Dict = None, params: Dict = None) -> Dict:
        """发送 HTTP 请求并返回 JSON（走基类统一节流与指数退避重试）"""
        if not self._ensure_tokens_valid():
            return {"error": "TokenInvalid", "error_description": "Token 无效"}

        req_method = method.upper()
        req_kw: dict[str, Any] = {"params": params, "timeout": 30}
        if req_method != "GET":
            req_kw["json"] = body
        read_only = req_method in {"GET", "HEAD"}
        try:
            for attempt in range(2):
                previous = self._access_token
                resp = self._request_with_retry(
                    req_method, url, session=self._session, attempts=3, idempotent=read_only,
                    headers={"Authorization": f"Bearer {previous}"}, allow_redirects=False,
                    raise_on_retry_exhausted=False, **req_kw,
                )
                if resp.status_code != 401:
                    data = resp.json()
                    if not 200 <= resp.status_code < 300:
                        data["error_code"] = resp.status_code
                    return data
                if (attempt or not read_only or not self._refresh_access_token(failed_token=previous)
                        or not self._access_token or self._access_token == previous):
                    break
            return {"error": "TokenInvalid", "error_code": 401, "error_description": "迅雷登录已失效"}
        except Exception as e:
            message = scrub_sensitive_text(f"[Xunlei] HTTP 请求失败 {type(e).__name__}")
            logger.error("%s", message)
            return {"error": "RequestError", "error_description": message}

    def _get_error_message(self, result: Dict) -> str:
        """从响应中提取错误信息"""
        if "error_description" in result:
            return result["error_description"]
        if "error" in result:
            code = result["error"]
            return ERROR_CODES.get(code, code)
        if "share_status_text" in result:
            return result["share_status_text"]
        return "未知错误"

    def _has_error(self, result: Dict) -> bool:
        """检查响应是否包含错误"""
        return (not isinstance(result, dict) or bool(result.get("error")) or result.get("success") is False
                or result.get("error_code") not in (None, 0, "0")
                or result.get("code") not in (None, 0, "0", 200, "200"))

    # ==================== 数据格式转换 ====================

    def _convert_xunlei_item(self, item: Dict) -> Dict:
        """将迅雷文件项转换为统一格式"""
        is_folder = item.get("kind") == "drive#folder"
        file_id = item.get("id", "")
        size = int(item.get("size", 0) or 0)

        # 时间解析
        updated_at = 0
        time_str = item.get("modified_time") or item.get("created_time", "")
        if time_str:
            try:
                dt = datetime.fromisoformat(time_str.replace("Z", "+00:00"))
                updated_at = int(dt.timestamp() * 1000)
            except (TypeError, ValueError) as exc:
                logger.debug("[Xunlei] parse item timestamp failed value=%r: %s", time_str, exc)

        return {
            "fid": file_id,
            "file_name": item.get("name", ""),
            "file_type": 0 if is_folder else 1,
            "dir": is_folder,
            "size": size,
            "updated_at": updated_at,
            "share_fid_token": file_id,
        }

    # ==================== 公共接口实现 ====================

    def init(self) -> Any:
        """初始化账户，验证 refresh_token 有效性"""
        if not self._refresh_token:
            logger.error("[Xunlei] 未配置 refresh_token")
            return False

        if not (self._access_token and time.time() < self._access_token_expire - 60) and not self._refresh_access_token():
            return False

        if not self._refresh_captcha_token():
            logger.warning("[Xunlei] captcha_token 获取失败，部分功能可能受限")

        self.is_active = True
        self.nickname = self._user_name or f"迅雷用户{self.index}"

        return {
            "user_id": self._user_id,
            "user_name": self._user_name,
            "nickname": self.nickname,
        }

    def get_account_info(self) -> Any:
        """获取账户信息"""
        return self.init()

    def _get_user_me(self) -> Dict[str, Any]:
        url = f"{AUTH_BASE}/v1/user/me"
        result = self._request("GET", url)
        if not isinstance(result, dict):
            return {}
        if self._has_error(result):
            return {}
        return result

    def _get_drive_about(self) -> Dict[str, Any]:
        url = f"{API_BASE}/drive/v1/about"
        result = self._request("GET", url)
        if not isinstance(result, dict):
            return {}
        if self._has_error(result):
            return {}
        return result

    def get_account_config(self) -> Dict[str, Any]:
        """获取迅雷账户配置/容量信息"""
        user_info: Dict[str, Any] = {}
        about_info: Dict[str, Any] = {}

        try:
            if self._ensure_tokens_valid():
                user_info = self._get_user_me() or {}
                about_info = self._get_drive_about() or {}
        except Exception:
            user_info = {}
            about_info = {}

        nickname = (
            user_info.get("name")
            or self._user_name
            or self.nickname
            or f"迅雷用户{self.index}"
        )
        if nickname:
            self.nickname = nickname

        username = (
            user_info.get("phone_number")
            or user_info.get("sub")
            or user_info.get("id")
            or self._user_id
            or nickname
        )

        quota = about_info.get("quota") if isinstance(about_info, dict) else None
        used_space = None
        total_space = None
        if isinstance(quota, dict):
            try:
                if quota.get("usage") is not None:
                    used_space = int(quota.get("usage") or 0)
            except Exception:
                used_space = None
            try:
                if quota.get("limit") is not None:
                    total_space = int(quota.get("limit") or 0)
            except Exception:
                total_space = None

        member_type = ""
        member_status: Dict[str, Any] = {}
        try:
            vip_info = user_info.get("vip_info") if isinstance(user_info, dict) else None
            vip_flag = False
            expire_time = ""
            level = ""
            if isinstance(vip_info, list) and vip_info:
                for it in vip_info:
                    if not isinstance(it, dict):
                        continue
                    if str(it.get("is_vip") or "") == "1":
                        vip_flag = True
                        expire_time = str(it.get("expire_time") or "")
                        level = str(it.get("level") or "")
                        break
            if vip_flag:
                member_type = "VIP"
                member_status = {"is_vip": True, "level": level or None, "expire_time": expire_time or None}
            else:
                member_status = {"is_vip": False}
        except Exception:
            member_type = ""
            member_status = {}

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
                "account_info": user_info or None,
                "member_info": {
                    "about": about_info or None,
                },
            },
        }

    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        """获取分享令牌"""
        try:
            params = {
                "share_id": pwd_id,
                "pass_code": passcode,
                "limit": 100,
                "pass_code_token": "",
                "page_token": "",
                "thumbnail_size": "SIZE_SMALL",
            }

            result = self._request("GET", f"{API_BASE}/drive/v1/share", params=params)

            if self._has_error(result):
                msg = self._get_error_message(result)
                return {"status": 400, "code": 1, "message": msg}

            # 检查分享状态
            share_status = result.get("share_status", "")
            if share_status and share_status != "OK":
                status_text = result.get("share_status_text", "")
                if share_status == "SENSITIVE_RESOURCE":
                    status_text = ERROR_CODES.get("SENSITIVE_RESOURCE")
                return {
                    "status": 400,
                    "code": 1,
                    "message": status_text or "分享已失效",
                }

            pass_code_token = result.get("pass_code_token", "")

            return {
                "status": 200,
                "code": 0,
                "data": {
                    "stoken": pass_code_token,
                    "share_id": pwd_id,
                    "share_info": result,
                },
                "message": "success",
            }
        except Exception as e:
            logger.error(f"[Xunlei] 获取分享令牌失败: {e}")
            return {"status": 500, "code": 1, "message": str(e)}

    def get_detail(
        self,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        _fetch_share: int = 0,
        fetch_share_full_path: int = 0,
    ) -> Dict:
        """获取分享文件详情列表"""
        try:
            file_list = []
            page_token = ""

            while True:
                params = {
                    "share_id": pwd_id,
                    "pass_code_token": stoken,
                    "limit": 100,
                    "page_token": page_token,
                    "thumbnail_size": "SIZE_SMALL",
                }

                # 如果指定了子目录
                if pdir_fid and pdir_fid != "0":
                    params["parent_id"] = pdir_fid
                    url = f"{API_BASE}/drive/v1/share/detail"
                else:
                    url = f"{API_BASE}/drive/v1/share"

                result = self._request("GET", url, params=params)

                if self._has_error(result):
                    msg = self._get_error_message(result)
                    return {"code": 1, "message": msg, "data": {"list": []}}

                files = result.get("files", [])
                for item in files:
                    file_list.append(self._convert_xunlei_item(item))

                page_token = result.get("next_page_token", "")
                if not page_token:
                    break

            return {
                "code": 0,
                "message": "success",
                "data": {"list": file_list},
                "metadata": {"_total": len(file_list)},
            }

        except Exception as e:
            logger.error(f"[Xunlei] 获取分享详情失败: {e}")
            return {"code": 1, "message": str(e), "data": {"list": []}}

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        """列出用户网盘目录内容"""
        if not self._ensure_tokens_valid():
            return {"code": 1, "message": "Token 无效", "data": {"list": []}}

        try:
            from ._parts_a1b.native_pages import PageEvidence
            hints = PageEvidence()
            file_list = []
            seen_fids: set[str] = set()
            seen_tokens: set[str] = set()
            page_token = ""
            max_pages = 500
            
            # 判断是否是根目录
            is_root = not pdir_fid or str(pdir_fid) == "0" or str(pdir_fid) == ""

            for page_idx in range(1, max_pages + 1):
                if page_token:
                    seen_tokens.add(page_token)
                params = {
                    "filters": FILE_LIST_FILTERS,
                    "with_audit": "true",
                    "thumbnail_size": "SIZE_SMALL",
                    "limit": 1000,
                }
                
                # 只有访问子目录时才传递 parent_id 参数
                # 根目录时不传递 parent_id 参数
                if not is_root:
                    params["parent_id"] = str(pdir_fid)
                
                if page_token:
                    params["page_token"] = page_token

                result = self._request("GET", f"{API_BASE}/drive/v1/files", params=params)

                if self._has_error(result):
                    msg = self._get_error_message(result)
                    return {"code": 1, "message": msg, "data": {"list": []}}

                if not isinstance(result, dict) or "files" not in result or not isinstance(result.get("files"), list):
                    return {
                        "code": 1,
                        "protocol_drift": True,
                        "protocol_drift_reason": "missing_files",
                        "message": "protocol_drift: 迅雷云盘列目录响应缺少 files 列表字段",
                        "data": {"list": []},
                    }
                files = result["files"]
                hints.cursor_page(result, "next_page_token", files, params["limit"])
                if hints.invalid:
                    return hints.failure(truncated_listing())
                added_in_page = 0
                for item in files:
                    row = self._convert_xunlei_item(item)
                    fid_key = str(row.get("fid") or "")
                    if fid_key and fid_key in seen_fids:
                        hints.invalid = True
                        continue
                    if fid_key:
                        seen_fids.add(fid_key)
                    file_list.append(row)
                    added_in_page += 1
                    if max_items > 0 and len(file_list) >= max_items:
                        break

                # max_items 限量：达到上限后提前终止分页
                if max_items > 0 and len(file_list) >= max_items:
                    file_list = file_list[:max_items]
                    break

                next_token = str(result.get("next_page_token") or "")
                if stalled_page(added_in_page, continued=bool(seen_tokens), cursor=next_token, seen=seen_tokens):
                    return truncated_listing()
                if not next_token:
                    break
                if page_idx >= max_pages:
                    return truncated_listing()
                page_token = next_token

            return hints.finish(file_list, max_items)

        except Exception as e:
            logger.error(f"[Xunlei] 列出目录失败: {e}")
            return {"code": 1, "message": str(e), "data": {"list": []}}

    def save_file(
        self,
        fid_list: List[str],
        fid_token_list: List[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: List[str] = None,
    ) -> Dict:
        """转存文件到指定目录"""
        if not self._ensure_tokens_valid():
            return {"code": 1, "message": "Token 无效", "data": {}}

        try:
            parent_id = to_pdir_fid if to_pdir_fid and str(to_pdir_fid) != "0" else ""
            before_items = self.snapshot_dest_dir_items(parent_id) if file_names else None

            body = {
                "parent_id": parent_id,
                "share_id": pwd_id,
                "pass_code_token": stoken,
                "file_ids": fid_token_list,
                "ancestor_ids": [],
                "specify_parent_id": True,
            }

            result = self._request("POST", f"{API_BASE}/drive/v1/share/restore", body=body)

            if self._has_error(result):
                msg = self._get_error_message(result)
                return {"code": 1, "message": msg, "data": {}}

            # 提取 task_id
            task_id = result.get("restore_task_id")
            if not valid_id(task_id):
                return {"code": 1, "message": "迅雷未返回转存任务编号，无法确认结果", "data": {}}
            task_id = str(task_id).strip()
            if len(self._save_task_contexts) >= 512:
                self._save_task_contexts.pop(next(iter(self._save_task_contexts)), None)
            self._save_task_contexts[task_id] = (frozenset(before_items) if before_items is not None else None, tuple(fid_list))

            return {
                "code": 0,
                "message": "success",
                "data": {
                    "task_id": task_id,
                },
            }

        except Exception as e:
            logger.error(f"[Xunlei] 转存失败: {e}")
            return {"code": 1, "message": str(e), "data": {}}

    def query_task(self, task_id: str) -> Dict:
        """查询任务状态"""
        if not valid_id(task_id) or str(task_id).startswith("xunlei_sync_"):
            return {"status": 400, "code": 1, "message": "迅雷任务编号无效", "data": {"status": -1}}
        retry_index = 0
        max_retries = 60

        while retry_index < max_retries:
            try:
                result = self._request("GET", f"{API_BASE}/drive/v1/tasks/{task_id}")

                if self._has_error(result):
                    msg = self._get_error_message(result)
                    return {"status": 500, "code": 1, "message": msg, "data": {"status": 0}}

                phase = result.get("phase")
                if (str(result.get("id", task_id)) != str(task_id)
                        or phase in {"PHASE_TYPE_ERROR", "PHASE_TYPE_CANCELED", "PHASE_TYPE_CANCELLED", "PHASE_TYPE_FAILED"}):
                    self._save_task_contexts.pop(str(task_id), None)
                    return {"status": 500, "code": 1, "message": "迅雷转存任务失败", "data": {"status": -1}}
                if not phase:
                    return {"code": 1, "message": "迅雷未返回任务状态", "data": {"status": -1}}
                if phase == "PHASE_TYPE_COMPLETE":
                    before, sources = self._save_task_contexts.get(str(task_id), (None, ()))
                    trace = (result.get("params") or {}).get("trace_file_ids")
                    values = json.loads(trace) if isinstance(trace, str) and trace else trace or []
                    if isinstance(values, dict):
                        if not sources or set(values) != set(map(str, sources)):
                            raise ValueError("迅雷转存回执与原文件不匹配")
                        values = [values[str(source)] for source in sources]
                    save_as_top_fids = validate_receipt(values, before, sources)
                    if sources and (len(save_as_top_fids) != len(sources) or not all(save_as_top_fids)):
                        raise ValueError("迅雷转存回执不完整")
                    self._save_task_contexts.pop(str(task_id), None)
                    return {
                        "status": 200,
                        "code": 0,
                        "data": {
                            "status": 2,
                            "task_title": result.get("name", "转存文件"),
                            "save_as": {"save_as_top_fids": save_as_top_fids},
                        },
                        "message": "success",
                    }

                # 任务进行中
                if retry_index == 0:
                    logger.debug(f"[Xunlei] 等待任务执行: {result.get('name', task_id)}")

                retry_index += 1
                time.sleep(0.5)

            except Exception as e:
                logger.error(f"[Xunlei] 查询任务失败: {e}")
                return {"status": 500, "code": 1, "message": str(e), "data": {"status": 0}}

        return {
            "status": 500,
            "code": 1,
            "message": "任务查询超时",
            "data": {"status": 0},
        }

    def mkdir(self, dir_path: str) -> Dict:
        """创建目录"""
        if not self._ensure_tokens_valid():
            return {"code": 1, "message": "Token 无效"}

        try:
            parts = [p for p in dir_path.strip("/").split("/") if p]
            if not parts:
                return {"code": 1, "message": "目录路径无效"}

            parent_id = ""
            created_id = None
            created_name = None

            for name in parts:
                # 检查目录是否存在
                existing = self._find_by_name(parent_id, name, "drive#folder")
                if existing:
                    parent_id = existing.get("id", "")
                    created_id = parent_id
                    created_name = name
                    continue

                # 创建目录
                body = {
                    "kind": "drive#folder",
                    "parent_id": parent_id,
                    "name": name,
                }

                result = self._request("POST", f"{API_BASE}/drive/v1/files", body=body)

                if self._has_error(result):
                    msg = self._get_error_message(result)
                    return {"code": 1, "message": msg}

                parent_id = result.get("file", {}).get("id", "") or result.get("id", "")
                if not valid_id(parent_id):
                    raise ValueError("迅雷未返回新目录的编号，已停止创建")
                created_id = parent_id
                created_name = name

            return {
                "code": 0,
                "message": "success",
                "data": {"fid": created_id, "file_name": created_name},
            }
        except Exception as e:
            logger.error(f"[Xunlei] 创建目录失败: {e}")
            return {"code": 1, "message": str(e)}

    def _find_by_name(self, parent_id: str, name: str, kind: str = None, *, for_download: bool = False) -> Optional[Dict]:
        return thunder.find_child(self, f"{API_BASE}/drive/v1/files", FILE_LIST_FILTERS,
                                  parent_id, name, kind, for_download)

    def rename(self, fid: str, file_name: str) -> Dict:
        """重命名文件"""
        if not self._ensure_tokens_valid():
            return {"code": 1, "message": "Token 无效"}

        try:
            body = {"name": file_name}
            result = self._request("PATCH", f"{API_BASE}/drive/v1/files/{fid}", body=body)

            if self._has_error(result):
                msg = self._get_error_message(result)
                return {"code": 1, "message": msg}

            return {"code": 0, "message": "success"}
        except Exception as e:
            logger.error(f"[Xunlei] 重命名失败: {e}")
            return {"code": 1, "message": str(e)}

    def delete(self, filelist: List[str], *, expected_parent_fid: str | None = None, permanent: bool = False) -> Dict:
        """删除文件"""
        if permanent is not True:
            return {"code": 403, "message": "迅雷没有回收站，必须明确确认彻底删除"}
        if not self._ensure_tokens_valid():
            return {"code": 1, "message": "Token 无效"}

        try:
            thunder.check_delete(self, f"{API_BASE}/drive/v1/files", filelist, expected_parent_fid)
            body = {"ids": filelist, "space": ""}
            result = self._request("POST", f"{API_BASE}/drive/v1/files:batchDelete", body=body)

            if self._has_error(result):
                msg = self._get_error_message(result)
                return {"code": 1, "message": msg}

            return {"code": 0, "message": "success"}
        except Exception as e:
            logger.error(f"[Xunlei] 删除失败: {e}")
            return {"code": 1, "message": str(e)}

    def get_fids(self, file_paths: List[str], *, for_download: bool = False) -> List[Dict]:
        """根据路径获取文件 ID"""
        if not for_download:
            self._verified_paths.bindings = {}
            if not self._ensure_tokens_valid():
                return []
        results = []
        for path in file_paths:
            if not path or path == "/":
                results.append({"file_path": "/", "fid": ""})
                continue

            parts = [p for p in path.strip("/").split("/") if p]
            parent_id = ""
            for index, name in enumerate(parts):
                kind = "drive#folder" if index < len(parts) - 1 else None
                try:
                    item = self._find_by_name(parent_id, name, kind, for_download=for_download)
                except AdapterProtocolError:
                    if for_download:
                        raise
                    break
                if not item or not valid_id(item.get("id")) or (kind and item.get("kind") != kind):
                    break
                fid = str(item["id"])
                if not kind and not for_download:
                    bindings = self._verified_paths.bindings
                    bindings[fid] = (parent_id, name, item.get("kind"))
                parent_id = fid
            else:
                results.append({"file_path": path, "fid": parent_id})

        return results

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """解析迅雷网盘分享链接（委托单一真相源 extract_share_url_for_adapter）。"""
        from app.services.resource_share_identity import extract_share_url_for_adapter

        return extract_share_url_for_adapter(url, drive_type="xunlei", default_pdir_fid="0")
