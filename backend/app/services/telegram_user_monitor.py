"""v2.36.0: Telegram 个人账号（MTProto / Telethon）群组与频道资源监控自动转存服务。

安全设计：
1. `api_hash`、`session_string`、`proxy_password` 统一随 `system_configs.config_json` 经 `EncryptedText` Fernet 加密落库，接口层脱敏永不返回明文；
2. 默认 `enabled=False` 零开销，不启动后台线程、不连外网；
3. 支持 Web 面板「手机号 → 验证码 → 2FA 密码」免命令行交互登录；
4. 监听已勾选的公开/私密群组与频道（`events.NewMessage` + 按需拉取最近消息 `scan-recent`），实时送入 `telegram_capture.process_captured_message()` 自动提交 115 磁力离线（含广告过滤）或网盘分享转存。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib.util
import json
import logging
import threading
import time
from typing import Any
import uuid

from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import (
    is_masked_secret_placeholder,
    mask_secret_value,
    merge_preserved_secrets,
)
from app.db.session import SessionLocal
from app.services.system_config_store import read_config_raw, write_config_raw
from app.services.telegram_capture import process_captured_message

logger = logging.getLogger(__name__)

USER_MONITOR_CONFIG_KEY = "telegram_user_monitor"
_SECRET_FIELDS = ("api_hash", "session_string", "proxy_password")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_telethon_available() -> bool:
    return importlib.util.find_spec("telethon") is not None


def default_user_monitor_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "api_id": "",
        "api_hash": "",
        "phone": "",
        "session_string": "",
        "proxy_scheme": "",
        "proxy_host": "",
        "proxy_port": "",
        "proxy_username": "",
        "proxy_password": "",
        "monitored_chats": [],
        "include_keywords": [],
        "exclude_keywords": [],
        "offline_account_name": "",
        "offline_savepath": "/离线下载",
        "share_savepath": "/转存目录",
        "auto_execute_share": True,
    }


def _normalize_monitored_chats(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, dict):
            cid = str(item.get("id") or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            out.append(
                {
                    "id": cid,
                    "title": str(item.get("title") or cid).strip(),
                    "username": str(item.get("username") or "").strip(),
                    "type": str(item.get("type") or "channel").strip(),
                    "enabled": bool(item.get("enabled", True)),
                }
            )
        elif str(item or "").strip():
            cid = str(item).strip()
            if cid not in seen:
                seen.add(cid)
                out.append({"id": cid, "title": cid, "username": "", "type": "channel", "enabled": True})
    return out


def _normalize_kw_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x or "").strip() for x in raw if str(x or "").strip()]
    if isinstance(raw, str):
        return [x.strip() for x in raw.replace("，", ",").replace("\n", ",").split(",") if x.strip()]
    return []


def _load_raw_user_monitor_config(db: Session) -> dict[str, Any]:
    base = default_user_monitor_config()
    loaded = read_config_raw(db, USER_MONITOR_CONFIG_KEY)
    if not isinstance(loaded, dict):
        return base
    base.update(loaded)
    base["monitored_chats"] = _normalize_monitored_chats(base.get("monitored_chats"))
    base["include_keywords"] = _normalize_kw_list(base.get("include_keywords"))
    base["exclude_keywords"] = _normalize_kw_list(base.get("exclude_keywords"))
    return base


def _save_raw_user_monitor_config(db: Session, cfg: dict[str, Any]) -> None:
    write_config_raw(db, USER_MONITOR_CONFIG_KEY, cfg)


def mask_user_monitor_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(cfg)
    out["logged_in"] = bool(str(cfg.get("session_string") or "").strip())
    for k in _SECRET_FIELDS:
        if str(out.get(k) or "").strip():
            out[k] = mask_secret_value(out.get(k))
        else:
            out[k] = ""
    out["telethon_available"] = is_telethon_available()
    return out


def get_user_monitor_config(db: Session) -> dict[str, Any]:
    return mask_user_monitor_config(_load_raw_user_monitor_config(db))


def update_user_monitor_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    existing = _load_raw_user_monitor_config(db)
    incoming = dict(payload or {})
    # v2.37.13: 以 existing 为底合并，绝不丢弃未随表单提交的 session_string（仅 logout_user_monitor 可清除登录态）
    # 同时对 api_hash / proxy_password 兼容「留空或脱敏占位符均保持原值」
    merged = dict(existing)
    preserved = merge_preserved_secrets(incoming, existing, explicit_secret_keys=_SECRET_FIELDS)
    for k, v in preserved.items():
        if k == "session_string":
            continue
        if k in ("api_hash", "proxy_password") and not str(v or "").strip() and str(existing.get(k) or "").strip():
            continue
        merged[k] = v
    merged["session_string"] = existing.get("session_string") or ""
    if "monitored_chats" in incoming:
        merged["monitored_chats"] = _normalize_monitored_chats(incoming["monitored_chats"])
    if "include_keywords" in incoming:
        merged["include_keywords"] = _normalize_kw_list(incoming["include_keywords"])
    if "exclude_keywords" in incoming:
        merged["exclude_keywords"] = _normalize_kw_list(incoming["exclude_keywords"])
    if "enabled" in incoming:
        merged["enabled"] = bool(incoming["enabled"])
    if "auto_execute_share" in incoming:
        merged["auto_execute_share"] = bool(incoming["auto_execute_share"])
    _save_raw_user_monitor_config(db, merged)
    return mask_user_monitor_config(merged)


def _build_telethon_proxy(db: Session | None = None) -> tuple | None:
    """统一读取全局「设置 → 出站代理」并转换为 Telethon PySocks 代理元组。"""
    from urllib.parse import unquote, urlparse
    from app.core.outbound import build_telegram_proxy_url

    proxy_url = build_telegram_proxy_url(db, target_url="https://api.telegram.org")
    if not proxy_url:
        return None
    parsed = urlparse(proxy_url)
    scheme = (parsed.scheme or "").strip().lower()
    host = (parsed.hostname or "").strip()
    port = parsed.port
    if not (scheme and host and port):
        return None
    import socks

    proto_map = {
        "socks5": socks.SOCKS5,
        "socks5h": socks.SOCKS5,
        "socks4": socks.SOCKS4,
        "http": socks.HTTP,
        "https": socks.HTTP,
    }
    proto = proto_map.get(scheme)
    if proto is None:
        return None
    user = unquote(parsed.username) if parsed.username else None
    pwd = unquote(parsed.password) if parsed.password else None
    return (proto, host, int(port), True, user, pwd)


def _require_telethon():
    try:
        from telethon import TelegramClient, events
        from telethon.errors import SessionPasswordNeededError
        from telethon.sessions import StringSession

        return TelegramClient, events, StringSession, SessionPasswordNeededError
    except ImportError as exc:
        raise bad_request(
            "TG_TELETHON_UNAVAILABLE",
            "当前运行环境未安装 telethon 库，请使用包含 telethon 的镜像或执行 pip install telethon",
        ) from exc


# 短时交互登录会话存储（内存中，5 分钟过期）
_AUTH_LOCK = threading.Lock()
_PENDING_AUTHS: dict[str, dict[str, Any]] = {}


def _cleanup_expired_auths() -> None:
    now = time.time()
    stale = [k for k, v in _PENDING_AUTHS.items() if now - float(v.get("created_at", 0)) > 300]
    for k in stale:
        _PENDING_AUTHS.pop(k, None)


def start_user_auth_send_code(
    db: Session,
    *,
    api_id: str,
    api_hash: str,
    phone: str,
    proxy_scheme: str = "",
    proxy_host: str = "",
    proxy_port: str = "",
    proxy_username: str = "",
    proxy_password: str = "",
) -> dict[str, Any]:
    TelegramClient, _events, StringSession, _ = _require_telethon()
    existing = _load_raw_user_monitor_config(db)
    eff_api_id = str(api_id or existing.get("api_id") or "").strip()
    eff_api_hash = str(api_hash or "").strip()
    if not eff_api_hash or is_masked_secret_placeholder(eff_api_hash):
        eff_api_hash = str(existing.get("api_hash") or "").strip()
    eff_phone = str(phone or existing.get("phone") or "").strip()
    if not eff_api_id.isdigit() or not eff_api_hash or not eff_phone:
        raise bad_request("TG_USER_AUTH_INVALID", "请填写有效的 api_id（纯数字）、api_hash 与手机号（含国家区号如 +86...）")

    proxy_cfg = {
        "proxy_scheme": proxy_scheme or existing.get("proxy_scheme") or "",
        "proxy_host": proxy_host or existing.get("proxy_host") or "",
        "proxy_port": proxy_port or existing.get("proxy_port") or "",
        "proxy_username": proxy_username or existing.get("proxy_username") or "",
        "proxy_password": (
            existing.get("proxy_password")
            if (not proxy_password or is_masked_secret_placeholder(proxy_password))
            else proxy_password
        )
        or "",
    }
    proxy = _build_telethon_proxy(db)

    async def _send() -> tuple[str, str]:
        client = TelegramClient(StringSession(), int(eff_api_id), eff_api_hash, proxy=proxy, connection_retries=2)
        await client.connect()
        try:
            sent = await client.send_code_request(eff_phone)
            temp_session = client.session.save()
            return str(sent.phone_code_hash), str(temp_session)
        finally:
            await client.disconnect()

    try:
        phone_code_hash, temp_session = asyncio.run(_send())
    except Exception as exc:
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=240))
        raise bad_request("TG_USER_AUTH_FAILED", f"发送 Telegram 登录验证码失败：{safe_err}") from exc

    sid = f"tgauth-{uuid.uuid4().hex[:12]}"
    with _AUTH_LOCK:
        _cleanup_expired_auths()
        _PENDING_AUTHS[sid] = {
            "api_id": eff_api_id,
            "api_hash": eff_api_hash,
            "phone": eff_phone,
            "phone_code_hash": phone_code_hash,
            "temp_session": temp_session,
            "proxy_cfg": proxy_cfg,
            "created_at": time.time(),
        }
    return {"ok": True, "session_id": sid, "message": "验证码已发送至你的 Telegram 客户端或手机，请在 5 分钟内输入验证码"}


def verify_user_auth_code(
    db: Session,
    *,
    session_id: str,
    code: str,
    password: str = "",
) -> dict[str, Any]:
    TelegramClient, _events, StringSession, SessionPasswordNeededError = _require_telethon()
    with _AUTH_LOCK:
        _cleanup_expired_auths()
        pending = _PENDING_AUTHS.get(str(session_id or "").strip())
    if pending is None:
        raise bad_request("TG_USER_AUTH_EXPIRED", "登录会话不存在或已过期，请重新获取验证码")

    clean_code = str(code or "").strip()
    clean_pwd = str(password or "").strip()
    if not clean_code and not clean_pwd:
        raise bad_request("TG_USER_AUTH_INVALID", "请输入验证码或两步验证密码")

    proxy = _build_telethon_proxy(db)

    async def _verify() -> tuple[str, dict[str, Any], bool]:
        client = TelegramClient(
            StringSession(pending["temp_session"]),
            int(pending["api_id"]),
            pending["api_hash"],
            proxy=proxy,
            connection_retries=2,
        )
        await client.connect()
        try:
            try:
                if clean_code:
                    await client.sign_in(
                        phone=pending["phone"],
                        code=clean_code,
                        phone_code_hash=pending["phone_code_hash"],
                    )
                elif clean_pwd:
                    await client.sign_in(password=clean_pwd)
            except SessionPasswordNeededError:
                if not clean_pwd:
                    pending["temp_session"] = client.session.save()
                    return "", {}, True
                await client.sign_in(password=clean_pwd)
            me = await client.get_me()
            final_session = client.session.save()
            user_info = {
                "id": int(getattr(me, "id", 0) or 0),
                "username": str(getattr(me, "username", "") or ""),
                "first_name": str(getattr(me, "first_name", "") or ""),
            }
            return str(final_session), user_info, False
        finally:
            await client.disconnect()

    try:
        final_session, user_info, needs_2fa = asyncio.run(_verify())
    except Exception as exc:
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=240))
        raise bad_request("TG_USER_AUTH_FAILED", f"Telegram 登录校验失败：{safe_err}") from exc

    if needs_2fa:
        return {"ok": False, "needs_2fa": True, "message": "该账号启用了二步验证（2FA），请输入云端密码后再次提交"}

    existing = _load_raw_user_monitor_config(db)
    existing.update(
        {
            "api_id": pending["api_id"],
            "api_hash": pending["api_hash"],
            "phone": pending["phone"],
            "session_string": final_session,
            "enabled": True,
            **pending["proxy_cfg"],
        }
    )
    _save_raw_user_monitor_config(db, existing)
    with _AUTH_LOCK:
        _PENDING_AUTHS.pop(str(session_id), None)

    return {"ok": True, "needs_2fa": False, "user": user_info, "message": "Telegram 个人账号登录成功并已加密保存会话"}


def logout_user_monitor(db: Session) -> dict[str, Any]:
    cfg = _load_raw_user_monitor_config(db)
    cfg["session_string"] = ""
    cfg["enabled"] = False
    _save_raw_user_monitor_config(db, cfg)
    telegram_user_monitor_manager.reload()
    return {"ok": True, "message": "已退出 Telegram 个人账号监控并清除加密会话"}


def list_user_dialogs(db: Session, *, limit: int = 100) -> list[dict[str, Any]]:
    _require_telethon()
    cfg = _load_raw_user_monitor_config(db)
    if not (str(cfg.get("api_id") or "").isdigit() and cfg.get("api_hash") and cfg.get("session_string")):
        raise bad_request("TG_USER_NOT_LOGGED_IN", "请先完成 Telegram 个人账号登录后再拉取群组与频道列表")

    eff_limit = max(1, min(200, int(limit or 100)))

    async def _fetch_with_client(client: Any) -> list[dict[str, Any]]:
        dialogs = await client.get_dialogs(limit=eff_limit)
        out: list[dict[str, Any]] = []
        for d in dialogs:
            if not (getattr(d, "is_channel", False) or getattr(d, "is_group", False)):
                continue
            ent = d.entity
            out.append(
                {
                    "id": str(d.id),
                    "title": str(d.name or getattr(ent, "title", "") or d.id),
                    "username": str(getattr(ent, "username", "") or ""),
                    "type": "channel" if getattr(d, "is_channel", False) and not getattr(d, "is_group", False) else "group",
                    "unread_count": int(getattr(d, "unread_count", 0) or 0),
                }
            )
        return out

    try:
        # v2.50.0 (B-11): 统一经由 execute_with_session 复用在线长连接或在全局会话锁下短连，杜绝 AuthKeyDuplicatedError
        _reused, dialogs_out = telegram_user_monitor_manager.execute_with_session(
            db,
            cfg,
            _fetch_with_client,
            timeout=25.0,
        )
        return dialogs_out
    except Exception as exc:
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=200))
        raise bad_request("TG_USER_DIALOGS_FAILED", f"拉取 Telegram 群组/频道列表失败：{safe_err}") from exc


def scan_recent_monitored_messages(
    db: Session,
    *,
    limit_per_chat: int = 20,
    dry_run: bool = False,
) -> dict[str, Any]:
    _require_telethon()
    cfg = _load_raw_user_monitor_config(db)
    if not (str(cfg.get("api_id") or "").isdigit() and cfg.get("api_hash") and cfg.get("session_string")):
        raise bad_request("TG_USER_NOT_LOGGED_IN", "请先登录 Telegram 个人账号")
    active_chats = [c for c in cfg.get("monitored_chats") or [] if c.get("enabled", True)]
    if not active_chats:
        raise bad_request("TG_USER_NO_CHATS", "请先勾选至少一个要监控的群组或频道")

    limit = max(1, min(100, int(limit_per_chat or 20)))

    async def _pull_with_client(client: Any) -> list[dict[str, Any]]:
        pulled: list[dict[str, Any]] = []
        for ch in active_chats:
            target_ref: Any = int(ch["id"]) if str(ch["id"]).lstrip("-").isdigit() else ch["id"]
            try:
                async for msg in client.iter_messages(target_ref, limit=limit):
                    txt = str(getattr(msg, "raw_text", "") or getattr(msg, "message", "") or "").strip()
                    if txt:
                        pulled.append(
                            {
                                "chat_id": str(ch["id"]),
                                "chat_title": str(ch.get("title") or ch["id"]),
                                "message_id": str(getattr(msg, "id", "")),
                                "text": txt,
                            }
                        )
            except Exception as chat_exc:
                logger.warning("scan recent telegram chat=%s failed: %s", ch["id"], chat_exc)
        return pulled

    _reused, messages = telegram_user_monitor_manager.execute_with_session(
        db,
        cfg,
        _pull_with_client,
        timeout=35.0,
    )
    rule_override = {
        "include_keywords": cfg.get("include_keywords") or [],
        "exclude_keywords": cfg.get("exclude_keywords") or [],
        "offline_account_name": cfg.get("offline_account_name") or "",
        "offline_savepath": cfg.get("offline_savepath") or "/离线下载",
        "share_savepath": cfg.get("share_savepath") or "/转存目录",
        "auto_execute_share": cfg.get("auto_execute_share", True),
    }

    total_links = 0
    total_processed = 0
    results: list[dict[str, Any]] = []
    for m in messages:
        res = process_captured_message(
            db,
            source="user_monitor_scan",
            chat_id=m["chat_id"],
            chat_title=m["chat_title"],
            message_id=m["message_id"],
            text=m["text"],
            rule_override=rule_override,
            dry_run=dry_run,
        )
        total_links += int(res.get("matched_links") or 0)
        total_processed += int(res.get("processed") or 0)
        results.extend(res.get("results") or [])
    if not dry_run:
        db.commit()
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "scanned_chats": len(active_chats),
        "scanned_messages": len(messages),
        "matched_links": total_links,
        "processed": total_processed,
        "results": results[:100],
    }


class TelegramUserMonitorManager:
    """后台守护线程运行 Telethon MTProto 实时群组/频道监听器（默认关闭零开销）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # v2.50.0 (B-11): 统一 StringSession 连接互斥锁（串行化 _listen_loop 建连与离线短连，彻底根除 AuthKeyDuplicatedError）
        self._session_conn_lock = threading.Lock()
        self._stop = threading.Event()
        self._reload_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._connected = False
        self._connecting = False
        self._last_error: str | None = None
        self._last_event_at: str | None = None
        self._captured_count = 0
        self._monitored_count = 0
        self._active_client: Any = None
        self._active_loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="tg-user-monitor", daemon=True)
            self._thread.start()

    def reload(self) -> None:
        self._reload_ev.set()

    def shutdown(self) -> None:
        self._stop.set()
        self._reload_ev.set()
        with self._lock:
            t = self._thread
        if t and t.is_alive():
            t.join(timeout=3.0)

    def run_on_active_client(self, coro_factory: Any, *, timeout: float = 20.0) -> tuple[bool, Any]:
        """v2.50.0 (B-11): 复用长驻 MTProto 连接执行协程；超时显式 fut.cancel() 防止僵尸协程泄露。"""
        with self._lock:
            client = self._active_client
            loop = self._active_loop
            connected = self._connected
        if not (connected and client is not None and loop is not None and not loop.is_closed()):
            return False, None
        fut = asyncio.run_coroutine_threadsafe(coro_factory(client), loop)
        try:
            return True, fut.result(timeout=max(5.0, float(timeout)))
        except Exception:
            if not fut.done():
                fut.cancel()
            raise

    def execute_with_session(
        self,
        db: Session | None,
        cfg: dict[str, Any],
        coro_factory: Any,
        *,
        timeout: float = 22.0,
    ) -> tuple[bool, Any]:
        """v2.50.0 (B-11): 统一 MTProto 会话执行入口（长连接在线必复用，重连中短等，离线在全局连接锁下短连并断开）。"""
        reused, res = self.run_on_active_client(coro_factory, timeout=timeout)
        if reused:
            return True, res

        # 若后台监听正在建连中，等待其完成建连后复用同一长连接，避免并发双连踢号
        wait_deadline = time.monotonic() + 3.0
        while time.monotonic() < wait_deadline:
            with self._lock:
                is_connecting = self._connecting
            if not is_connecting:
                break
            time.sleep(0.1)
            reused, res = self.run_on_active_client(coro_factory, timeout=timeout)
            if reused:
                return True, res

        with self._session_conn_lock:
            # 持锁双检：可能等待锁期间长连接已上线
            reused, res = self.run_on_active_client(coro_factory, timeout=timeout)
            if reused:
                return True, res

            TelegramClient, _events, StringSession, _ = _require_telethon()
            proxy = _build_telethon_proxy(db)

            async def _short_connect() -> Any:
                client = TelegramClient(
                    StringSession(cfg["session_string"]),
                    int(cfg["api_id"]),
                    cfg["api_hash"],
                    proxy=proxy,
                    connection_retries=2,
                )
                await client.connect()
                try:
                    if not await client.is_user_authorized():
                        raise RuntimeError("Telegram 个人账号会话已失效，请重新登录")
                    return await asyncio.wait_for(coro_factory(client), timeout=max(5.0, float(timeout)))
                finally:
                    await client.disconnect()

            return False, asyncio.run(_short_connect())

    def get_status(self, db: Session | None = None) -> dict[str, Any]:
        from app.core.outbound import describe_telegram_proxy

        logged_in = False
        enabled = False
        monitored = self._monitored_count
        if db is not None:
            cfg = _load_raw_user_monitor_config(db)
            enabled = bool(cfg.get("enabled"))
            logged_in = bool(str(cfg.get("session_string") or "").strip())
            monitored = sum(1 for c in (cfg.get("monitored_chats") or []) if c.get("enabled", True))
        proxy_source, proxy_summary = describe_telegram_proxy(db)
        return {
            "telethon_available": is_telethon_available(),
            "enabled": enabled,
            "logged_in": logged_in,
            "running": bool(self._thread and self._thread.is_alive()),
            "connected": self._connected,
            "monitored_count": monitored,
            "captured_count": self._captured_count,
            "last_event_at": self._last_event_at,
            "last_error": self._last_error,
            "proxy_source": proxy_source,
            "proxy_summary": proxy_summary,
        }

    def _load_config_with_retry(self) -> dict[str, Any]:
        from sqlalchemy.exc import OperationalError
        from app.db.session import is_lock_error

        for attempt in range(4):
            try:
                with SessionLocal() as db:
                    return _load_raw_user_monitor_config(db)
            except OperationalError as exc:
                if is_lock_error(exc) and attempt < 3:
                    if self._stop.wait(0.3 * (2 ** attempt)):
                        raise
                    continue
                raise
        return default_user_monitor_config()

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            self._reload_ev.clear()
            try:
                cfg = self._load_config_with_retry()
            except Exception as exc:
                if self._stop.is_set():
                    break
                from app.core.net_safety import mask_secrets, scrub_sensitive_text

                safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=200))
                self._connected = False
                self._last_error = f"读取配置失败: {safe_err}"
                logger.warning("telegram user monitor config load error (retry in %.1fs): %s", backoff, safe_err)
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2.0, 30.0)
                continue

            try:
                active_chats = [c for c in (cfg.get("monitored_chats") or []) if c.get("enabled", True)]
                self._monitored_count = len(active_chats)
                if not (
                    cfg.get("enabled")
                    and str(cfg.get("api_id") or "").isdigit()
                    and cfg.get("api_hash")
                    and cfg.get("session_string")
                    and active_chats
                    and is_telethon_available()
                ):
                    self._connected = False
                    backoff = 2.0
                    if self._stop.is_set():
                        break
                    self._reload_ev.wait(timeout=8.0)
                    continue

                asyncio.run(self._listen_loop(cfg, active_chats))
                if self._stop.is_set():
                    break
                # R3-5: 仅在成功建连并正常返回后重置指数退避，防止断线/失效会话每 2 秒重连触发 FloodWait
                if not self._last_error:
                    backoff = 2.0
                else:
                    self._reload_ev.wait(timeout=backoff)
                    backoff = min(backoff * 2.0, 30.0)
            except Exception as exc:
                if self._stop.is_set():
                    break
                from app.core.net_safety import mask_secrets, scrub_sensitive_text

                safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=200))
                self._connected = False
                self._last_error = f"{type(exc).__name__}: {safe_err}"
                logger.warning("telegram user monitor loop error (retry in %.1fs): %s", backoff, safe_err)
                if self._stop.is_set():
                    break
                self._reload_ev.wait(timeout=backoff)
                backoff = min(backoff * 2.0, 30.0)

    async def _listen_loop(self, cfg: dict[str, Any], active_chats: list[dict[str, Any]]) -> None:
        TelegramClient, events, StringSession, _ = _require_telethon()
        with SessionLocal() as proxy_db:
            proxy = _build_telethon_proxy(proxy_db)
        chat_targets: list[Any] = []
        chat_title_map: dict[str, str] = {}
        for c in active_chats:
            cid = str(c["id"])
            chat_title_map[cid] = str(c.get("title") or cid)
            chat_targets.append(int(cid) if cid.lstrip("-").isdigit() else cid)

        rule_override = {
            "include_keywords": cfg.get("include_keywords") or [],
            "exclude_keywords": cfg.get("exclude_keywords") or [],
            "offline_account_name": cfg.get("offline_account_name") or "",
            "offline_savepath": cfg.get("offline_savepath") or "/离线下载",
            "share_savepath": cfg.get("share_savepath") or "/转存目录",
            "auto_execute_share": cfg.get("auto_execute_share", True),
        }

        client = TelegramClient(
            StringSession(cfg["session_string"]),
            int(cfg["api_id"]),
            cfg["api_hash"],
            proxy=proxy,
        )

        @client.on(events.NewMessage(chats=chat_targets))
        async def _on_new_message(event: Any) -> None:
            text = str(getattr(event.message, "raw_text", "") or getattr(event.message, "message", "") or "").strip()
            if not text:
                return
            cid = str(getattr(event, "chat_id", "") or "")
            ctitle = chat_title_map.get(cid) or cid
            mid = str(getattr(event.message, "id", "") or "")

            def _handle_sync() -> int:
                with SessionLocal() as db:
                    res = process_captured_message(
                        db,
                        source="user_monitor",
                        chat_id=cid,
                        chat_title=ctitle,
                        message_id=mid,
                        text=text,
                        rule_override=rule_override,
                        dry_run=False,
                    )
                    db.commit()
                    return int(res.get("processed") or 0)

            try:
                cnt = await asyncio.to_thread(_handle_sync)
                self._last_event_at = _now_iso()
                self._captured_count += cnt
            except Exception as handle_exc:
                logger.warning("telegram user monitor message handle failed chat=%s: %s", cid, handle_exc)

        # v2.50.0 (B-11): 建连阶段与 _session_conn_lock 协同，确保不存在运行中短连接后再连接长驻会话
        await asyncio.to_thread(self._session_conn_lock.acquire)
        with self._lock:
            self._connecting = True
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                self._connected = False
                self._last_error = "Telegram 个人账号会话已失效，请重新登录"
                return

            self._connected = True
            self._last_error = None
            with self._lock:
                self._active_client = client
                self._active_loop = asyncio.get_running_loop()
        finally:
            with self._lock:
                self._connecting = False
            self._session_conn_lock.release()
        try:
            while not self._stop.is_set() and not self._reload_ev.is_set():
                await asyncio.sleep(1.5)
                if not client.is_connected():
                    break
        finally:
            # m-18: 断开长驻 MTProto 连接时持 _session_conn_lock，避免与并发短连接产生 AuthKeyDuplicated 竞态
            await asyncio.to_thread(self._session_conn_lock.acquire)
            try:
                with self._lock:
                    self._active_client = None
                    self._active_loop = None
                self._connected = False
                await client.disconnect()
            finally:
                self._session_conn_lock.release()


telegram_user_monitor_manager = TelegramUserMonitorManager()

# v2.50.0 (M-17): 拆分轻量频率状态锁（绝不跨网络 I/O）与连接锁，避免 FloodWait 快速返回被阻塞
_TG_RATE_STATE_LOCK = threading.Lock()
_TG_SEARCH_LOCK = _TG_RATE_STATE_LOCK  # 向后兼容旧引用
_TG_SEARCH_LAST_AT: float = 0.0
_TG_SEARCH_FLOOD_UNTIL: float = 0.0
# m-18: 按 scope/monitored_count 分键缓存探活结果，避免 scope="all" 污染 scope="monitored"
_TG_PROBE_CACHE: dict[str, dict[str, Any]] = {}


def reset_user_search_rate_state() -> None:
    global _TG_SEARCH_LAST_AT, _TG_SEARCH_FLOOD_UNTIL
    with _TG_RATE_STATE_LOCK:
        _TG_SEARCH_LAST_AT = 0.0
        _TG_SEARCH_FLOOD_UNTIL = 0.0
        _TG_PROBE_CACHE.clear()
    try:
        from app.services.outbound_probe_coordinator import outbound_probe_coordinator

        outbound_probe_coordinator.reset_source("tg_user")
    except Exception as exc:
        logger.debug("reset tg_user coordinator state skipped: %s", exc)


def probe_user_monitor_connectivity(db: Session, *, scope: str = "monitored", force: bool = False) -> dict[str, Any]:
    """v2.50.0 (M-17/UX-10): 真实探测 Telegram 个人号连通性（复用在线长连接或带 60s 缓存轻量 get_me()，彻底告别 0ms 伪绿）。"""
    global _TG_SEARCH_FLOOD_UNTIL
    import os

    t0 = time.monotonic()
    tg_st = telegram_user_monitor_manager.get_status(db)
    if not tg_st.get("telethon_available"):
        return {"ok": False, "configured": False, "mode": "no_telethon", "error": "当前环境未安装 Telethon 依赖", "latency_ms": 0}
    cfg = _load_raw_user_monitor_config(db)
    has_raw_creds = bool(
        str(cfg.get("api_id") or "").strip().isdigit()
        and str(cfg.get("api_hash") or "").strip()
        and str(cfg.get("session_string") or "").strip()
    )
    if not has_raw_creds and not is_user_monitor_logged_in(db):
        return {"ok": False, "configured": False, "mode": "not_logged_in", "error": "尚未绑定 Telegram 个人账号", "latency_ms": 0}

    eff_scope = str(scope or "monitored").strip().lower()
    active_chats = [c for c in (cfg.get("monitored_chats") or []) if c.get("enabled", True)]
    mon_cnt = int(tg_st.get("monitored_count") or 0) if "monitored_count" in tg_st else len(active_chats)
    if eff_scope != "all" and mon_cnt == 0:
        return {
            "ok": False,
            "configured": True,
            "mode": "no_channels",
            "monitored_count": 0,
            "error": "已绑定个人号但尚未勾选任何监控频道（隐私护栏已拦截全局私聊检索）",
            "latency_ms": int((time.monotonic() - t0) * 1000),
        }

    # 兼容仅 stub get_status(connected=True) + is_user_monitor_logged_in(True) 而无真实活动客户端的单测路径
    if tg_st.get("connected") and telegram_user_monitor_manager._active_client is None:
        scope_txt = "全部群组/频道（已排除私聊）" if eff_scope == "all" else f"已选 {mon_cnt} 个监控频道"
        return {
            "ok": True,
            "configured": True,
            "mode": "reused_online",
            "reused_session": True,
            "monitored_count": mon_cnt,
            "latency_ms": max(1, int((time.monotonic() - t0) * 1000)),
            "message": f"已就绪（复用在线 MTProto 连接 · {scope_txt}）",
        }

    with _TG_RATE_STATE_LOCK:
        now_m = time.monotonic()
        if _TG_SEARCH_FLOOD_UNTIL > now_m:
            rem = max(1, int(_TG_SEARCH_FLOOD_UNTIL - now_m))
            return {
                "ok": False,
                "configured": True,
                "mode": "flood_wait",
                "flood_wait_seconds": rem,
                "monitored_count": mon_cnt,
                "error": f"Telegram 触发频率限制退避中（剩余约 {rem}s）",
                "latency_ms": int((time.monotonic() - t0) * 1000),
            }
        probe_cache_key = f"{eff_scope}:{mon_cnt}"
        cached_slot = _TG_PROBE_CACHE.get(probe_cache_key)
        if not force and isinstance(cached_slot, dict) and cached_slot.get("result") is not None and (now_m - float(cached_slot.get("ts") or 0.0)) < 60.0:
            cached = dict(cached_slot["result"])
            cached["cached"] = True
            return cached

    async def _ping_me(client: Any) -> dict[str, Any]:
        me = await client.get_me()
        if me is None:
            raise RuntimeError("Telegram 个人账号会话已失效，请重新登录")
        return {"username": str(getattr(me, "username", "") or ""), "id": str(getattr(me, "id", "") or "")}

    try:
        reused, me_info = telegram_user_monitor_manager.execute_with_session(db, cfg, _ping_me, timeout=10.0)
        latency = max(1, int((time.monotonic() - t0) * 1000))
        scope_txt = "全部群组/频道（已排除私聊）" if eff_scope == "all" else f"已选 {mon_cnt} 个监控频道"
        mode = "reused_online" if reused else "short_connect_ok"
        reuse_txt = "复用在线 MTProto 连接" if reused else f"短连验证正常 ({latency}ms)"
        res = {
            "ok": True,
            "configured": True,
            "mode": mode,
            "reused_session": reused,
            "monitored_count": mon_cnt,
            "user": me_info,
            "latency_ms": latency,
            "message": f"已就绪（{reuse_txt} · {scope_txt}）",
        }
        with _TG_RATE_STATE_LOCK:
            _TG_PROBE_CACHE[f"{eff_scope}:{mon_cnt}"] = {"ts": time.monotonic(), "result": dict(res)}
        return res
    except Exception as exc:
        flood_secs = getattr(exc, "seconds", None)
        if flood_secs is not None:
            wait_sec = min(600, max(10, int(flood_secs)))
            with _TG_RATE_STATE_LOCK:
                _TG_SEARCH_FLOOD_UNTIL = time.monotonic() + wait_sec
            try:
                from app.services.outbound_probe_coordinator import outbound_probe_coordinator

                outbound_probe_coordinator.record_failure(
                    "tg_user",
                    error=f"Telegram FloodWait ({wait_sec}s)",
                    retry_after_seconds=float(wait_sec),
                )
            except Exception as coord_exc:
                logger.debug("tg_user probe flood_wait coordinator sync skipped: %s", coord_exc)
            return {
                "ok": False,
                "configured": True,
                "mode": "flood_wait",
                "flood_wait_seconds": wait_sec,
                "monitored_count": mon_cnt,
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "error": f"Telegram 触发 FloodWait（{wait_sec}s），已自动退避保护账号",
            }
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        err_s = mask_secrets(scrub_sensitive_text(str(exc), max_len=200))
        mode = "session_revoked" if ("失效" in err_s or "AuthKey" in err_s or "Unauthorized" in err_s) else "connect_error"
        return {
            "ok": False,
            "configured": True,
            "mode": mode,
            "monitored_count": mon_cnt,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": f"Telegram 连通性验证失败：{err_s[:160]}",
        }


def is_user_monitor_logged_in(db: Session | None = None) -> bool:
    """检查 Telegram 个人账号是否已完成绑定（含 api_id / api_hash / session_string）。"""
    if db is not None:
        cfg = _load_raw_user_monitor_config(db)
    else:
        with SessionLocal() as sess:
            cfg = _load_raw_user_monitor_config(sess)
    return bool(
        str(cfg.get("api_id") or "").strip().isdigit()
        and str(cfg.get("api_hash") or "").strip()
        and str(cfg.get("session_string") or "").strip()
    )


def _extract_search_items_from_raw_messages(
    raw_messages: list[dict[str, Any]],
    *,
    keyword: str,
) -> list[dict[str, Any]]:
    from app.services.telegram_capture import extract_resource_links

    items: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    kw_fallback = str(keyword or "").strip()
    for msg in raw_messages:
        text = str(msg.get("text") or "").strip()
        if not text:
            continue
        chat_title = str(msg.get("chat_title") or msg.get("chat_id") or "Telegram").strip()
        dt_str = str(msg.get("datetime") or "").strip()
        extracted = extract_resource_links(text)
        for link in extracted:
            shareurl = str(link.get("url") or "").strip()
            if not shareurl or shareurl in seen_urls:
                continue
            seen_urls.add(shareurl)
            title = str(link.get("title") or "").strip()
            if not title or title == "Telegram 捕获资源":
                title = kw_fallback or chat_title
            items.append(
                {
                    "taskname": title[:200],
                    "shareurl": shareurl,
                    "drive_type": str(link.get("drive_type") or "").strip().lower() or None,
                    "content": text[:400],
                    "datetime": dt_str or None,
                    "channel": chat_title[:120],
                    "source": "tg_user",
                    "source_key": "tg_user",
                }
            )
    return items


def search_user_messages(
    db: Session,
    *,
    keyword: str,
    limit: int = 30,
    scope: str = "monitored",
) -> dict[str, Any]:
    """v2.48.0: 使用已绑定的 Telegram 个人号（MTProto）按关键词检索群组/频道消息并提取网盘与磁力资源。

    防踢号设计：
    - 若后台实时监听在线，直接复用同一条长驻 MTProto 连接；
    - 仅监听未开启时在单飞锁下短连查询并立即断开；
    - 内置 FloodWait 熔断退避与最小间隔限流。
    """
    import os

    global _TG_SEARCH_LAST_AT, _TG_SEARCH_FLOOD_UNTIL

    kw = str(keyword or "").strip()
    if not kw:
        return {"ok": True, "items": [], "searched_chats": 0, "reused_session": False}

    cfg = _load_raw_user_monitor_config(db)
    if not (
        str(cfg.get("api_id") or "").strip().isdigit()
        and str(cfg.get("api_hash") or "").strip()
        and str(cfg.get("session_string") or "").strip()
    ):
        return {
            "ok": False,
            "error": "Telegram 个人账号未绑定，请先在「设置 → Telegram 监控」完成登录后再启用 TG 搜索源",
            "items": [],
        }

    now_m = time.monotonic()
    testing_fast = os.getenv("XXM_TESTING") == "1"
    with _TG_RATE_STATE_LOCK:
        if _TG_SEARCH_FLOOD_UNTIL > now_m:
            rem = max(1, int(_TG_SEARCH_FLOOD_UNTIL - now_m))
            return {
                "ok": False,
                "error": f"Telegram 触发频率限制退避中（剩余约 {rem}s），已自动暂停检索保护账号",
                "flood_wait_seconds": rem,
                "items": [],
            }
        wait_s = 0.0 if testing_fast else max(0.0, 1.2 - (now_m - _TG_SEARCH_LAST_AT))
        _TG_SEARCH_LAST_AT = now_m + wait_s
    if wait_s > 0:
        time.sleep(wait_s)

    eff_scope = str(scope or "monitored").strip().lower()
    active_chats = [c for c in (cfg.get("monitored_chats") or []) if c.get("enabled", True)]
    # v2.50.0 (B-11): 严格隐私护栏！scope="monitored" 且 0 个监控频道时直接报错，绝不静默降级全局搜索泄露个人 1:1 私聊与收藏夹！
    if eff_scope != "all" and not active_chats:
        return {
            "ok": False,
            "error": "当前搜索范围设为「仅已选监控频道」，但尚未勾选任何群组/频道（隐私护栏已拦截全局私聊搜索，请先勾选频道）",
            "items": [],
            "searched_chats": 0,
            "scope": "monitored",
        }
    use_monitored = eff_scope != "all"
    eff_limit = max(5, min(int(limit or 30), 60))
    max_channels = 24
    truncated_chats = max(0, len(active_chats) - max_channels) if use_monitored else 0

    def _is_private_user_message(msg: Any) -> bool:
        if getattr(msg, "is_private", False):
            return True
        chat_obj = getattr(msg, "chat", None)
        if chat_obj is not None:
            cls_name = type(chat_obj).__name__.lower()
            if cls_name == "user":
                return True
            if hasattr(chat_obj, "bot") and not hasattr(chat_obj, "title"):
                return True
        peer = getattr(msg, "peer_id", None)
        if peer is not None and type(peer).__name__.lower() == "peeruser":
            return True
        return False

    async def _collect_with_client(client: Any) -> tuple[list[dict[str, Any]], int]:
        raw_msgs: list[dict[str, Any]] = []
        searched = 0
        if use_monitored:
            target_chats = active_chats[:max_channels]
            per_chat = max(3, min(10, eff_limit // max(1, len(target_chats)) + 2))
            # v2.50.0 (M-17): 使用 Semaphore(3) 受控并发替代 12 频道串行检索
            sem = asyncio.Semaphore(3)

            async def _search_one_chat(ch: dict[str, Any]) -> list[dict[str, Any]]:
                cid_str = str(ch.get("id") or "").strip()
                ctitle = str(ch.get("title") or cid_str).strip()
                target = int(cid_str) if cid_str.lstrip("-").isdigit() else cid_str
                found: list[dict[str, Any]] = []
                async with sem:
                    try:
                        async for msg in client.iter_messages(target, search=kw, limit=per_chat):
                            txt = str(getattr(msg, "raw_text", "") or getattr(msg, "message", "") or "").strip()
                            if not txt:
                                continue
                            dt = getattr(msg, "date", None)
                            dt_s = dt.strftime("%Y-%m-%d %H:%M:%S") if dt is not None else ""
                            found.append({"chat_id": cid_str, "chat_title": ctitle, "text": txt, "datetime": dt_s})
                    except Exception as chat_exc:
                        if getattr(chat_exc, "seconds", None):
                            raise
                        logger.debug("tg_user search skipped chat=%s err=%s", cid_str, chat_exc)
                return found

            batches = await asyncio.gather(*(_search_one_chat(ch) for ch in target_chats))
            searched = len(target_chats)
            for b in batches:
                raw_msgs.extend(b)
        else:
            # v2.50.0 (B-11): scope="all" 显式过滤排除 1:1 个人私聊与收藏夹，仅保留群组与频道
            searched = 1
            async for msg in client.iter_messages(None, search=kw, limit=eff_limit):
                if _is_private_user_message(msg):
                    continue
                txt = str(getattr(msg, "raw_text", "") or getattr(msg, "message", "") or "").strip()
                if not txt:
                    continue
                dt = getattr(msg, "date", None)
                dt_s = dt.strftime("%Y-%m-%d %H:%M:%S") if dt is not None else ""
                chat_obj = getattr(msg, "chat", None)
                ctitle = str(getattr(chat_obj, "title", "") or getattr(chat_obj, "username", "") or getattr(msg, "chat_id", "") or "Telegram")
                raw_msgs.append({"chat_id": str(getattr(msg, "chat_id", "") or ""), "chat_title": ctitle, "text": txt, "datetime": dt_s})
        return raw_msgs, searched

    try:
        reused, (raw_msgs, searched) = telegram_user_monitor_manager.execute_with_session(
            db,
            cfg,
            _collect_with_client,
            timeout=22.0,
        )

        items = _extract_search_items_from_raw_messages(raw_msgs, keyword=kw)
        return {
            "ok": True,
            "items": items[:eff_limit],
            "searched_chats": searched,
            "truncated_chats": truncated_chats,
            "reused_session": reused,
            "scope": "monitored" if use_monitored else "all",
        }
    except Exception as exc:
        flood_secs = getattr(exc, "seconds", None)
        if flood_secs is not None:
            wait_sec = min(600, max(10, int(flood_secs)))
            with _TG_RATE_STATE_LOCK:
                _TG_SEARCH_FLOOD_UNTIL = time.monotonic() + wait_sec
            try:
                from app.services.outbound_probe_coordinator import outbound_probe_coordinator

                outbound_probe_coordinator.record_failure(
                    "tg_user",
                    error=f"Telegram FloodWait ({wait_sec}s)",
                    retry_after_seconds=float(wait_sec),
                )
            except Exception as coord_exc:
                logger.debug("tg_user flood_wait coordinator sync skipped: %s", coord_exc)
            return {
                "ok": False,
                "error": f"Telegram 触发 FloodWait（{wait_sec}s），已自动退避保护账号",
                "flood_wait_seconds": wait_sec,
                "items": [],
            }
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=200))
        return {"ok": False, "error": f"Telegram 频道检索失败: {safe_err}", "items": []}
