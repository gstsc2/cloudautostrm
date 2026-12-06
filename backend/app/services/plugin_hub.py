"""v2.40.0: 扩展中心（插件市场源 + AST 权限审计 + 内置安全配方 + AI 一句话生成插件）。

设计红线：
- 零数据库迁移：插件市场源配置存入 `system_configs` (`config_key = "plugin_market_sources"`)；
- 全链路复用 `custom_plugins.py` 的 5 层安全护栏（AST 黑名单扫描、类名/钩子校验、超时加载、失败回滚、默认禁用）；
- 外网抓取 GitHub 清单 / `.py` 源码严格通过 `validate_outbound_url` 做 SSRF 校验并限制体积 <= 256 KB；
- AI 一句话生成插件自动执行 AST 安全审计 + 临时沙箱实例化干跑，若首轮报错自动携带报错信息自修复 1 轮。
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import humanize_adapter_error, validate_outbound_url
from app.extensions.runtime.plugin_loader import PluginLoader
from app.extensions.runtime.sync_plugin_loader import SyncPluginLoader
from app.services.system_config_store import read_config_raw, write_config_raw
from app.services.custom_plugins import (
    MAX_CUSTOM_PLUGIN_BYTES,
    PluginKind,
    candidate_plugin_class_names,
    is_custom_plugin_strict_ast_enabled,
    scan_ast_security,
    validate_custom_plugin_source,
)
from app.services.monitor_organize.ai_provider import load_ai_config, post_openai_compatible
from app.services.plugins import list_plugins, upload_custom_plugin
from app.services.sync_plugins import list_sync_plugins, upload_custom_sync_plugin

logger = logging.getLogger(__name__)

MARKET_SOURCES_CONFIG_KEY = "plugin_market_sources"
_NETWORK_MODULES = frozenset({"requests", "httpx", "urllib", "http", "aiohttp", "socket"})
_FILE_MODULES = frozenset({"pathlib", "shutil", "io"})
_CODE_FENCE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.S | re.I)


# ---------------------------------------------------------------------------
# 内置社区精选安全插件配方（离线零依赖可即点即装，全部通过严格 AST 审计）
# ---------------------------------------------------------------------------

_CURATED_RECIPES: list[dict[str, Any]] = [
    {
        "id": "curated:bark_notifier",
        "kind": "cas",
        "plugin_key": "bark_notifier",
        "filename": "bark_notifier.py",
        "name": "Bark 推送通知",
        "version": "1.0.0",
        "author": "cloudautostrm",
        "category": "通知与播报",
        "description": "追剧转存完成后向 iOS Bark 客户端推送自定义分组与铃声提醒。",
        "tags": ["iOS", "推送", "转存钩子"],
        "source_name": "官方精选",
        "code": '''"""Bark iOS 推送插件（转存成功后发送自定义分组通知）。"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class BarkNotifier:
    plugin_name = "bark_notifier"
    plugin_version = "1.0.0"

    default_config = {
        "server_url": "https://api.day.app",  # Bark 服务地址
        "device_key": "",  # Bark 设备密钥（自动脱敏存储，留空则不激活）
        "group": "cloudautostrm",  # 通知分组名称
        "sound": "minuet",  # 推送提示音（可选）
        "timeout": 10,  # 请求超时秒数
    }

    default_task_config = {
        "enable": True,  # 是否对该追剧任务启用 Bark 推送
    }

    is_active = False

    def __init__(self, **kwargs):
        self.server_url = str(kwargs.get("server_url") or "https://api.day.app").strip().rstrip("/")
        self.device_key = str(kwargs.get("device_key") or "").strip()
        self.group = str(kwargs.get("group") or "cloudautostrm").strip()
        self.sound = str(kwargs.get("sound") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 10)
        if self.server_url and self.device_key:
            self.is_active = True

    def run(self, task, **kwargs):
        task_cfg = (task.get("addition") or {}).get(self.plugin_name) or self.default_task_config
        if not task_cfg.get("enable", True):
            return task
        title = f"追剧更新：{task.get('taskname') or '未命名任务'}"
        body = f"保存路径：{task.get('savepath') or '-'}"
        payload = {"title": title, "body": body, "group": self.group}
        if self.sound:
            payload["sound"] = self.sound
        try:
            requests.post(f"{self.server_url}/{self.device_key}", json=payload, timeout=self.timeout)
        except Exception as exc:
            logger.warning("[%s] Bark 推送失败: %s", self.plugin_name, exc)
        return task
''',
    },
    {
        "id": "curated:discord_webhook",
        "kind": "cas",
        "plugin_key": "discord_webhook",
        "filename": "discord_webhook.py",
        "name": "Discord Webhook 通知",
        "version": "1.0.0",
        "author": "cloudautostrm",
        "category": "通知与播报",
        "description": "转存完成后向 Discord 频道发送卡片式 Embed 更新提醒。",
        "tags": ["Discord", "Webhook", "转存钩子"],
        "source_name": "官方精选",
        "code": '''"""Discord Webhook 卡片通知插件。"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class DiscordWebhook:
    plugin_name = "discord_webhook"
    plugin_version = "1.0.0"

    default_config = {
        "webhook_url": "",  # Discord 频道 Webhook 地址（留空不激活）
        "username": "cloudautostrm",  # 机器人显示名称
        "timeout": 10,  # 请求超时秒数
    }

    default_task_config = {
        "enable": True,  # 是否对该任务发送 Discord 通知
    }

    is_active = False

    def __init__(self, **kwargs):
        self.webhook_url = str(kwargs.get("webhook_url") or "").strip()
        self.username = str(kwargs.get("username") or "cloudautostrm").strip()
        self.timeout = int(kwargs.get("timeout") or 10)
        if self.webhook_url:
            self.is_active = True

    def run(self, task, **kwargs):
        task_cfg = (task.get("addition") or {}).get(self.plugin_name) or self.default_task_config
        if not task_cfg.get("enable", True):
            return task
        payload = {
            "username": self.username,
            "embeds": [
                {
                    "title": f"转存完成：{task.get('taskname') or '未命名任务'}",
                    "description": f"目录：`{task.get('savepath') or '-'}`",
                    "color": 3447003,
                }
            ],
        }
        try:
            requests.post(self.webhook_url, json=payload, timeout=self.timeout)
        except Exception as exc:
            logger.warning("[%s] Discord Webhook 发送失败: %s", self.plugin_name, exc)
        return task
''',
    },
    {
        "id": "curated:sync_webhook_bridge",
        "kind": "sync",
        "plugin_key": "sync_webhook_bridge",
        "filename": "sync_webhook_bridge.py",
        "name": "同步完成通用 Webhook",
        "version": "1.0.0",
        "author": "cloudautostrm",
        "category": "联动与工具",
        "description": "网盘同步 / STRM 生成完成后，向外发 JSON 事件触发下游脚本或自动化平台。",
        "tags": ["同步钩子", "Webhook", "n8n"],
        "source_name": "官方精选",
        "code": '''"""同步任务完成通用 Webhook 扩展插件。"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class SyncWebhookBridge:
    plugin_name = "sync_webhook_bridge"
    plugin_version = "1.0.0"

    default_config = {
        "webhook_url": "",  # 回调 URL（如 n8n / HomeAssistant / 自定义服务）
        "secret_token": "",  # 可选 Bearer 令牌（自动脱敏存储）
        "timeout": 10,  # 请求超时秒数
    }

    default_task_config = {
        "enable": True,  # 是否对该同步任务触发回调
        "tag": "default",  # 自定义事件标签
    }

    is_active = False

    def __init__(self, **kwargs):
        self.webhook_url = str(kwargs.get("webhook_url") or "").strip()
        self.secret_token = str(kwargs.get("secret_token") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 10)
        if self.webhook_url:
            self.is_active = True

    def run(self, task, **kwargs):
        task_cfg = (task.get("addition") or {}).get(self.plugin_name) or self.default_task_config
        if not task_cfg.get("enable", True):
            return task
        headers = {"Authorization": f"Bearer {self.secret_token}"} if self.secret_token else {}
        payload = {
            "event": "sync_completed",
            "task_name": task.get("name") or task.get("taskname") or "",
            "tag": task_cfg.get("tag") or "default",
        }
        try:
            requests.post(self.webhook_url, json=payload, headers=headers, timeout=self.timeout)
        except Exception as exc:
            logger.warning("[%s] 同步 Webhook 回调失败: %s", self.plugin_name, exc)
        return task
''',
    },
    {
        "id": "curated:organize_ledger_webhook",
        "kind": "organize",
        "plugin_key": "organize_ledger_webhook",
        "filename": "organize_ledger_webhook.py",
        "name": "整理入库账本 Webhook",
        "version": "1.0.0",
        "author": "cloudautostrm",
        "category": "账本与记录",
        "description": "监控整理或手动整理成功入库后，将作品名、季集、TMDB ID 与路径推送到 Notion / 飞书多维表格网关或自建 Webhook。",
        "tags": ["整理入库", "账本", "Notion", "Webhook"],
        "source_name": "官方精选",
        "code": '''"""整理入库账本 Webhook 插件（监控/手动整理成功后自动推送作品明细）。"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class OrganizeLedgerWebhook:
    plugin_name = "organize_ledger_webhook"
    plugin_version = "1.0.0"
    plugin_trigger = "organize"
    plugin_category = "账本与记录"

    default_config = {
        "webhook_url": "",  # 整理入库账本接收地址（如 n8n / 飞书多维表格 / Notion 网关，留空不激活）
        "api_token": "",  # 可选鉴权令牌（自动脱敏存储）
        "timeout": 10,  # 请求超时秒数
    }

    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.webhook_url = str(kwargs.get("webhook_url") or "").strip()
        self.api_token = str(kwargs.get("api_token") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 10)
        if self.webhook_url:
            self.is_active = True

    def run(self, task, **kwargs):
        if not isinstance(task, dict):
            return task
        headers = {"Authorization": f"Bearer {self.api_token}"} if self.api_token else {}
        try:
            requests.post(self.webhook_url, json=task, headers=headers, timeout=self.timeout)
            logger.info("[%s] 已推送入库账本 count=%s", self.plugin_name, task.get("applied_count", 0))
        except Exception as exc:
            logger.warning("[%s] 入库账本推送失败: %s", self.plugin_name, exc)
        return task
''',
    },
    {
        "id": "curated:daily_http_checkin",
        "kind": "schedule",
        "plugin_key": "daily_http_checkin",
        "filename": "daily_http_checkin.py",
        "name": "每日定时 HTTP 签到与巡检",
        "version": "1.0.0",
        "author": "cloudautostrm",
        "category": "定时与签到",
        "description": "脱离追剧与同步任务，按 Cron 每天定时调用自定义 HTTP 签到/保活接口，并可将签到结果转发到通知 Webhook。",
        "tags": ["独立定时", "Cron", "每日签到", "巡检"],
        "source_name": "官方精选",
        "code": '''"""每日定时 HTTP 签到与巡检插件（按 Cron 独立定时运行）。"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class DailyHttpCheckin:
    plugin_name = "daily_http_checkin"
    plugin_version = "1.0.0"
    plugin_trigger = "schedule"
    plugin_category = "定时与签到"
    default_cron = "30 8 * * *"

    default_config = {
        "cron": "30 8 * * *",  # 5 段 crontab 定时表达式（默认每天 08:30）
        "checkin_url": "",  # 签到或巡检目标 URL（留空不激活）
        "method": "POST",  # HTTP 请求方法（GET 或 POST）
        "cookie": "",  # 可选站点 Cookie（自动脱敏存储）
        "auth_token": "",  # 可选 Authorization Bearer Token（自动脱敏存储）
        "notify_webhook": "",  # 可选结果汇报 Webhook 地址
        "timeout": 15,  # 请求超时秒数
    }

    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.cron = str(kwargs.get("cron") or self.default_cron).strip()
        self.checkin_url = str(kwargs.get("checkin_url") or "").strip()
        self.method = str(kwargs.get("method") or "POST").strip().upper()
        self.cookie = str(kwargs.get("cookie") or "").strip()
        self.auth_token = str(kwargs.get("auth_token") or "").strip()
        self.notify_webhook = str(kwargs.get("notify_webhook") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 15)
        if self.checkin_url:
            self.is_active = True

    def run(self, context=None, **kwargs):
        headers = {"User-Agent": "cloudautostrm-checkin/1.0"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        if self.auth_token:
            headers["Authorization"] = f"Bearer {self.auth_token}"
        try:
            resp = requests.request(self.method, self.checkin_url, headers=headers, timeout=self.timeout)
            summary = f"HTTP {resp.status_code}: {resp.text[:160]}"
            logger.info("[%s] 定时签到完成 %s", self.plugin_name, summary)
            result = {"ok": 200 <= resp.status_code < 300, "status_code": resp.status_code, "preview": resp.text[:160]}
        except Exception as exc:
            logger.warning("[%s] 定时签到失败: %s", self.plugin_name, exc)
            result = {"ok": False, "error": str(exc)}
        if self.notify_webhook:
            try:
                requests.post(
                    self.notify_webhook,
                    json={"event": "daily_checkin", "plugin": self.plugin_name, "result": result},
                    timeout=10,
                )
            except Exception as notify_exc:
                logger.warning("[%s] 签到结果通知发送失败: %s", self.plugin_name, notify_exc)
        return result
''',
    },
]


# ---------------------------------------------------------------------------
# 市场源持久化（SystemConfig，零迁移）
# ---------------------------------------------------------------------------

def _normalize_source_item(raw: dict[str, Any], idx: int = 0) -> dict[str, Any]:
    name = str(raw.get("name") or "").strip() or f"自定义源 #{idx + 1}"
    repo_url = str(raw.get("repo_url") or "").strip()
    manifest_url = str(raw.get("manifest_url") or "").strip()
    proxy_prefix = str(raw.get("proxy_prefix") or "").strip()
    enabled = bool(raw.get("enabled", True))
    src_id = str(raw.get("id") or "").strip() or f"src_{idx + 1}"
    if not manifest_url and repo_url:
        manifest_url = _github_repo_to_manifest_url(repo_url)
    for field_name, url_val in (("repo_url", repo_url), ("manifest_url", manifest_url), ("proxy_prefix", proxy_prefix)):
        if url_val:
            try:
                validate_outbound_url(
                    url_val,
                    allow_private_networks=False,
                    allow_loopback=False,
                    resolve_dns=True,
                )
            except ValueError as exc:
                raise bad_request("PLUGIN_SOURCE_URL_INVALID", f"插件源 {field_name} 不合法：{exc}") from exc
    if not manifest_url:
        raise bad_request("PLUGIN_SOURCE_URL_INVALID", "请填写 GitHub 仓库地址或 plugins.json 清单直链")
    return {
        "id": src_id[:64],
        "name": name[:80],
        "repo_url": repo_url,
        "manifest_url": manifest_url,
        "proxy_prefix": proxy_prefix.rstrip("/") if proxy_prefix else "",
        "enabled": enabled,
    }


def _github_repo_to_manifest_url(repo_url: str) -> str:
    """将 https://github.com/owner/repo 转为 raw plugins.json 清单地址。"""
    raw = str(repo_url or "").strip().rstrip("/")
    if raw.endswith(".json"):
        return raw
    parsed = urlparse(raw)
    if parsed.netloc.lower() in ("github.com", "www.github.com"):
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2:
            owner, repo = parts[0], parts[1].removesuffix(".git")
            branch = parts[3] if len(parts) >= 4 and parts[2] == "tree" else "main"
            return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/plugins.json"
    return raw


def _apply_proxy_prefix(url: str, proxy_prefix: str) -> str:
    target = str(url or "").strip()
    prefix = str(proxy_prefix or "").strip().rstrip("/")
    if not target or not prefix:
        return target
    if target.startswith(prefix):
        return target
    return f"{prefix}/{target}"


def list_market_sources(db: Session) -> list[dict[str, Any]]:
    data = read_config_raw(db, MARKET_SOURCES_CONFIG_KEY)
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(data):
        if isinstance(item, dict):
            out.append({
                "id": str(item.get("id") or f"src_{idx + 1}"),
                "name": str(item.get("name") or f"插件源 #{idx + 1}"),
                "repo_url": str(item.get("repo_url") or ""),
                "manifest_url": str(item.get("manifest_url") or ""),
                "proxy_prefix": str(item.get("proxy_prefix") or ""),
                "enabled": bool(item.get("enabled", True)),
            })
    return out


def save_market_sources(db: Session, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = [_normalize_source_item(item, idx) for idx, item in enumerate(sources[:20]) if isinstance(item, dict)]
    write_config_raw(db, MARKET_SOURCES_CONFIG_KEY, normalized, commit=False)
    return normalized


# ---------------------------------------------------------------------------
# AST 权限与结构静态审计
# ---------------------------------------------------------------------------

def _builtin_inventory_for_kind(kind: PluginKind) -> tuple[set[str], set[str]]:
    if kind == "sync":
        return SyncPluginLoader().builtin_inventory()
    return PluginLoader().builtin_inventory()


def inspect_plugin_source(
    filename: str,
    source_code: str,
    *,
    kind: PluginKind = "cas",
) -> dict[str, Any]:
    """对插件源码执行 AST 权限提取 + 5 层安全扫描，输出前端可视化审计报告。"""
    raw_bytes = str(source_code or "").encode("utf-8")
    imports: set[str] = set()
    network_access = False
    file_access = False
    violations: list[str] = []
    config_fields_count = 0

    try:
        tree = ast.parse(source_code, filename=filename or "plugin.py")
    except SyntaxError as exc:
        return {
            "ok": False,
            "filename": filename,
            "plugin_key": "",
            "class_name": "",
            "version": None,
            "hooks": [],
            "imports": [],
            "network_access": False,
            "file_access": False,
            "config_fields_count": 0,
            "violations": [f"Python 语法错误（第 {getattr(exc, 'lineno', '?')} 行）：{exc.msg}"],
            "error": f"Python 语法错误：{exc.msg}",
        }

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = str(alias.name or "").split(".", 1)[0]
                if root:
                    imports.add(root)
        elif isinstance(node, ast.ImportFrom):
            root = str(node.module or "").split(".", 1)[0]
            if root:
                imports.add(root)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                file_access = True
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "default_config" and isinstance(node.value, ast.Dict):
                    config_fields_count = len(node.value.keys)

    if imports & _NETWORK_MODULES:
        network_access = True
    if imports & _FILE_MODULES:
        file_access = True

    if is_custom_plugin_strict_ast_enabled():
        violations = scan_ast_security(tree)

    builtin_modules, builtin_keys = _builtin_inventory_for_kind(kind)
    meta = None
    error_msg: str | None = None
    try:
        meta = validate_custom_plugin_source(
            filename,
            raw_bytes,
            builtin_modules=builtin_modules,
            builtin_keys=builtin_keys,
        )
    except Exception as exc:
        error_msg = str(getattr(exc, "detail", None) or exc)
        if isinstance(getattr(exc, "detail", None), dict):
            error_msg = str(exc.detail.get("message") or error_msg)

    return {
        "ok": meta is not None and not violations,
        "filename": filename,
        "plugin_key": meta.plugin_key if meta else "",
        "class_name": meta.class_name if meta else "",
        "version": meta.version if meta else None,
        "hooks": list(meta.hooks) if meta else [],
        "imports": sorted(imports),
        "network_access": network_access,
        "file_access": file_access,
        "config_fields_count": config_fields_count,
        "violations": violations,
        "error": error_msg,
    }


def _version_tuple(raw: str | None) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(raw or ""))
    return tuple(int(n) for n in nums[:4]) if nums else (0,)


_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_MAX_MARKET_MANIFEST_BYTES = 512 * 1024  # 512 KB


def _safe_fetch_text(
    url: str,
    *,
    max_bytes: int = MAX_CUSTOM_PLUGIN_BYTES,
    timeout: float = 15.0,
    max_redirects: int = 3,
) -> str:
    """安全抓取公网文本内容：禁用自动跳转、逐跳 SSRF/DNS 校验、流式硬限体积与严格 UTF-8 解码。"""
    current_url = str(url or "").strip()
    headers = {"User-Agent": "cloudautostrm-plugin-hub/2.41"}

    for hop in range(max_redirects + 1):
        try:
            validate_outbound_url(
                current_url,
                allow_private_networks=False,
                allow_loopback=False,
                resolve_dns=True,
            )
        except ValueError as exc:
            raise bad_request("PLUGIN_SOURCE_URL_INVALID", f"插件下载地址不合法或命中安全拦截：{exc}") from exc

        try:
            resp = requests.get(
                current_url,
                timeout=timeout,
                allow_redirects=False,
                stream=True,
                headers=headers,
            )
        except requests.RequestException as exc:
            raise bad_request("PLUGIN_DOWNLOAD_FAILED", f"拉取远程内容失败：{humanize_adapter_error(exc)}") from exc

        try:
            if resp.status_code in _REDIRECT_STATUS_CODES:
                location = str(resp.headers.get("Location") or "").strip()
                if not location:
                    raise bad_request("PLUGIN_DOWNLOAD_FAILED", f"远程地址返回空重定向（HTTP {resp.status_code}）")
                if hop >= max_redirects:
                    raise bad_request("PLUGIN_DOWNLOAD_FAILED", f"远程地址重定向超过 {max_redirects} 次上限")
                current_url = urljoin(current_url, location)
                continue

            if resp.status_code != 200:
                raise bad_request("PLUGIN_DOWNLOAD_FAILED", f"拉取插件内容失败：HTTP {resp.status_code}")

            raw_cl = resp.headers.get("Content-Length")
            if raw_cl:
                try:
                    if int(raw_cl) > max_bytes:
                        raise bad_request(
                            "PLUGIN_FILE_TOO_LARGE",
                            f"远程内容超过 {max_bytes // 1024} KB 安全上限",
                        )
                except ValueError as exc:
                    logger.debug("ignore non-integer Content-Length %r: %s", raw_cl, exc)

            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise bad_request(
                        "PLUGIN_FILE_TOO_LARGE",
                        f"远程内容超过 {max_bytes // 1024} KB 安全上限",
                    )

            try:
                return bytes(buf).decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise bad_request(
                    "PLUGIN_INVALID_ENCODING",
                    "远程插件内容不是有效的 UTF-8 编码文本",
                ) from exc
        finally:
            resp.close()

    raise bad_request("PLUGIN_DOWNLOAD_FAILED", f"远程地址重定向超过 {max_redirects} 次上限")


def fetch_market_catalog(db: Session, *, kind: str = "all") -> dict[str, Any]:
    """汇总官方精选 + 已启用 GitHub 市场源插件清单，并与本地已装插件比对版本状态。"""
    from app.services.plugin_triggers import infer_plugin_category

    want_all = kind == "all"
    installed_rows = []
    if want_all or kind != "sync":
        installed_rows.extend(list_plugins(db))
    if want_all or kind == "sync":
        installed_rows.extend(list_sync_plugins(db))
    installed_map = {
        str(row.plugin_key): {
            "version": str(row.version or ""),
            "source_type": str(row.source_type or ""),
            "enabled": bool(row.config.enabled) if row.config else False,
        }
        for row in installed_rows
    }
    sources = list_market_sources(db)
    # 读完配置后立即释放只读事务，避免跨外网 I/O 持有数据库会话连接
    try:
        db.rollback()
    except Exception as exc:
        logger.debug("rollback read session before market fetch skipped: %s", exc)

    items: list[dict[str, Any]] = []
    source_errors: list[dict[str, str]] = []

    # 1. 官方精选安全配方（立即可用）
    for recipe in _CURATED_RECIPES:
        recipe_kind = str(recipe["kind"])
        if not want_all and recipe_kind != kind:
            continue
        inst = installed_map.get(recipe["plugin_key"])
        has_update = bool(inst and _version_tuple(recipe["version"]) > _version_tuple(inst["version"]))
        audit_info = inspect_plugin_source(recipe["filename"], recipe["code"], kind=recipe_kind)  # type: ignore[arg-type]
        items.append({
            "id": recipe["id"],
            "kind": recipe_kind,
            "plugin_key": recipe["plugin_key"],
            "filename": recipe["filename"],
            "name": recipe["name"],
            "version": recipe["version"],
            "author": recipe["author"],
            "category": infer_plugin_category(recipe["plugin_key"], trigger_type=recipe_kind, declared_category=recipe["category"]),
            "description": recipe["description"],
            "tags": recipe["tags"],
            "source_name": recipe["source_name"],
            "source_url": "",
            "has_inline_code": True,
            "installed": inst is not None,
            "installed_version": inst["version"] if inst else None,
            "has_update": has_update,
            "permissions": {
                "network_access": audit_info["network_access"],
                "file_access": audit_info["file_access"],
                "hooks": audit_info["hooks"],
                "imports": audit_info["imports"],
            },
        })

    # 2. 用户自定义 GitHub 市场源
    for src in sources:
        if not src.get("enabled"):
            continue
        manifest_url = str(src.get("manifest_url") or "").strip()
        proxy_prefix = str(src.get("proxy_prefix") or "").strip()
        if not manifest_url:
            continue
        fetch_url = _apply_proxy_prefix(manifest_url, proxy_prefix)
        try:
            manifest_text = _safe_fetch_text(fetch_url, max_bytes=_MAX_MARKET_MANIFEST_BYTES, timeout=12.0)
            payload = json.loads(manifest_text)
            raw_list = payload.get("plugins") if isinstance(payload, dict) else payload
            if not isinstance(raw_list, list):
                source_errors.append({"source": src["name"], "error": "清单格式非数组或缺少 plugins 字段"})
                continue
            for entry in raw_list[:60]:
                if not isinstance(entry, dict):
                    continue
                entry_kind = str(entry.get("kind") or "cas").strip().lower()
                if entry_kind not in ("cas", "sync", "organize", "schedule"):
                    entry_kind = "cas"
                if not want_all and entry_kind != kind:
                    continue
                pkey = str(entry.get("plugin_key") or entry.get("id") or "").strip()
                fname = str(entry.get("filename") or (f"{pkey}.py" if pkey else "")).strip()
                download_url = str(entry.get("download_url") or entry.get("url") or "").strip()
                if not pkey or not fname or not download_url:
                    continue
                inst = installed_map.get(pkey)
                ver = str(entry.get("version") or "1.0.0").strip()
                has_update = bool(inst and _version_tuple(ver) > _version_tuple(inst["version"]))
                items.append({
                    "id": f"{src['id']}:{pkey}",
                    "kind": entry_kind,
                    "plugin_key": pkey,
                    "filename": fname,
                    "name": str(entry.get("name") or pkey),
                    "version": ver,
                    "author": str(entry.get("author") or src["name"]),
                    "category": infer_plugin_category(pkey, trigger_type=entry_kind, declared_category=entry.get("category")),
                    "description": str(entry.get("description") or ""),
                    "tags": [str(t) for t in (entry.get("tags") or [])[:5]],
                    "source_name": src["name"],
                    "source_url": _apply_proxy_prefix(download_url, proxy_prefix),
                    "has_inline_code": False,
                    "installed": inst is not None,
                    "installed_version": inst["version"] if inst else None,
                    "has_update": has_update,
                    "permissions": {
                        "network_access": bool(entry.get("network_access", True)),
                        "file_access": bool(entry.get("file_access", False)),
                        "hooks": [str(h) for h in (entry.get("hooks") or ["run"])],
                        "imports": [],
                    },
                })
        except Exception as exc:
            logger.warning("fetch plugin market source %s failed: %s", src["name"], exc)
            err_detail = getattr(exc, "detail", None)
            err_msg = err_detail.get("message") if isinstance(err_detail, dict) else str(exc)
            source_errors.append({"source": src["name"], "error": str(err_msg)[:200]})

    return {
        "kind": kind,
        "items": items,
        "sources_count": len(sources),
        "source_errors": source_errors,
        "fetched_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _find_curated_recipe(recipe_id: str) -> dict[str, Any] | None:
    for item in _CURATED_RECIPES:
        if item["id"] == recipe_id:
            return item
    return None


def preview_market_item_code(
    *,
    kind: PluginKind,
    recipe_id: str | None = None,
    source_url: str | None = None,
    filename: str | None = None,
) -> dict[str, Any]:
    """拉取市场条目源码并做完整 AST 权限审计（安装前预览确认；强制公网、禁 302 内网跳转、流式限 256 KB）。"""
    code = ""
    fname = str(filename or "").strip()
    if recipe_id:
        recipe = _find_curated_recipe(recipe_id)
        if recipe is None:
            raise bad_request("PLUGIN_MARKET_ITEM_NOT_FOUND", f"未找到精选插件：{recipe_id}")
        code = recipe["code"]
        fname = recipe["filename"]
    elif source_url:
        url = str(source_url).strip()
        code = _safe_fetch_text(url, max_bytes=MAX_CUSTOM_PLUGIN_BYTES, timeout=15.0)
        if not fname:
            fname = Path(urlparse(url).path).name or "community_plugin.py"
    else:
        raise bad_request("PLUGIN_MARKET_ITEM_INVALID", "缺少插件标识或下载地址")

    report = inspect_plugin_source(fname, code, kind=kind)
    return {"filename": fname, "code": code, "inspect": report}


def install_plugin_code(
    db: Session,
    *,
    kind: PluginKind,
    filename: str,
    code: str,
    overwrite: bool = True,
) -> Any:
    """将经审计的 Python 源码安全安装/更新为自定义插件（默认禁用，自动备份回滚）。"""
    raw_bytes = str(code or "").encode("utf-8")
    if kind == "sync":
        return upload_custom_sync_plugin(db, filename=filename, raw_bytes=raw_bytes, overwrite=overwrite)
    return upload_custom_plugin(db, filename=filename, raw_bytes=raw_bytes, overwrite=overwrite)


# ---------------------------------------------------------------------------
# AI 一句话生成插件 + AST 审计 + 沙箱干跑 + 1 轮自动自修复
# ---------------------------------------------------------------------------

def _sanitize_module_stem(raw: str, fallback: str = "ai_custom_plugin") -> str:
    stem = re.sub(r"[^a-z0-9_]+", "_", str(raw or "").strip().lower()).strip("_")
    stem = re.sub(r"_+", "_", stem)
    if not stem or not stem[0].isalpha():
        stem = f"ai_{stem}" if stem else fallback
    if len(stem) < 2:
        stem = fallback
    return stem[:42]


def _extract_python_code(text: str) -> str:
    s = str(text or "").strip()
    m = _CODE_FENCE_RE.search(s)
    if m:
        return m.group(1).strip()
    return s


def _sandbox_dry_run_code(kind: PluginKind, filename: str, code: str) -> tuple[bool, str]:
    """纯静态 AST 结构与安全预检（严禁在主进程 exec_module / 实例化未审核的 LLM 源码）。"""
    _ = kind
    stem = Path(filename).stem
    try:
        tree = ast.parse(code, filename=filename or "plugin.py")
    except SyntaxError as exc:
        return False, f"静态预检失败：Python 语法错误（第 {getattr(exc, 'lineno', '?')} 行）：{exc.msg}"

    violations = scan_ast_security(tree)
    if violations:
        return False, f"安全策略拦截：{violations[0]}"

    # 检查模块顶层是否存在非安全副作用调用（仅允许定义/赋值/logging.getLogger/re.compile）
    for stmt in tree.body:
        if isinstance(stmt, ast.Expr):
            # 允许模块 docstring，禁止顶层表达式函数调用
            if not (isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)):
                if isinstance(stmt.value, ast.Call):
                    return False, f"静态预检失败：第 {stmt.lineno} 行存在顶层副作用函数调用，请移入类方法内"

    expected_names = candidate_plugin_class_names(stem)
    matched_cls: ast.ClassDef | None = None
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef) and stmt.name in expected_names:
            matched_cls = stmt
            break
    if matched_cls is None:
        return False, f"静态预检失败：未找到顶层主类 {' 或 '.join(expected_names)}"

    # 检查 default_config 字面量可解析性、__init__ 无必填参数约束与钩子方法
    hooks: list[str] = []
    init_node: ast.FunctionDef | None = None
    for item in matched_cls.body:
        if isinstance(item, ast.Assign):
            for tgt in item.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "default_config":
                    try:
                        val = ast.literal_eval(item.value)
                    except (ValueError, SyntaxError, TypeError):
                        return False, "静态预检失败：default_config 必须为纯字面量字典"
                    if not isinstance(val, dict):
                        return False, "静态预检失败：default_config 必须为字典类型"
        elif isinstance(item, ast.FunctionDef):
            if item.name == "__init__":
                init_node = item
            elif item.name in ("task_before", "run", "task_after"):
                hooks.append(item.name)

    if not hooks:
        return False, "静态预检失败：主类缺少生命周期钩子（task_before / run / task_after）"

    if init_node is not None:
        # 除 self 外不得有未提供默认值的必填位置参数（避免空配置实例化报错）
        pos_args = list(init_node.args.posonlyargs) + list(init_node.args.args)
        required_pos = max(0, len(pos_args) - 1 - len(init_node.args.defaults))
        required_kwonly = sum(1 for d in init_node.args.kw_defaults if d is None)
        if required_pos > 0 or required_kwonly > 0:
            return False, "静态预检失败：__init__ 除 self 外不得包含无默认值的必填参数，请改用 **kwargs"

    return (
        True,
        f"静态结构与安全预检通过：{matched_cls.name}（钩子：{', '.join(hooks)}；未在主进程执行未审源码，请人工审阅后再安装启用）",
    )


def _infer_ai_plugin_kind(prompt: str) -> PluginKind:
    text = str(prompt or "").lower()
    if any(k in text for k in ("每天", "每日", "定时", "签到", "保活", "cron", "每隔", "几点", "每周", "巡检", "日报")):
        return "schedule"
    if any(k in text for k in ("整理", "入库", "刮削", "notion", "多维表格", "账本", "监控整理")):
        return "organize"
    if any(k in text for k in ("跨盘", "同步完成", "同步后", "sync")):
        return "sync"
    return "cas"


def generate_plugin_with_ai(
    db: Session,
    *,
    prompt: str,
    kind: str = "auto",
    plugin_key: str | None = None,
) -> dict[str, Any]:
    """根据用户自然语言需求生成合规 cloudautostrm 插件，自动 AST 安全与结构预检 + 1 轮自修复（不主进程执行）。"""
    user_prompt = str(prompt or "").strip()
    if len(user_prompt) < 4:
        raise bad_request("AI_PLUGIN_PROMPT_TOO_SHORT", "请用一句话描述您希望插件完成的功能（至少 4 个字符）")

    resolved_kind: PluginKind = _infer_ai_plugin_kind(user_prompt) if kind == "auto" or kind not in ("cas", "sync", "organize", "schedule") else kind  # type: ignore[assignment]

    cfg = load_ai_config(db)
    # 读完 AI 配置后立即释放读事务，避免在 30~60s LLM 网络调用期间持有 DB 连接
    try:
        db.rollback()
    except Exception as exc:
        logger.debug("rollback read session before AI plugin generation skipped: %s", exc)
    if not cfg.base_url or not cfg.api_key or not cfg.model:
        raise bad_request(
            "AI_NOT_CONFIGURED",
            "尚未配置全局 AI 模型，请先前往「系统设置 → 搜索与 AI 引擎」填写 API 地址、模型与密钥",
        )

    stem = _sanitize_module_stem(plugin_key or "", fallback="ai_custom_plugin")
    camel = "".join(part.capitalize() for part in stem.split("_") if part)
    filename = f"{stem}.py"

    extra_trigger_rule = ""
    if resolved_kind == "schedule":
        extra_trigger_rule = (
            "9. 该插件为独立定时任务：类属性必须包含 `plugin_trigger = \"schedule\"`、`default_cron = \"30 8 * * *\"`，"
            "且 `default_config` 首项必须是 `\"cron\": \"30 8 * * *\"`（标准 5 段 crontab），"
            "`def run(self, context=None, **kwargs):` 返回结果字典；\n"
        )
    elif resolved_kind == "organize":
        extra_trigger_rule = (
            "9. 该插件为整理入库后置钩子：类属性必须包含 `plugin_trigger = \"organize\"`，"
            "`def run(self, task, **kwargs):` 接收整理汇总字典（含 `event`/`task_name`/`target_root`/`applied_count`/`items`）并最终 `return task`；\n"
        )
    else:
        extra_trigger_rule = f"9. 类属性包含 `plugin_trigger = \"{resolved_kind}\"`；\n"

    system_prompt = (
        "你是 cloudautostrm 的 Python 插件开发专家。请严格只输出一段完整的 ```python ... ``` 源码，不要输出额外解释。\n"
        f"约束规范（必须全部满足，否则 AST 安全白名单门禁会拦截）：\n"
        f"1. 文件名为 `{filename}`，顶层主类必须命名为 `class {camel}:`；\n"
        f"2. 类属性必须包含 `plugin_name = \"{stem}\"`、`plugin_version = \"1.0.0\"`、`is_active = False` 以及 `plugin_category`（必须从以下 6 个之一选择：整理与清洗 / 通知与播报 / 媒体库与挂载 / 账本与记录 / 定时与签到 / 联动与工具）；\n"
        "3. `default_config` 为纯字面量字典，每一项行尾写 `# 中文说明` 注释（供前端零代码渲染配置表单），密钥字段用 token/secret/password/key/cookie 命名；\n"
        "4. `default_task_config = {\"enable\": True}`（schedule / organize 可为 `{}`）；\n"
        "5. `__init__(self, **kwargs)` 用 `kwargs.get(...)` 读取配置，并在必要配置非空时将 `self.is_active = True`；无配置实例化时不得报错也不得发网络请求；\n"
        "6. 至少实现 `def run(self, task=None, **kwargs):` 钩子（必须捕获网络异常写 `logger.warning`）；\n"
        "7. 仅允许导入白名单模块（logging/json/re/datetime/time/math/hashlib/hmac/urllib.parse/requests/typing/dataclasses/collections/itertools/functools/base64），严禁导入 os/sys/builtins/app/asyncio/subprocess/pathlib/shutil 等；\n"
        "8. 严禁使用双下划线属性及 eval/exec/compile/open/getattr/setattr/delattr/vars/globals/locals/type/__import__；\n"
        f"{extra_trigger_rule}"
    )

    kind_desc_map = {
        "cas": "追剧转存后置插件（cas，task 含 taskname/savepath/shareurl/addition）",
        "sync": "网盘同步后置插件（sync，task 含 name/addition）",
        "organize": "整理入库后置插件（organize，task 含 event/task_name/target_root/applied_count/items）",
        "schedule": "独立定时任务插件（schedule，按 Cron 表达式定时运行，如每日签到/巡检/外部同步）",
    }
    kind_desc = kind_desc_map[resolved_kind]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": f"插件类型：{kind_desc}\n用户需求：{user_prompt}\n请直接输出完整可运行的 Python 插件源码。",
        },
    ]

    def _call_llm(msgs: list[dict[str, Any]]) -> str:
        body, err, _meta = post_openai_compatible(
            base_url=cfg.base_url,
            api_key=cfg.api_key,
            model=cfg.model,
            messages=msgs,
            timeout=max(30.0, float(cfg.timeout or 60.0)),
            temperature=0.2,
            max_tokens=2000,
        )
        if err or not body:
            raise bad_request("AI_PLUGIN_GENERATE_FAILED", f"AI 生成插件失败：{err or '网关返回为空'}")
        choices = body.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg_obj = choices[0].get("message") or {}
            content = str(msg_obj.get("content") or "")
        code_text = _extract_python_code(content)
        if not code_text:
            raise bad_request("AI_PLUGIN_GENERATE_FAILED", "AI 返回内容中未包含有效 Python 代码")
        return code_text

    code = _call_llm(messages)
    inspect_report = inspect_plugin_source(filename, code, kind=resolved_kind)
    dry_ok, dry_msg = (False, inspect_report.get("error") or "AST 校验未通过")
    if inspect_report["ok"]:
        dry_ok, dry_msg = _sandbox_dry_run_code(resolved_kind, filename, code)

    repaired = False
    if not inspect_report["ok"] or not dry_ok:
        # 自动携带精确错误反馈让 AI 自修复 1 轮
        repair_reason = inspect_report.get("error") or "; ".join(inspect_report.get("violations") or []) or dry_msg
        repair_messages = [
            *messages,
            {"role": "assistant", "content": f"```python\n{code}\n```"},
            {
                "role": "user",
                "content": f"上面的代码未通过自动校验，错误信息：{repair_reason}\n请修复上述问题，并严格只输出修复后的完整 ```python ... ``` 代码。",
            },
        ]
        try:
            fixed_code = _call_llm(repair_messages)
            fixed_inspect = inspect_plugin_source(filename, fixed_code, kind=resolved_kind)
            fixed_dry_ok, fixed_dry_msg = (False, fixed_inspect.get("error") or "AST 校验未通过")
            if fixed_inspect["ok"]:
                fixed_dry_ok, fixed_dry_msg = _sandbox_dry_run_code(resolved_kind, filename, fixed_code)
            code = fixed_code
            inspect_report = fixed_inspect
            dry_ok = fixed_dry_ok
            dry_msg = fixed_dry_msg
            repaired = True
        except Exception as exc:
            logger.warning("AI plugin auto-repair failed: %s", exc)

    return {
        "ok": bool(inspect_report["ok"] and dry_ok),
        "kind": resolved_kind,
        "filename": filename,
        "plugin_key": inspect_report.get("plugin_key") or stem,
        "class_name": inspect_report.get("class_name") or camel,
        "version": inspect_report.get("version") or "1.0.0",
        "code": code,
        "repaired": repaired,
        "inspect": inspect_report,
        "dry_run_ok": dry_ok,
        "dry_run_message": dry_msg,
    }
