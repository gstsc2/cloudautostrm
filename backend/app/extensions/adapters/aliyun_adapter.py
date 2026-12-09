# -*- coding: utf-8 -*-
"""
阿里云盘适配器
基于 requests 直接调用阿里云盘 API 实现
参考 aligo 项目的实现方式
"""
import re
import json
import time
import random
import logging
import hashlib
import threading
from typing import Dict, List, Tuple, Optional, Any, Callable
from urllib.parse import urlparse, unquote

import requests

from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter


logger = logging.getLogger(__name__)


# ==================== 常量定义 ====================
API_HOST = "https://api.aliyundrive.com"
AUTH_HOST = "https://auth.aliyundrive.com"
PASSPORT_HOST = "https://passport.aliyundrive.com"
OPEN_HOST = "https://open.alipan.com"

# 客户端 ID
CLIENT_ID = "25dzX3vbYqktVxyX"

# User-Agent
ALIYUN_UA = "AliApp(AYSD/5.8.0) com.alicloud.databox/37029260 Channel/36176927979800@rimet_android_5.8.0 language/zh-CN /Android Mobile/Xiaomi Redmi"

# 统一请求头
UNI_HEADERS = {
    "Referer": "https://aliyundrive.com",
    "User-Agent": ALIYUN_UA,
    "x-canary": "client=Android,app=adrive,version=v5.8.0",
    "Content-Type": "application/json",
}

# API 端点
V2_USER_GET = "/v2/user/get"
V2_FILE_LIST = "/v2/file/list"
ADRIVE_V3_FILE_LIST = "/adrive/v3/file/list"
V2_FILE_GET = "/v2/file/get"
V2_FILE_CREATE = "/v2/file/create"
V2_FILE_COPY = "/v2/file/copy"
V2_RECYCLEBIN_TRASH = "/v2/recyclebin/trash"
V3_FILE_UPDATE = "/v3/file/update"
V2_ACCOUNT_TOKEN = "/v2/account/token"
ADRIVE_V2_SHARE_LINK_GET_SHARE_BY_ANONYMOUS = "/adrive/v2/share_link/get_share_by_anonymous"
V2_SHARE_LINK_GET_SHARE_TOKEN = "/v2/share_link/get_share_token"
ADRIVE_V2_FILE_LIST_BY_SHARE = "/adrive/v2/file/list_by_share"
ADRIVE_V2_FILE_GET_BY_SHARE = "/adrive/v2/file/get_by_share"
ADRIVE_V2_BATCH = "/adrive/v2/batch"
ADRIVE_V1_FILE_GET_PATH = "/adrive/v1/file/get_path"

# 二维码登录相关
NEWLOGIN_QRCODE_GENERATE_DO = "/newlogin/qrcode/generate.do"
NEWLOGIN_QRCODE_QUERY_DO = "/newlogin/qrcode/query.do"


def _config_saver_factory(config_path: str):
    """创建配置保存函数"""
    def save_config(new_refresh_token: str, account_name: str = None):
        """保存新的 refresh_token 到配置文件"""
        try:
            from quark_auto_save import Config
            config = Config.read_json(config_path)
            if not config:
                logger.warning("[Aliyun] 无法读取配置文件")
                return False
            
            # 更新 accounts 中对应账户的 cookie (refresh_token)
            accounts = config.get("accounts", [])
            updated = False
            current_time = time.time()
            for acc in accounts:
                if acc.get("drive_type") == "aliyun":
                    # 如果指定了账户名，只更新匹配的账户
                    if account_name and acc.get("name") != account_name:
                        continue
                    acc["cookie"] = new_refresh_token
                    # 记录 token 更新时间戳，用于防止回滚
                    acc["_token_updated_at"] = current_time
                    updated = True
                    logger.info(f"[Aliyun] 已更新账户 {acc.get('name', 'unknown')} 的 refresh_token (时间戳: {current_time})")
                    if account_name:
                        break
            
            if updated:
                Config.write_json(config_path, config)
                logger.info("[Aliyun] refresh_token 已保存到配置文件")
                return True
            else:
                logger.warning("[Aliyun] 未找到需要更新的阿里云盘账户")
                return False
        except Exception as e:
            logger.error(f"[Aliyun] 保存 refresh_token 失败: {e}")
            return False
    
    return save_config


# 全局配置保存函数（在适配器初始化时设置）
_global_config_saver: Optional[Callable] = None


class AliyunToken:
    """阿里云盘 Token 信息"""
    
    def __init__(self, token_data: Dict = None):
        if token_data is None:
            token_data = {}
        self.access_token: str = token_data.get("access_token", "")
        self.refresh_token: str = token_data.get("refresh_token", "")
        self.expires_in: int = int(token_data.get("expires_in", 0) or 0)
        self.token_type: str = token_data.get("token_type", "Bearer")
        self.user_id: str = str(token_data.get("user_id", ""))
        self.user_name: str = str(token_data.get("user_name", ""))
        self.nick_name: str = str(token_data.get("nick_name", ""))
        self.default_drive_id: str = str(token_data.get("default_drive_id", ""))
        self.default_sbox_drive_id: str = str(token_data.get("default_sbox_drive_id", ""))
        # 确保 expire_time 是数字类型
        expire_time = token_data.get("expire_time", 0)
        if isinstance(expire_time, str):
            try:
                expire_time = float(expire_time)
            except (ValueError, TypeError):
                expire_time = 0
        self.expire_time: float = float(expire_time) if expire_time else (time.time() + self.expires_in - 60)
        # 记录 token 更新时间戳，用于版本控制
        self.updated_at: float = time.time()
    
    @property
    def is_expired(self) -> bool:
        """检查 token 是否过期"""
        try:
            return time.time() >= float(self.expire_time)
        except (ValueError, TypeError):
            return True
    
    def to_dict(self) -> Dict:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_in": self.expires_in,
            "token_type": self.token_type,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "nick_name": self.nick_name,
            "default_drive_id": self.default_drive_id,
            "default_sbox_drive_id": self.default_sbox_drive_id,
            "expire_time": self.expire_time,
            "updated_at": self.updated_at,
        }


class AliyunAdapter(BaseCloudDriveAdapter):
    """阿里云盘适配器"""

    DRIVE_TYPE = "aliyun"
    DRIVE_NAME = "阿里云盘"
    delete_semantics = "recycle"
    CONFIG_FORMAT = "raw"
    supports_move: bool = True
    default_config = {
        "refresh_token": "",
        "open_access_token": "",
        "lsdir_cache_path": "",
        "static_lsdir_cache_path": "",
        "strm_scan_path": "",
        "strm_output_subdir": "",
    }
    config_fields = [
        {
            "key": "refresh_token",
            "label": "Refresh Token",
            "description": "阿里云盘刷新令牌；系统内部仍兼容存入原有 cookie 字段。",
            "input_type": "textarea",
            "required": True,
            "secret": True,
            "placeholder": "refresh_token",
        },
        {
            "key": "open_access_token",
            "label": "开放平台 Access Token（可选）",
            "description": "阿里云盘官方开放平台 Access Token；配置后列目录优先走 open.alipan.com/adrive/v1.0/openFile/list（每页 200 项），直链优先走 openFile/getDownloadUrl。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "可选，阿里云盘开放平台 access_token",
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
            "description": "需要扫描生成 .strm 的云盘目录（支持多行或英文逗号分隔）；留空自动沿用「默认媒体库根目录」→「静态缓存路径」→「动态缓存路径」。",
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

    # 错误码映射
    ERROR_CODES = {
        "ShareLinkTokenInvalid": "分享链接 Token 无效",
        "NotFound.ShareLink": "分享链接不存在或已过期",
        "ShareLink.Cancelled": "分享链接已取消",
        "ShareLink.Forbidden": "分享链接被禁止访问",
        "InvalidResource.SharePwd": "提取码错误",
        "ParamFlowException": "请求过于频繁，请稍后重试",
        "ForbiddenNoPermission.File": "没有文件操作权限",
        "AlreadyExist.File": "文件已存在",
        "NotFound.File": "文件不存在",
        "InvalidParameter": "参数错误",
        "AccessTokenInvalid": "访问令牌无效，请重新登录",
        "RefreshTokenExpired": "刷新令牌已过期，请重新登录",
        "UserDeviceOffline": "设备已离线",
    }

    def __init__(
        self,
        cookie: str = "",
        index: int = 0,
        config: dict | None = None,
        account_name: str | None = None,
        no_login: bool = False,
    ):
        """
        初始化阿里云盘适配器
        
        Args:
            cookie: refresh_token 字符串
            index: 账户索引
            account_name: 账户名称（用于 token 更新时定位账户）
        """
        super().__init__(cookie, index, config=config, no_login=no_login)
        from app.extensions.runtime.drive_op import configure_session_pool

        self._session: requests.Session = requests.Session()
        configure_session_pool(self._session, pool_connections=16, pool_maxsize=32)
        self._session.headers.update(UNI_HEADERS)
        # v2.50.0 (M-11): 阿里云盘开放平台独立纯净会话（绝不携带非官方安卓 UNI_HEADERS）与 401 冷却熔断
        self._open_session: requests.Session = requests.Session()
        configure_session_pool(self._open_session, pool_connections=16, pool_maxsize=32)
        self._open_session.headers.update({"Accept": "application/json"})
        self._open_api_disabled_until: float = 0.0
        self._rate_limit_min_interval = 0.25
        self._rate_limit_max_interval = 0.45
        
        self._refresh_token: str = str(self.config.get("refresh_token") or self.cookie or "").strip()
        self._token: Optional[AliyunToken] = None
        self._account_name: str = account_name or ""
        self._token_lock = threading.Lock()
        self._save_task_contexts: dict[str, dict[str, Any]] = {}

        # 从配置恢复上次落库的 access_token，仍在有效期内则直接复用，避免重启后额外刷新
        restored_data = {
            key: self.config.get(key)
            for key in (
                "access_token",
                "expires_in",
                "token_type",
                "user_id",
                "user_name",
                "nick_name",
                "default_drive_id",
                "default_sbox_drive_id",
                "expire_time",
            )
            if self.config.get(key) is not None
        }
        if restored_data.get("access_token"):
            restored = AliyunToken({**restored_data, "refresh_token": self._refresh_token})
            if not restored.is_expired:
                self._token = restored
                self._session.headers["Authorization"] = f"Bearer {restored.access_token}"

    def _get_error_message(self, code: str) -> str:
        """获取错误码对应的提示信息"""
        return self.ERROR_CODES.get(code, f"未知错误 ({code})")

    def _init_token(self):
        """初始化并刷新 token"""
        try:
            self._do_refresh_token()
        except Exception as e:
            logger.error(f"[Aliyun] 初始化 token 失败: {e}")

    def _do_refresh_token(self) -> bool:
        """刷新 access_token（v2.42.0：前置跨进程 drive_token_lock + 双检复用最新库内令牌）"""
        with self._token_lock:
            if not self._refresh_token:
                logger.error("[Aliyun] 没有 refresh_token，无法刷新")
                return False

            from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

            with token_refresh_lock_context("aliyun", getattr(self, "_account_name", None)) as latest_cfg:
                # 跨进程双检：若其他 worker 刚刷新并落库了更新的 access_token / refresh_token，直接采用
                if isinstance(latest_cfg, dict):
                    db_refresh = str(latest_cfg.get("refresh_token") or "").strip()
                    db_access = str(latest_cfg.get("access_token") or "").strip()
                    cur_access = str(getattr(self._token, "access_token", "") or "").strip() if self._token else ""
                    if db_access and db_access != cur_access and (db_refresh != self._refresh_token or not cur_access):
                        self._token = AliyunToken(latest_cfg)
                        if db_refresh:
                            self._refresh_token = db_refresh
                        self._session.headers["Authorization"] = f"Bearer {self._token.access_token}"
                        logger.info("[Aliyun] 检测到同账号已被其他进程刷新，直接复用最新令牌")
                        return True
                    if db_refresh and db_refresh != self._refresh_token:
                        self._refresh_token = db_refresh
                    if latest_cfg.get("__lock_timeout__"):
                        logger.warning("[Aliyun] 获取跨进程令牌刷新锁超时，放弃并发重复刷新")
                        return False

                try:
                    # 使用 /v2/account/token 端点，与 aligo 保持一致
                    url = f"{API_HOST}{V2_ACCOUNT_TOKEN}"
                    data = {
                        "refresh_token": self._refresh_token,
                        "grant_type": "refresh_token",
                    }

                    resp = self._session.post(url, json=data, timeout=30)
                    result = resp.json()

                    if "access_token" not in result:
                        code = result.get("code", "Unknown")
                        message = result.get("message", "")
                        logger.error(f"[Aliyun] 刷新 token 失败: {code} - {message}")
                        return False

                    # 更新 token
                    self._token = AliyunToken(result)
                    if self._token.refresh_token:
                        self._refresh_token = self._token.refresh_token

                    # 更新 session 的 Authorization header
                    self._session.headers["Authorization"] = f"Bearer {self._token.access_token}"

                    # access_token 与轮转后的 refresh_token 一并落库，重启后可直接复用
                    self._save_refresh_token()

                    logger.info(f"[Aliyun] Token 刷新成功，用户: {self._token.nick_name}")
                    return True

                except Exception as e:
                    logger.error(f"[Aliyun] 刷新 token 异常: {e}")
                    return False

    def _save_refresh_token(self):
        """持久化最新 token（由启动时注入的 DB saver 写回 drive_accounts）"""
        global _global_config_saver
        if not _global_config_saver:
            return
        try:
            _global_config_saver(self.export_runtime_config(), self._account_name)
        except Exception as e:
            logger.warning(f"[Aliyun] 持久化 token 失败: {e}")

    def _sync_runtime_config(self) -> None:
        if self._token is not None:
            self.config.update(self._token.to_dict())
        self.config["refresh_token"] = self._refresh_token
        self.cookie = self.serialize_config(self.config)

    def export_runtime_config(self) -> dict[str, Any]:
        self._sync_runtime_config()
        return dict(self.config)

    def _ensure_token_valid(self) -> bool:
        """确保 token 有效"""
        if bool(getattr(self, "no_login", False)):
            return False
        if not self._token or self._token.is_expired:
            return self._do_refresh_token()
        return True

    def _request(
        self,
        method: str,
        path: str,
        host: str = API_HOST,
        body: Dict = None,
        headers: Dict = None,
        ignore_auth: bool = False,
        **kwargs,
    ) -> requests.Response:
        """发送 HTTP 请求"""
        if not ignore_auth:
            if not self._ensure_token_valid():
                raise Exception("Token 无效")
        url = f"{host}{path}"
        req_headers = dict(self._session.headers)
        if headers:
            req_headers.update(headers)
        
        if ignore_auth and "Authorization" in req_headers:
            del req_headers["Authorization"]

        def _is_rate_limited_resp(resp_obj: requests.Response) -> bool:
            try:
                data = resp_obj.json()
            except Exception as parse_exc:
                logger.debug("[Aliyun] 限流检查跳过非 JSON 响应: %s", parse_exc)
                return False
            code = str((data or {}).get("code") or "").strip()
            return code in ("TooManyRequests", "BlockException", "ParamFlowException")

        req_method = method.upper()
        req_kw: dict[str, Any] = dict(kwargs)
        if req_method == "GET":
            req_kw["params"] = body
        else:
            req_kw["json"] = body

        try:
            return self._request_with_retry(
                req_method,
                url,
                session=self._session,
                attempts=4,
                retry_on=(429, 503),
                jitter=(0.6, 1.4),
                throttle=True,
                should_retry_response=_is_rate_limited_resp,
                raise_on_retry_exhausted=False,
                headers=req_headers,
                timeout=30,
                **req_kw,
            )
        except Exception as e:
            logger.error("[Aliyun] HTTP 请求失败: %s", e)
            raise

    def _check_response(self, resp: requests.Response) -> Dict:
        """检查响应并返回数据"""
        try:
            data = resp.json()
        except Exception as exc:
            logger.warning("[Aliyun] 响应 JSON 解析失败: %s", exc)
            data = {"code": "ParseError", "message": resp.text[:200]}
        
        if resp.status_code not in [200, 201, 202]:
            code = data.get("code", "Unknown")
            message = data.get("message", self._get_error_message(code))
            logger.error(f"[Aliyun] API 错误: {code} - {message}")
        
        return data

    # ==================== 公共接口实现 ====================
    
    def init(self) -> Any:
        """初始化账户，验证 refresh_token 有效性"""
        if bool(getattr(self, "no_login", False)):
            return False
        if not self._refresh_token:
            logger.error("[Aliyun] 未配置 refresh_token")
            return False
        
        if self._do_refresh_token():
            self.is_active = True
            self.nickname = self._token.nick_name or f"阿里云盘用户{self.index}"
            return {
                "user_id": self._token.user_id,
                "user_name": self._token.user_name,
                "nickname": self.nickname,
                "default_drive_id": self._token.default_drive_id,
            }
        
        return False

    def get_account_info(self) -> Any:
        """获取账户信息"""
        return self.init()

    def _get_user_capacity_info(self) -> Dict[str, Any]:
        """获取阿里云盘容量信息"""
        resp = self._request("POST", "/adrive/v1/user/getUserCapacityInfo", body={})
        data = self._check_response(resp)
        if not isinstance(data, dict) or data.get("code"):
            return {}
        return data

    def get_account_config(self) -> Dict[str, Any]:
        """获取阿里云盘账户配置/容量信息"""
        nickname = ""
        username = ""
        capacity_info: Dict[str, Any] = {}

        try:
            if self._ensure_token_valid():
                if self._token:
                    nickname = self._token.nick_name or ""
                    username = self._token.user_name or self._token.user_id or ""
                capacity_info = self._get_user_capacity_info() or {}
        except Exception:
            capacity_info = {}

        if not nickname:
            nickname = self.nickname or f"阿里云盘用户{self.index}"
        self.nickname = nickname

        if not username:
            username = nickname

        drive_details = capacity_info.get("drive_capacity_details") if isinstance(capacity_info, dict) else None
        used_space = None
        total_space = None
        if isinstance(drive_details, dict):
            try:
                if drive_details.get("drive_used_size") is not None:
                    used_space = int(drive_details.get("drive_used_size") or 0)
            except Exception:
                used_space = None
            try:
                if drive_details.get("drive_total_size") is not None:
                    total_space = int(drive_details.get("drive_total_size") or 0)
            except Exception:
                total_space = None

        capacity_level = capacity_info.get("capacity_level_info") if isinstance(capacity_info, dict) else None
        member_type = capacity_level.get("capacity_type") if isinstance(capacity_level, dict) else ""
        member_status = capacity_info.get("user_capacity_limit_details") if isinstance(capacity_info, dict) else {}
        if not isinstance(member_status, dict):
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
                "account_info": self._token.to_dict() if self._token else None,
                "member_info": capacity_info or None,
            },
        }

    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        """获取分享令牌"""
        try:
            # 先获取分享信息
            share_info = self._get_share_info(pwd_id)
            if not share_info or share_info.get("code"):
                code = share_info.get("code", "Unknown") if share_info else "Unknown"
                return {
                    "status": 400,
                    "code": 1,
                    "message": self._get_error_message(code),
                }
            
            # 获取 share_token
            share_token = self._get_share_token(pwd_id, passcode)
            if not share_token or share_token.get("code"):
                code = share_token.get("code", "Unknown") if share_token else "Unknown"
                return {
                    "status": 400,
                    "code": 1,
                    "message": self._get_error_message(code),
                }
            
            return {
                "status": 200,
                "code": 0,
                "data": {
                    "stoken": share_token.get("share_token", ""),
                    "share_id": pwd_id,
                    "share_info": share_info,
                },
                "message": "success",
            }
        except Exception as e:
            logger.error(f"[Aliyun] 获取分享令牌失败: {e}")
            return {"status": 500, "code": 1, "message": str(e)}

    def _get_share_info(self, share_id: str) -> Dict:
        """获取分享信息（匿名）"""
        body = {"share_id": share_id}
        resp = self._request("POST", ADRIVE_V2_SHARE_LINK_GET_SHARE_BY_ANONYMOUS, body=body, ignore_auth=True)
        return self._check_response(resp)

    def _get_share_token(self, share_id: str, share_pwd: str = "") -> Dict:
        """获取分享 token"""
        body = {"share_id": share_id, "share_pwd": share_pwd}
        resp = self._request("POST", V2_SHARE_LINK_GET_SHARE_TOKEN, body=body, ignore_auth=True)
        return self._check_response(resp)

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
            parent_file_id = pdir_fid if pdir_fid and pdir_fid != "0" else "root"

            # 获取文件列表
            file_list = []
            marker = ""
            while True:
                body = {
                    "share_id": pwd_id,
                    "parent_file_id": parent_file_id,
                    "limit": 100,
                    "marker": marker,
                    "order_by": "name",
                    "order_direction": "ASC",
                }
                headers = {"x-share-token": stoken}
                
                resp = self._request("POST", ADRIVE_V2_FILE_LIST_BY_SHARE, body=body, headers=headers, ignore_auth=True)
                data = self._check_response(resp)

                if data.get("code"):
                    return {
                        "code": 1,
                        "message": self._get_error_message(data.get("code")),
                        "data": {"list": []},
                    }
                
                items = data.get("items", [])
                for item in items:
                    file_info = self._convert_share_item(item)
                    file_list.append(file_info)
                
                marker = data.get("next_marker", "")
                if not marker:
                    break
            
            # 获取面包屑路径
            full_path = []
            if fetch_share_full_path and parent_file_id != "root":
                full_path = self._get_share_path(pwd_id, stoken, parent_file_id)

            return {
                "code": 0,
                "message": "success",
                "data": {"list": file_list, "full_path": full_path},
                "metadata": {"_total": len(file_list)},
            }
        except Exception as e:
            logger.error(f"[Aliyun] 获取分享详情失败: {e}")
            return {"code": 1, "message": str(e), "data": {"list": []}}

    def _get_share_path(self, share_id: str, share_token: str, file_id: str) -> List[Dict]:
        """获取分享文件的路径（面包屑）"""
        if not file_id or file_id == "root":
            return []
        
        try:
            # 方法1: 先获取文件信息得到 drive_id，再调用 get_path API
            file_info = self._get_share_file_info(share_id, share_token, file_id)
            if file_info and file_info.get("drive_id"):
                drive_id = file_info.get("drive_id")
                body = {"drive_id": drive_id, "file_id": file_id}
                headers = {"x-share-token": share_token}
                
                resp = self._request("POST", ADRIVE_V1_FILE_GET_PATH, body=body, headers=headers, ignore_auth=True)
                data = self._check_response(resp)
                
                if not data.get("code"):
                    items = data.get("items", [])
                    path = []
                    for item in items:
                        if item.get("file_id") != "root":
                            path.append({
                                "fid": item.get("file_id", ""),
                                "file_name": item.get("name", ""),
                            })
                    return path
            
            # 方法2: 如果上述方法失败，使用 BFS 遍历
            return self._bfs_share_path(share_id, share_token, file_id)
        except Exception as e:
            logger.debug(f"[Aliyun] 获取分享路径失败: {e}")
            return []

    def _get_share_file_info(self, share_id: str, share_token: str, file_id: str) -> Optional[Dict]:
        """获取分享文件的详细信息"""
        try:
            body = {"share_id": share_id, "file_id": file_id}
            headers = {"x-share-token": share_token}
            
            resp = self._request("POST", ADRIVE_V2_FILE_GET_BY_SHARE, body=body, headers=headers, ignore_auth=True)
            data = self._check_response(resp)
            
            if not data.get("code"):
                return data
            return None
        except Exception as e:
            logger.debug(f"[Aliyun] 获取分享文件信息失败: {e}")
            return None

    def _bfs_share_path(self, share_id: str, share_token: str, target_file_id: str) -> List[Dict]:
        """通过 BFS 遍历获取分享文件的路径（备用方法）"""
        from collections import deque
        
        # 队列元素：(当前目录ID, 当前路径列表)
        queue = deque([("root", [])])
        visited = {"root"}
        
        while queue:
            current_id, current_path = queue.popleft()
            
            # 获取当前目录的文件列表
            body = {
                "share_id": share_id,
                "parent_file_id": current_id,
                "limit": 100,
                "order_by": "name",
                "order_direction": "ASC",
            }
            headers = {"x-share-token": share_token}
            
            try:
                resp = self._request("POST", ADRIVE_V2_FILE_LIST_BY_SHARE, body=body, headers=headers, ignore_auth=True)
                data = self._check_response(resp)
                
                if data.get("code"):
                    continue
                
                items = data.get("items", [])
                for item in items:
                    item_id = item.get("file_id", "")
                    item_name = item.get("name", "")
                    is_folder = item.get("type") == "folder"
                    
                    # 找到目标文件
                    if item_id == target_file_id:
                        return current_path + [{"fid": item_id, "file_name": item_name}]
                    
                    # 如果是文件夹且未访问过，加入队列继续搜索
                    if is_folder and item_id not in visited:
                        visited.add(item_id)
                        new_path = current_path + [{"fid": item_id, "file_name": item_name}]
                        queue.append((item_id, new_path))
            except Exception as e:
                logger.debug(f"[Aliyun] BFS 遍历分享目录失败: {e}")
                continue
        
        return []

    def _convert_share_item(self, item: Dict) -> Dict:
        """转换阿里云盘分享文件项为统一格式"""
        is_folder = item.get("type") == "folder"
        file_id = item.get("file_id", "")
        
        return {
            "fid": file_id,
            "file_name": item.get("name", ""),
            "file_type": 0 if is_folder else 1,
            "dir": is_folder,
            "size": item.get("size", 0),
            "updated_at": self._parse_time(item.get("updated_at", "")),
            "share_fid_token": file_id,
        }

    def _parse_time(self, time_str: str) -> int:
        """解析时间字符串为时间戳"""
        if not time_str:
            return 0
        try:
            # 格式: 2024-01-01T12:00:00.000Z
            from datetime import datetime
            dt = datetime.fromisoformat(time_str.replace("Z", "+00:00"))
            return int(dt.timestamp() * 1000)
        except Exception as exc:
            logger.debug("[Aliyun] 解析时间字符串失败 time_str=%r: %s", time_str, exc)
            return 0

    def _get_open_access_token(self) -> str:
        # M-11: OpenAPI 401 失效熔断冷却期内直接跳过，避免每次列目录/播放永久多打一次 401
        if self._open_api_disabled_until > 0 and time.monotonic() < self._open_api_disabled_until:
            return ""
        return str(
            (self.config or {}).get("open_access_token")
            or (self.config or {}).get("openapi_access_token")
            or ""
        ).strip()

    def _trip_openapi_auth_cooldown(self, err_code: str) -> None:
        low = str(err_code or "").lower()
        if any(tok in low for tok in ("401", "access", "token", "unauthorized", "invalid")):
            self._open_api_disabled_until = time.monotonic() + 1800.0
            logger.warning("[Aliyun] OpenAPI access_token 疑似过期（code=%s），已自动冷却 30 分钟回退客户端 v3/v2 接口", err_code)

    def _ls_dir_openapi(self, drive_id: str, parent_file_id: str, max_items: int = 0) -> Optional[Dict]:
        """v2.50.0 (M-10/M-11/M-12): 阿里云盘开放平台 `/adrive/v1.0/openFile/list`（独立纯净会话、500页 Fail-Closed、401 熔断）。"""
        open_token = self._get_open_access_token()
        if not open_token:
            return None
        auth_header = open_token if open_token.lower().startswith("bearer ") else f"Bearer {open_token}"
        headers = {
            "Authorization": auth_header,
            "Content-Type": "application/json",
        }
        file_list: List[Dict[str, Any]] = []
        seen_fids: set[str] = set()
        seen_markers: set[str] = set()
        marker = ""
        max_pages = 500
        truncated_by_cap = False
        for page_idx in range(1, max_pages + 1):
            if marker:
                seen_markers.add(marker)
            body = {
                "drive_id": drive_id,
                "parent_file_id": parent_file_id,
                "limit": 200,
                "marker": marker,
                "order_by": "name",
                "order_direction": "ASC",
            }
            try:
                resp = self._request_with_retry(
                    "POST",
                    f"{OPEN_HOST}/adrive/v1.0/openFile/list",
                    session=self._open_session,
                    headers=headers,
                    json=body,
                    timeout=(10, 25),
                )
                data = resp.json() if resp is not None else {}
            except Exception as exc:
                logger.warning("[Aliyun] openFile/list failed parent=%s err=%s, falling back to v3", parent_file_id, exc)
                return None if page_idx == 1 else {"code": 1, "message": f"阿里云盘 OpenAPI 列目录失败: {exc}", "data": {"list": []}}

            status_code = int(getattr(resp, "status_code", 200) or 200)
            if status_code >= 400 or (isinstance(data, dict) and data.get("code")):
                err_code = str((data or {}).get("code") or status_code)
                if status_code == 401 or "token" in err_code.lower():
                    self._trip_openapi_auth_cooldown(err_code)
                if page_idx == 1:
                    logger.warning(
                        "[Aliyun] openFile/list returned code=%s parent=%s, falling back to v3",
                        err_code,
                        parent_file_id,
                    )
                    return None
                return {
                    "code": 1,
                    "message": self._get_error_message(err_code),
                    "data": {"list": []},
                }

            if not isinstance(data, dict) or "items" not in data or not isinstance(data.get("items"), list):
                return {
                    "code": 1,
                    "protocol_drift": True,
                    "protocol_drift_reason": "missing_items",
                    "message": "protocol_drift: 阿里云盘 OpenAPI 列目录响应缺少 items 列表字段",
                    "data": {"list": []},
                }
            items = data["items"]
            added_in_page = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                file_info = self._convert_item(item)
                fid_key = str(file_info.get("fid") or "")
                if fid_key and fid_key in seen_fids:
                    continue
                if fid_key:
                    seen_fids.add(fid_key)
                file_list.append(file_info)
                added_in_page += 1
                if max_items > 0 and len(file_list) >= max_items:
                    file_list = file_list[:max_items]
                    break
            if max_items > 0 and len(file_list) >= max_items:
                break
            next_marker = str((data or {}).get("next_marker") or "")
            if not next_marker or next_marker in seen_markers or not items or added_in_page == 0:
                break
            if page_idx >= max_pages:
                truncated_by_cap = True
                break
            marker = next_marker
        # v2.50.0 (M-10): 跑满 500 页仍有 next_marker 时 Fail-Closed 拒交截断列表
        if truncated_by_cap and max_items <= 0:
            return {
                "code": 1,
                "truncated": True,
                "message": f"阿里云盘 OpenAPI 目录超过 {max_pages} 页上限（parent={parent_file_id}），拒绝返回不完整列表",
                "data": {"list": []},
            }
        return {
            "code": 0,
            "message": "success",
            "data": {"list": file_list},
            "metadata": {"_total": len(file_list), "_api": "openapi"},
        }

    def search_recent_files(self, updated_after_iso: str, *, limit: int = 50) -> Optional[Dict[str, Any]]:
        """v2.50.0 (B-05/M-11/M-12): 阿里云盘 OpenAPI `/adrive/v1.0/openFile/search` 按 `updated_at DESC` 增量快检。"""
        open_token = self._get_open_access_token()
        if not open_token:
            return None
        if not self._ensure_token_valid() or not self._token:
            return None
        drive_id = str(getattr(self._token, "default_drive_id", "") or "").strip()
        if not drive_id:
            return None
        since = str(updated_after_iso or "").strip()
        if not since:
            return None
        auth_header = open_token if open_token.lower().startswith("bearer ") else f"Bearer {open_token}"
        headers = {
            "Authorization": auth_header,
            "Content-Type": "application/json",
        }
        body = {
            "drive_id": drive_id,
            "limit": max(1, min(int(limit or 50), 100)),
            "query": f'type = "file" and updated_at > "{since}"',
            "order_by": "updated_at DESC",
        }
        try:
            resp = self._request_with_retry(
                "POST",
                f"{OPEN_HOST}/adrive/v1.0/openFile/search",
                session=self._open_session,
                headers=headers,
                json=body,
                timeout=(10, 20),
            )
            status_code = int(getattr(resp, "status_code", 200) or 200)
            data = resp.json() if resp is not None else {}
            if status_code == 401 or (isinstance(data, dict) and "token" in str(data.get("code") or "").lower()):
                self._trip_openapi_auth_cooldown(str((data or {}).get("code") or status_code))
                return None
        except Exception as exc:
            logger.debug("[Aliyun] openFile/search failed err=%s", exc)
            return None
        if getattr(resp, "status_code", 200) >= 400 or (isinstance(data, dict) and data.get("code")):
            return None
        items = [self._convert_item(it) for it in ((data or {}).get("items") or []) if isinstance(it, dict)]
        return {"ok": True, "items": items, "count": len(items)}

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        """列出用户网盘目录内容（v2.47.0：配置 open_access_token 时优先走 OpenAPI limit=200）"""
        if not self._ensure_token_valid():
            return {"code": 1, "message": "Token 无效", "data": {"list": []}}
        
        # 检查 token 和 drive_id 是否有效
        if not self._token:
            return {"code": 1, "message": "Token 未初始化", "data": {"list": []}}
        
        drive_id = self._token.default_drive_id
        if not drive_id:
            return {"code": 1, "message": "未获取到 drive_id，请检查账户配置", "data": {"list": []}}

        try:
            parent_file_id = str(pdir_fid) if pdir_fid and str(pdir_fid) != "0" else "root"

            if self._get_open_access_token():
                open_res = self._ls_dir_openapi(drive_id, parent_file_id, max_items=max_items)
                if open_res is not None:
                    return open_res
            
            file_list = []
            seen_fids: set[str] = set()
            seen_markers: set[str] = set()
            marker = ""
            max_pages = 1000
            for page_idx in range(1, max_pages + 1):
                if marker:
                    seen_markers.add(marker)
                body = {
                    "drive_id": drive_id,
                    "parent_file_id": parent_file_id,
                    "limit": 100,
                    "marker": marker,
                    "order_by": "name",
                    "order_direction": "ASC",
                }
                
                resp = self._request("POST", ADRIVE_V3_FILE_LIST, body=body)
                data = self._check_response(resp)
                
                if data.get("code"):
                    return {
                        "code": 1,
                        "message": self._get_error_message(data.get("code")),
                        "data": {"list": []},
                    }
                
                if not isinstance(data, dict) or "items" not in data or not isinstance(data.get("items"), list):
                    return {
                        "code": 1,
                        "protocol_drift": True,
                        "protocol_drift_reason": "missing_items",
                        "message": "protocol_drift: 阿里云盘 v3 列目录响应缺少 items 列表字段",
                        "data": {"list": []},
                    }
                items = data["items"]
                added_in_page = 0
                for item in items:
                    file_info = self._convert_item(item)
                    fid_key = str(file_info.get("fid") or "")
                    if fid_key and fid_key in seen_fids:
                        continue
                    if fid_key:
                        seen_fids.add(fid_key)
                    file_list.append(file_info)
                    added_in_page += 1
                    if max_items > 0 and len(file_list) >= max_items:
                        break
                
                # max_items 限量：达到上限后提前终止分页
                if max_items > 0 and len(file_list) >= max_items:
                    file_list = file_list[:max_items]
                    break

                next_marker = str(data.get("next_marker") or "")
                if not next_marker or next_marker in seen_markers or not items or added_in_page == 0:
                    break
                if page_idx >= max_pages:
                    return {
                        "code": 1,
                        "truncated": True,
                        "message": f"阿里云盘目录分页达到上限({max_pages}页)仍有余量，拒绝返回截断列表",
                        "data": {"list": []},
                    }
                marker = next_marker
            
            return {
                "code": 0,
                "message": "success",
                "data": {"list": file_list},
                "metadata": {"_total": len(file_list)},
            }
        except Exception as e:
            logger.error(f"[Aliyun] 列出目录失败: {e}")
            return {"code": 1, "message": str(e), "data": {"list": []}}

    def _convert_item(self, item: Dict) -> Dict:
        """转换阿里云盘文件项为统一格式"""
        is_folder = item.get("type") == "folder"
        file_id = item.get("file_id", "")
        
        return {
            "fid": file_id,
            "file_name": item.get("name", ""),
            "file_type": 0 if is_folder else 1,
            "dir": is_folder,
            "size": item.get("size", 0),
            "updated_at": self._parse_time(item.get("updated_at", "")),
            "share_fid_token": file_id,
        }

    def get_download_url_by_fid(self, file_id: str, user_agent: str = "") -> str:
        """v2.30.0: 获取阿里云盘文件直链（优先支持 OpenAPI token，回退客户端 /v2/file/get_download_url）。"""
        _ = user_agent
        if not self._ensure_token_valid() or not self._token:
            raise RuntimeError("阿里云盘 Token 无效或未初始化")
        drive_id = str(self._token.default_drive_id or "").strip()
        fid = str(file_id or "").strip()
        if not drive_id or not fid:
            raise RuntimeError("阿里云盘缺少 drive_id 或 file_id")

        # 若账号额外配置了开放平台 access_token（且未处于 401 熔断冷却期），优先走官方 open.alipan.com
        open_token = self._get_open_access_token()
        if open_token:
            try:
                open_resp = self._request_with_retry(
                    "POST",
                    f"{OPEN_HOST}/adrive/v1.0/openFile/getDownloadUrl",
                    session=self._open_session,
                    headers={
                        "Authorization": f"Bearer {open_token}" if not open_token.lower().startswith("bearer ") else open_token,
                        "Content-Type": "application/json",
                    },
                    json={"drive_id": drive_id, "file_id": fid, "expire_sec": 14400},
                    timeout=(10, 20),
                )
                if open_resp.status_code == 200:
                    odata = open_resp.json()
                    ourl = str((odata or {}).get("url") or "").strip()
                    if ourl:
                        return ourl
                elif open_resp.status_code == 401:
                    self._trip_openapi_auth_cooldown("401")
            except Exception as exc:
                logger.debug("[Aliyun] openFile/getDownloadUrl fallback to v2: %s", exc)

        resp = self._request(
            "POST",
            "/v2/file/get_download_url",
            body={"drive_id": drive_id, "file_id": fid, "expire_sec": 14400},
        )
        data = self._check_response(resp)
        if isinstance(data, dict) and data.get("code"):
            raise RuntimeError(self._get_error_message(data.get("code")))
        url = str((data or {}).get("url") or (data or {}).get("internal_url") or "").strip() if isinstance(data, dict) else ""
        if not url:
            raise RuntimeError(f"阿里云盘未返回有效直链（file_id={fid}）")
        return url

    def resolve_download_by_path(self, file_path: str, user_agent: str = "") -> Dict[str, Any]:
        """v2.30.0: 按网盘绝对路径定位阿里云盘文件并获取直链（供自研 /dl2/aliyun/ 302 通道调用）。"""
        if not self._ensure_token_valid() or not self._token:
            raise RuntimeError("阿里云盘 Token 无效或未初始化")
        normalized = re.sub(r"/{2,}", "/", f"/{str(file_path or '').strip()}").rstrip("/")
        if normalized in ("", "/"):
            raise RuntimeError("目标路径为根目录，非可播放文件")
        segments = [seg for seg in normalized.split("/") if seg]
        parent_id = "root"
        target_item: Optional[Dict[str, Any]] = None
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            listing = self.ls_dir(parent_id, max_items=0)
            if int((listing or {}).get("code", 1)) != 0:
                raise RuntimeError(str((listing or {}).get("message") or "阿里云盘列目录失败"))
            items = (((listing or {}).get("data") or {}).get("list") or [])
            matched = next((it for it in items if str(it.get("file_name") or "") == seg), None)
            if matched is None:
                raise RuntimeError(f"路径不存在：{normalized}")
            if not is_last:
                if not matched.get("dir"):
                    raise RuntimeError(f"路径段是文件非目录：{seg}")
                parent_id = str(matched.get("fid") or "root")
            else:
                if matched.get("dir"):
                    raise RuntimeError(f"目标路径为目录：{normalized}")
                target_item = matched
        if not target_item:
            raise RuntimeError(f"路径不存在：{normalized}")
        fid = str(target_item.get("fid") or "")
        url = self.get_download_url_by_fid(fid, user_agent=user_agent)
        return {"fid": fid, "url": url, "file_name": str(target_item.get("file_name") or "")}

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
        if not self._ensure_token_valid():
            return {"code": 1, "message": "Token 无效", "data": {}}
        
        # 检查 token 和 drive_id 是否有效
        if not self._token:
            return {"code": 1, "message": "Token 未初始化", "data": {}}
        
        try:
            to_parent_id = to_pdir_fid if to_pdir_fid and str(to_pdir_fid) != "0" else "root"
            to_drive_id = str(self._token.default_drive_id) if self._token.default_drive_id else ""
            before_items = self.snapshot_dest_dir_items(to_parent_id, max_items=1000) if file_names else {}
            
            # 验证 drive_id 格式
            if not to_drive_id:
                return {"code": 1, "message": "未获取到 drive_id，请检查账户配置", "data": {}}
            
            logger.debug(f"[Aliyun] save_file: to_drive_id={to_drive_id}, to_parent_id={to_parent_id}")
            
            # 批量转存
            requests_list = []
            for file_id in fid_token_list:
                requests_list.append({
                    "body": {
                        "file_id": file_id,
                        "share_id": pwd_id,
                        "to_parent_file_id": to_parent_id,
                        "to_drive_id": to_drive_id,
                        "auto_rename": True,
                    },
                    "headers": {"Content-Type": "application/json"},
                    "id": file_id,
                    "method": "POST",
                    "url": "/file/copy",
                })
            
            headers = {"x-share-token": stoken}
            body = {"requests": requests_list, "resource": "file"}
            
            resp = self._request("POST", ADRIVE_V2_BATCH, body=body, headers=headers)
            data = self._check_response(resp)
            
            if data.get("code"):
                return {
                    "code": 1,
                    "message": self._get_error_message(data.get("code")),
                    "data": {},
                }
            
            # 提取转存后的文件 ID
            saved_fids = []
            responses = data.get("responses", [])
            for resp_item in responses:
                if resp_item.get("status") in [200, 201, 202]:
                    body = resp_item.get("body", {})
                    saved_fids.append(body.get("file_id", ""))
                else:
                    saved_fids.append("")

            if file_names:
                matched_count = sum(1 for fid in saved_fids if str(fid or "").strip())
                if len(saved_fids) != len(file_names) or matched_count < len(file_names):
                    aligned = self.align_saved_fids_from_dir(
                        to_parent_id,
                        file_names,
                        before_items=before_items,
                        max_items=1000,
                        timeout_seconds=20,
                        interval_seconds=1,
                        accept_partial_best=True,
                    )
                    if sum(1 for fid in aligned if str(fid or "").strip()) >= matched_count:
                        saved_fids = aligned
            
            return {
                "code": 0,
                "message": "success",
                "data": {
                    "task_id": f"aliyun_sync_{pwd_id}",
                    "save_as_top_fids": saved_fids,
                    "_sync": True,
                },
            }
        except Exception as e:
            logger.error(f"[Aliyun] 转存失败: {e}")
            return {"code": 1, "message": str(e), "data": {}}

    def query_task(self, task_id: str) -> Dict:
        """查询任务状态（阿里云盘转存是同步操作）"""
        return {
            "status": 200,
            "code": 0,
            "data": {"status": 2, "task_title": "转存文件"},
            "message": "success",
        }

    def mkdir(self, dir_path: str) -> Dict:
        """创建目录"""
        if not self._ensure_token_valid():
            return {"code": 1, "message": "Token 无效"}
        
        try:
            # 解析路径，逐级创建
            parts = [p for p in dir_path.strip("/").split("/") if p]
            if not parts:
                return {"code": 1, "message": "目录路径无效"}
            
            parent_id = "root"
            drive_id = self._token.default_drive_id
            created_id = None
            created_name = None
            
            for name in parts:
                # 检查目录是否存在
                existing = self._find_by_name(drive_id, parent_id, name, "folder")
                if existing:
                    parent_id = existing.get("file_id")
                    created_id = parent_id
                    created_name = name
                    continue
                
                # 创建目录
                body = {
                    "drive_id": drive_id,
                    "parent_file_id": parent_id,
                    "name": name,
                    "type": "folder",
                    "check_name_mode": "refuse",
                }
                
                resp = self._request("POST", V2_FILE_CREATE, body=body)
                data = self._check_response(resp)
                
                if data.get("code") == "AlreadyExist.File":
                    # 目录已存在，查找它
                    existing = self._find_by_name(drive_id, parent_id, name, "folder")
                    if existing:
                        parent_id = existing.get("file_id")
                        created_id = parent_id
                        created_name = name
                        continue
                
                if data.get("code"):
                    return {
                        "code": 1,
                        "message": self._get_error_message(data.get("code")),
                    }
                
                parent_id = data.get("file_id", parent_id)
                created_id = parent_id
                created_name = name
            
            return {
                "code": 0,
                "message": "success",
                "data": {"fid": created_id, "file_name": created_name},
            }
        except Exception as e:
            logger.error(f"[Aliyun] 创建目录失败: {e}")
            return {"code": 1, "message": str(e)}

    def _find_by_name(self, drive_id: str, parent_id: str, name: str, file_type: str = None) -> Optional[Dict]:
        """在指定目录下查找文件/文件夹"""
        try:
            body = {
                "drive_id": drive_id,
                "parent_file_id": parent_id,
                "limit": 100,
            }
            resp = self._request("POST", V2_FILE_LIST, body=body)
            data = self._check_response(resp)
            
            for item in data.get("items", []):
                if item.get("name") == name:
                    if file_type is None or item.get("type") == file_type:
                        return item
            return None
        except Exception as exc:
            logger.warning("[Aliyun] 查找目录项失败 parent_id=%s name=%s: %s", parent_id, name, exc)
            return None

    def rename(self, fid: str, file_name: str) -> Dict:
        """重命名文件"""
        if not self._ensure_token_valid():
            return {"code": 1, "message": "Token 无效"}
        
        try:
            body = {
                "drive_id": self._token.default_drive_id,
                "file_id": fid,
                "name": file_name,
                "check_name_mode": "refuse",
            }
            
            resp = self._request("POST", V3_FILE_UPDATE, body=body)
            data = self._check_response(resp)
            
            if data.get("code"):
                return {
                    "code": 1,
                    "message": self._get_error_message(data.get("code")),
                }
            
            return {"code": 0, "message": "success"}
        except Exception as e:
            logger.error(f"[Aliyun] 重命名失败: {e}")
            return {"code": 1, "message": str(e)}

    def delete(self, filelist: List[str]) -> Dict:
        """删除文件"""
        if not self._ensure_token_valid():
            return {"code": 1, "message": "Token 无效"}
        
        try:
            drive_id = self._token.default_drive_id
            
            # 批量删除（移到回收站）
            requests_list = []
            for file_id in filelist:
                requests_list.append({
                    "body": {
                        "drive_id": drive_id,
                        "file_id": file_id,
                    },
                    "headers": {"Content-Type": "application/json"},
                    "id": file_id,
                    "method": "POST",
                    "url": "/recyclebin/trash",
                })
            
            body = {"requests": requests_list, "resource": "file"}
            resp = self._request("POST", ADRIVE_V2_BATCH, body=body)
            data = self._check_response(resp)
            
            if data.get("code"):
                return {
                    "code": 1,
                    "message": self._get_error_message(data.get("code")),
                }
            # v2.41.4: 对齐 move_files 校验 ADRIVE_V2_BATCH 逐条 responses 状态码，杜绝删失败返回 code=0 假成功
            responses = data.get("responses")
            if isinstance(responses, list) and responses:
                for item in responses:
                    if not isinstance(item, dict):
                        continue
                    status = int(item.get("status") or 0)
                    if status < 200 or status >= 300:
                        item_body = item.get("body") if isinstance(item.get("body"), dict) else {}
                        err_code = item_body.get("code") or f"HTTP {status}"
                        err_msg = item_body.get("message") or self._get_error_message(str(err_code))
                        return {"code": 1, "message": f"删除失败: {err_msg}", "data": data}
            
            return {"code": 0, "message": "success"}
        except Exception as e:
            logger.error(f"[Aliyun] 删除失败: {e}")
            return {"code": 1, "message": str(e)}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        """D-43: 阿里云盘真实批量移动文件（ADRIVE_V2_BATCH -> /file/move）。"""
        cleaned_fids = [str(fid).strip() for fid in (fids or []) if str(fid).strip()]
        if not cleaned_fids:
            return {"code": 1, "message": "缺少待移动文件 fid"}
        target_fid = str(to_pdir_fid or "").strip()
        if not target_fid:
            return {"code": 1, "message": "目标目录 ID 不能为空"}
        if target_fid == "0":
            target_fid = "root"
        if not self._ensure_token_valid():
            return {"code": 1, "message": "Token 无效"}

        try:
            drive_id = str(self._token.default_drive_id)
            requests_list = [
                {
                    "body": {
                        "drive_id": drive_id,
                        "file_id": fid,
                        "to_parent_file_id": target_fid,
                        "auto_rename": False,
                    },
                    "headers": {"Content-Type": "application/json"},
                    "id": fid,
                    "method": "POST",
                    "url": "/file/move",
                }
                for fid in cleaned_fids
            ]
            body = {"requests": requests_list, "resource": "file"}
            resp = self._request("POST", ADRIVE_V2_BATCH, body=body)
            data = self._check_response(resp)
            if data.get("code"):
                return {
                    "code": 1,
                    "message": self._get_error_message(data.get("code")),
                    "data": data,
                }
            responses = data.get("responses")
            if isinstance(responses, list) and responses:
                for item in responses:
                    if not isinstance(item, dict):
                        continue
                    status = int(item.get("status") or 0)
                    if status < 200 or status >= 300:
                        item_body = item.get("body") if isinstance(item.get("body"), dict) else {}
                        err_code = item_body.get("code") or f"HTTP {status}"
                        err_msg = item_body.get("message") or self._get_error_message(str(err_code))
                        return {"code": 1, "message": f"移动失败: {err_msg}", "data": data}
            return {"code": 0, "message": "success", "data": data}
        except Exception as e:
            logger.error(f"[Aliyun] 移动失败: {e}")
            return {"code": 1, "message": str(e)}

    def get_file_path(self, file_id: str) -> List[Dict]:
        """根据文件 ID 获取路径信息（面包屑导航）"""
        if not self._ensure_token_valid():
            return []
        
        if not file_id or file_id == "0" or file_id == "root":
            return []
        
        try:
            drive_id = str(self._token.default_drive_id) if self._token else ""
            if not drive_id:
                return []
            
            body = {"drive_id": drive_id, "file_id": str(file_id)}
            resp = self._request("POST", ADRIVE_V1_FILE_GET_PATH, body=body)
            data = self._check_response(resp)
            
            items = data.get("items", [])
            path = []
            for item in items:
                item_id = item.get("file_id", "")
                # 排除 root 目录
                if item_id and item_id != "root":
                    path.append({
                        "fid": item_id,
                        "name": item.get("name", ""),
                    })
            path.reverse()
            return path
        except Exception as e:
            logger.debug(f"[Aliyun] 获取文件路径失败: {e}")
            return []

    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        """根据路径获取文件 ID"""
        if not self._ensure_token_valid():
            return []
        
        results = []
        drive_id = self._token.default_drive_id
        
        for path in file_paths:
            if not path or path == "/":
                results.append({"file_path": "/", "fid": "root"})
                continue
            
            parts = [p for p in path.strip("/").split("/") if p]
            parent_id = "root"
            found = True
            
            for name in parts:
                item = self._find_by_name(drive_id, parent_id, name)
                if item:
                    parent_id = item.get("file_id")
                else:
                    found = False
                    break
            
            if found:
                results.append({"file_path": path, "fid": parent_id})
        
        return results

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """解析阿里云盘分享链接"""
        pwd_id = None
        passcode = ""
        pdir_fid = "root"
        paths = []

        # 格式: https://www.alipan.com/s/xxxxx 或 https://www.aliyundrive.com/s/xxxxx
        match_s = re.search(r"/s/([a-zA-Z0-9]+)", url)
        if match_s:
            pwd_id = match_s.group(1)
        
        # 提取提取码
        match_pwd = re.search(r"(?:pwd|password|提取码)[=:：]?\s*([a-zA-Z0-9]{4})", url)
        if match_pwd:
            passcode = match_pwd.group(1)

        # 提取子目录 ID
        if "#/list/share/" in url:
            raw_fid = url.split("#/list/share/")[-1]
            match_fid = re.match(r"(\w+)", raw_fid)
            if match_fid:
                pdir_fid = match_fid.group(1)

        return pwd_id, passcode, pdir_fid, paths

    # ==================== 二维码登录相关 ====================
    
    @staticmethod
    def generate_qrcode() -> Dict:
        """生成二维码登录信息"""
        try:
            from urllib.parse import quote
            
            # 获取二维码
            params = {
                "appName": "aliyun_drive",
                "fromSite": "52",
                "appEntrance": "web",
                "_csrf_token": "undefined",
                "umidToken": "undefined",
                "isMobile": "false",
                "lang": "zh_CN",
                "returnUrl": "",
                "hsiz": "1d3d3f3d3f3f",
                "bizParams": "",
                "navlanguage": "zh-CN",
                "navPlatform": "MacIntel",
            }
            
            url = f"{PASSPORT_HOST}{NEWLOGIN_QRCODE_GENERATE_DO}"
            resp = requests.get(url, params=params, timeout=30)
            data = resp.json()
            
            content = data.get("content", {})
            qr_data = content.get("data", {})
            
            # codeContent 是二维码的内容（一个 URL），使用本地离线 SVG 编码器渲染为 Data URI
            code_content = qr_data.get("codeContent", "")
            qr_image = ""
            if code_content:
                from app.utils.qrcode_svg import render_qrcode_data_uri

                qr_image = render_qrcode_data_uri(code_content)

            return {
                "success": True,
                "data": {
                    "t": qr_data.get("t", ""),
                    "ck": qr_data.get("ck", ""),
                    "codeContent": code_content,
                    "qrCodeImage": qr_image,
                    "qrCodeUrl": qr_image,
                },
            }
        except Exception as e:
            logger.error(f"[Aliyun] 生成二维码失败: {e}")
            return {"success": False, "message": str(e)}

    @staticmethod
    def query_qrcode_status(t: str, ck: str) -> Dict:
        """查询二维码扫描状态"""
        try:
            # 注意：query 接口需要使用 POST 方法，并且参数在 data 中
            params = {
                "appName": "aliyun_drive",
                "fromSite": "52",
                "appEntrance": "web",
                "_csrf_token": "undefined",
                "umidToken": "undefined",
                "isMobile": "false",
                "lang": "zh_CN",
                "returnUrl": "",
                "hsiz": "1d3d3f3d3f3f",
                "navlanguage": "zh-CN",
                "navPlatform": "MacIntel",
            }
            
            # POST 请求，t 和 ck 放在 data 中
            data = {
                "t": t,
                "ck": ck,
            }
            
            url = f"{PASSPORT_HOST}{NEWLOGIN_QRCODE_QUERY_DO}"
            resp = requests.post(url, params=params, data=data, timeout=30)
            result = resp.json()
            
            content = result.get("content", {})
            qr_data = content.get("data", {})
            
            qrCodeStatus = qr_data.get("qrCodeStatus", "")
            
            response = {
                "success": True,
                "data": {
                    "status": qrCodeStatus,
                    "message": {
                        "NEW": "等待扫码",
                        "SCANED": "已扫码，等待确认",
                        "CONFIRMED": "已确认",
                        "EXPIRED": "二维码已过期",
                        "CANCELED": "已取消",
                    }.get(qrCodeStatus, qrCodeStatus),
                },
            }
            
            # 如果已确认，获取 refresh_token
            if qrCodeStatus == "CONFIRMED":
                biz_ext = qr_data.get("bizExt", "")
                if biz_ext:
                    import base64
                    try:
                        # bizExt 是 base64 编码的，解码后是 gb18030 编码的 JSON
                        biz_data = json.loads(base64.b64decode(biz_ext).decode("gb18030"))
                        pds_login_result = biz_data.get("pds_login_result", {})
                        response["data"]["refresh_token"] = pds_login_result.get("refreshToken", "")
                        response["data"]["access_token"] = pds_login_result.get("accessToken", "")
                        response["data"]["user_name"] = pds_login_result.get("userName", "")
                        response["data"]["nick_name"] = pds_login_result.get("nickName", "")
                    except Exception as e:
                        logger.error(f"[Aliyun] 解析登录结果失败: {e}")
            
            return response
        except Exception as e:
            logger.error(f"[Aliyun] 查询二维码状态失败: {e}")
            return {"success": False, "message": str(e)}


# 设置全局配置保存函数的工厂方法
def set_config_saver(config_path: str):
    """设置配置保存函数"""
    global _global_config_saver
    if callable(config_path):
        _global_config_saver = config_path
    else:
        _global_config_saver = _config_saver_factory(config_path)
