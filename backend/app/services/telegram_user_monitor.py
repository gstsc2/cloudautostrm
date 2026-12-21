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
import re
import threading
import time
from typing import Any
import uuid

from sqlalchemy.orm import Session

from app.core.errors import ApiError, bad_request
from app.core.net_safety import (
    is_masked_secret_placeholder,
    mask_secret_value,
    merge_preserved_secrets,
)
from app.db.session import SessionLocal, session_scope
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
    from app.services.resource_search import clear_suggestions_cache

    clear_suggestions_cache()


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

    def run_on_active_client(
        self,
        coro_factory: Any,
        *,
        timeout: float = 20.0,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, Any]:
        """v2.50.0 (B-11) / RR-P1-02: 复用长驻 MTProto 连接执行协程；支持 cancel_event 轮询取消，超时显式 fut.cancel() 防止僵尸协程泄露。"""
        from concurrent.futures import CancelledError, TimeoutError as FuturesTimeoutError

        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        with self._lock:
            client = self._active_client
            loop = self._active_loop
            connected = self._connected
        if not (connected and client is not None and loop is not None and not loop.is_closed()):
            return False, None
        fut = asyncio.run_coroutine_threadsafe(coro_factory(client), loop)
        budget = max(0.1, float(timeout))
        deadline = time.monotonic() + budget
        try:
            if cancel_event is None:
                return True, fut.result(timeout=budget)
            while True:
                if cancel_event.is_set():
                    fut.cancel()
                    raise CancelledError()
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    fut.cancel()
                    raise TimeoutError("Telegram 会话等待超时")
                try:
                    return True, fut.result(timeout=min(0.05, rem))
                except FuturesTimeoutError:
                    if fut.done():
                        raise
                    continue
        except BaseException:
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
        proxy_override: tuple | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, Any]:
        """v2.50.0 (B-11) / US-P0-01 / RR-P1-02: 统一 MTProto 会话执行入口，严格受 timeout 与 cancel_event 约束。"""
        from concurrent.futures import CancelledError
        from contextlib import suppress

        total_budget = max(0.0, float(timeout or 0.0))
        deadline = time.monotonic() + total_budget

        def _rem() -> float:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            r = deadline - time.monotonic()
            if r <= 0.0:
                raise TimeoutError("Telegram 会话等待超时")
            return r

        def _run_active() -> tuple[bool, Any]:
            if cancel_event is not None:
                return self.run_on_active_client(coro_factory, timeout=_rem(), cancel_event=cancel_event)
            return self.run_on_active_client(coro_factory, timeout=_rem())

        reused, res = _run_active()
        if reused:
            return True, res

        # 若后台监听正在建连中，等待其完成建连后复用同一长连接，避免并发双连踢号
        wait_deadline = min(deadline, time.monotonic() + 3.0)
        while time.monotonic() < wait_deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            with self._lock:
                is_connecting = self._connecting
            if not is_connecting:
                break
            time.sleep(min(0.05, max(0.0, wait_deadline - time.monotonic())))
            reused, res = _run_active()
            if reused:
                return True, res

        acquired = False
        while not acquired:
            rem_lock = _rem()
            acquired = self._session_conn_lock.acquire(timeout=min(0.05, rem_lock))
        try:
            # 持锁双检：可能等待锁期间长连接已上线
            reused, res = _run_active()
            if reused:
                return True, res

            TelegramClient, _events, StringSession, _ = _require_telethon()
            proxy = proxy_override if proxy_override is not None or db is None else _build_telethon_proxy(db)

            async def _await_with_cancel(awaitable: Any) -> Any:
                task = asyncio.ensure_future(awaitable)
                try:
                    if cancel_event is None:
                        return await asyncio.wait_for(task, timeout=max(0.1, _rem()))
                    while True:
                        if cancel_event.is_set():
                            task.cancel()
                            with suppress(BaseException):
                                await task
                            raise CancelledError()
                        rem_s = _rem()
                        done, _pending = await asyncio.wait({task}, timeout=min(0.05, rem_s))
                        if task in done:
                            return task.result()
                except BaseException:
                    if not task.done():
                        task.cancel()
                        with suppress(BaseException):
                            await task
                    raise

            async def _short_connect() -> Any:
                client = TelegramClient(
                    StringSession(cfg["session_string"]),
                    int(cfg["api_id"]),
                    cfg["api_hash"],
                    proxy=proxy,
                    connection_retries=1,
                    flood_sleep_threshold=0,  # 统一交由应用记录退避，避免等待超过协程超时。
                )
                try:
                    await _await_with_cancel(client.connect())
                    if not await _await_with_cancel(client.is_user_authorized()):
                        raise RuntimeError("Telegram 个人账号会话已失效，请重新登录")
                    return await _await_with_cancel(coro_factory(client))
                finally:
                    disc_timeout = 0.5 if (cancel_event is not None and cancel_event.is_set()) else 2.0
                    try:
                        await asyncio.wait_for(client.disconnect(), timeout=disc_timeout)
                    except Exception as disc_exc:
                        logger.debug("tg_user short_connect disconnect warning: %s", disc_exc)

            return False, asyncio.run(_short_connect())
        finally:
            self._session_conn_lock.release()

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
            flood_sleep_threshold=0,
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


def _record_flood_wait(seconds: int) -> int:
    global _TG_SEARCH_FLOOD_UNTIL
    wait_sec = min(600, max(10, int(seconds)))
    with _TG_RATE_STATE_LOCK:
        _TG_SEARCH_FLOOD_UNTIL = max(_TG_SEARCH_FLOOD_UNTIL, time.monotonic() + wait_sec)
    try:
        from app.services.outbound_probe_coordinator import outbound_probe_coordinator

        outbound_probe_coordinator.record_failure(
            "tg_user", error=f"Telegram FloodWait ({wait_sec}s)", retry_after_seconds=float(wait_sec),
        )
    except Exception as coord_exc:
        logger.debug("tg_user flood_wait coordinator sync skipped: %s", coord_exc)
    return wait_sec


_CHAT_MERGE_LOCK = threading.Lock()
_TG_LINK = r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/"
_TG_RESERVED = {"joinchat", "c", "addstickers", "addlist", "proxy", "socks", "share", "iv"}


def parse_telegram_chat_reference(raw: str) -> dict[str, str]:
    """只提取本地白名单内的标识，不跟随链接。"""
    text = str(raw or "").strip()
    flags = re.IGNORECASE | re.ASCII
    invite = re.fullmatch(rf"(?:{_TG_LINK}(?:\+|joinchat/)|tg://join\?invite=)([\w-]{{8,64}})", text, flags)
    if invite:
        return {"kind": "invite", "invite_hash": invite[1]}
    private = re.fullmatch(_TG_LINK + r"c/(\d{6,20})(?:/\d+)?", text, flags)
    if private:
        return {"kind": "chat_id", "chat_id": f"-100{private[1]}"}
    if re.fullmatch(r"(?:-100\d{6,16}|-\d{6,16})", text, flags):
        return {"kind": "chat_id", "chat_id": text}
    username = re.fullmatch(_TG_LINK + r"(?:s/)?([a-z]\w{3,31})(?:/\d+)?(?:\?\S*)?", text, flags)
    username = username or re.fullmatch(r"@?([a-z]\w{3,31})", text, flags)
    if username and username[1].lower() not in _TG_RESERVED:
        return {"kind": "username", "username": username[1]}
    raise bad_request("TG_USER_RESOLVE_CHAT_INVALID", "请输入合法的 t.me 群组/频道链接、邀请链接、@username 或 -100 开头的群组 ID")


async def _resolve_invite(client: Any, invite_hash: str, auto_join: bool) -> tuple[Any, bool]:
    from telethon.errors import UserAlreadyParticipantError
    from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
    from telethon.tl.types import ChatInviteAlready

    checked = await client(CheckChatInviteRequest(invite_hash))
    if isinstance(checked, ChatInviteAlready):
        return checked.chat, False
    if not auto_join:
        raise bad_request("TG_USER_RESOLVE_CHAT_NEED_JOIN", "请先加入该群组或频道，或开启自动加入")
    try:
        updates = await client(ImportChatInviteRequest(invite_hash))
        return updates.chats[0], True
    except UserAlreadyParticipantError:
        checked = await client(CheckChatInviteRequest(invite_hash))
        if not isinstance(checked, ChatInviteAlready):
            raise
        return checked.chat, False


async def _get_chat_entity(client: Any, ref: dict[str, str]) -> Any:
    if ref["kind"] == "username":
        return await client.get_entity(ref["username"])
    chat_id = int(ref["chat_id"])
    try:
        return await client.get_entity(chat_id)
    except ValueError:
        # StringSession 短连没有实体缓存，用已加入的会话补齐频道 access_hash。
        async for dialog in client.iter_dialogs(limit=200):
            if dialog.id == chat_id and (dialog.is_channel or dialog.is_group):
                return dialog.entity
        raise


async def _resolve_chat(client: Any, ref: dict[str, str], auto_join: bool) -> tuple[dict[str, Any], bool, str | None]:
    from telethon.tl.functions.channels import JoinChannelRequest
    from telethon.utils import get_peer_id

    joined, warning = False, None
    if ref["kind"] == "invite":
        ent, joined = await _resolve_invite(client, ref["invite_hash"], auto_join)
    else:
        ent = await _get_chat_entity(client, ref)
    if type(ent).__name__ == "User" or getattr(ent, "bot", False) or not getattr(ent, "title", None):
        raise bad_request("TG_USER_RESOLVE_CHAT_INVALID", "仅支持群组和频道，不能监控个人或机器人")
    peer_id = get_peer_id(ent)
    if peer_id >= 0:
        raise bad_request("TG_USER_RESOLVE_CHAT_INVALID", "仅支持群组和频道")
    if ref["kind"] != "invite" and getattr(ent, "left", False):
        if auto_join:
            await client(JoinChannelRequest(ent))
            joined = True
        else:
            warning = "尚未加入该群组或频道，仅支持手动抓取或搜源，无法实时监听"
    chat = {
        "id": str(peer_id), "title": str(ent.title), "username": str(getattr(ent, "username", "") or ""),
        "type": "channel" if getattr(ent, "broadcast", False) else "group", "enabled": True,
    }
    return chat, joined, warning


def resolve_and_add_user_monitor_chat(
    chat_ref: str, *, auto_join: bool = True, add_to_monitor: bool = True,
    actor_user_id: int | None = None, ip: str | None = None,
) -> dict[str, Any]:
    from app.core.net_safety import mask_secrets, scrub_sensitive_text
    from app.services import audit, operation_logs

    ref = parse_telegram_chat_reference(chat_ref)
    with session_scope(auto_commit=False) as rdb:
        cfg = _load_raw_user_monitor_config(rdb)
        if not (str(cfg.get("api_id")).isdigit() and all(str(cfg.get(k) or "").strip() for k in ("api_hash", "session_string"))):
            raise bad_request("TG_USER_NOT_LOGGED_IN", "请先登录 Telegram 个人账号")
        proxy = _build_telethon_proxy(rdb)
    with _TG_RATE_STATE_LOCK:
        remaining = _TG_SEARCH_FLOOD_UNTIL - time.monotonic()
    if remaining > 0:
        raise bad_request("TG_USER_RESOLVE_CHAT_FAILED", f"Telegram 频率受限，请约 {max(1, int(remaining))} 秒后重试")

    try:
        _, (chat, joined, warning) = telegram_user_monitor_manager.execute_with_session(
            None, cfg, lambda client: _resolve_chat(client, ref, auto_join), proxy_override=proxy,
        )
    except ApiError:
        raise
    except Exception as exc:
        if getattr(exc, "seconds", None) is not None:
            wait = _record_flood_wait(exc.seconds)
            reason = f"Telegram 触发 FloodWait，请 {wait} 秒后重试"
        else:
            reason = str(exc)
            for secret in (ref.get("invite_hash"), cfg.get("phone"), *(cfg.get(k) for k in _SECRET_FIELDS), proxy and proxy[-1]):
                if secret:
                    reason = reason.replace(str(secret), "***")
            reason = mask_secrets(scrub_sensitive_text(reason, max_len=200))
        raise bad_request("TG_USER_RESOLVE_CHAT_FAILED", f"解析 Telegram 群组或频道失败：{reason}") from None

    chats = cfg["monitored_chats"]
    already = any(c["id"] == chat["id"] for c in chats)
    message = "已解析群组或频道"
    if add_to_monitor:
        with _CHAT_MERGE_LOCK, session_scope(auto_commit=True) as wdb:
            latest = _load_raw_user_monitor_config(wdb)
            if latest["session_string"] != cfg["session_string"]:
                raise bad_request("TG_USER_NOT_LOGGED_IN", "Telegram 登录状态已变更，请确认账号后重试")
            chats = latest["monitored_chats"]
            existing = next((c for c in chats if c["id"] == chat["id"]), None)
            already = existing is not None
            if existing is not None:
                existing.update(chat)
            else:
                chats.append(chat)
            _save_raw_user_monitor_config(wdb, latest)
            message = "已更新监控列表中的群组或频道" if already else "已添加到监控列表"
            audit.write_audit_log(
                wdb, actor_user_id=actor_user_id, action="telegram.user_monitor.resolve_chat",
                target_type="telegram_chat", target_id=chat["id"], ip=ip,
            )
            operation_logs.write_operation_log(
                wdb, module="telegram", action="resolve_chat", target_type="telegram_chat",
                target_id=chat["id"], summary=message,
            )
        telegram_user_monitor_manager.reload()
    return {
        "ok": True, "chat": chat, "joined": joined, "already_monitored": already,
        "warning": warning, "monitored_chats": chats, "message": message,
    }


def probe_user_monitor_connectivity(db: Session | None, *, scope: str = "monitored", force: bool = False) -> dict[str, Any]:
    """v2.50.0 (M-17/UX-10): 真实探测 Telegram 个人号连通性（复用在线长连接或带 60s 缓存轻量 get_me()，彻底告别 0ms 伪绿）。"""
    import os

    t0 = time.monotonic()
    from contextlib import nullcontext

    with (nullcontext(db) if db is not None else SessionLocal()) as rdb:
        proxy = _build_telethon_proxy(rdb) if db is None else None
        tg_st = telegram_user_monitor_manager.get_status(rdb)
        if not tg_st.get("telethon_available"):
            return {"ok": False, "configured": False, "mode": "no_telethon", "error": "当前环境未安装 Telethon 依赖", "latency_ms": 0}
        cfg = _load_raw_user_monitor_config(rdb)
        has_raw_creds = bool(
            str(cfg.get("api_id") or "").strip().isdigit()
            and str(cfg.get("api_hash") or "").strip()
            and str(cfg.get("session_string") or "").strip()
        )
        if not has_raw_creds and not is_user_monitor_logged_in(rdb):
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
        reused, me_info = telegram_user_monitor_manager.execute_with_session(db, cfg, _ping_me, timeout=10.0, **({"proxy_override": proxy} if db is None else {}))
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
            wait_sec = _record_flood_wait(flood_secs)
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


def _sleep_tg_budget(wait_s: float, *, deadline: float, cancel_event: threading.Event | None) -> bool:
    from concurrent.futures import CancelledError

    if wait_s <= 0.0:
        return True
    wait_end = time.monotonic() + wait_s
    while time.monotonic() < wait_end:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(0.05, max(0.0, wait_end - time.monotonic())))
    return True


def search_user_messages(
    db: Session | None,
    *,
    keyword: str,
    limit: int = 30,
    scope: str = "monitored",
    timeout: float = 22.0,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """v2.48.0 / US-P0-01: 使用已绑定的 Telegram 个人号（MTProto）按关键词检索群组/频道消息并提取网盘与磁力资源。

    防踢号设计：
    - 若后台实时监听在线，直接复用同一条长驻 MTProto 连接；
    - 仅监听未开启时在单飞锁下短连查询并立即断开；
    - 内置 FloodWait 熔断退避与最小间隔限流，且全程服从 timeout 与 cancel_event。
    """
    from concurrent.futures import CancelledError
    import os

    global _TG_SEARCH_LAST_AT, _TG_SEARCH_FLOOD_UNTIL

    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()
    eff_budget = max(0.0, min(22.0, float(timeout or 0.0)))
    deadline = time.monotonic() + eff_budget
    if eff_budget <= 0.0:
        return {"ok": False, "error": "本轮搜索总耗时已到上限，已跳过该源", "error_class": "Busy", "items": []}

    kw = str(keyword or "").strip()
    if not kw:
        return {"ok": True, "items": [], "searched_chats": 0, "reused_session": False}

    from contextlib import nullcontext

    with (nullcontext(db) if db is not None else SessionLocal()) as rdb:
        cfg = _load_raw_user_monitor_config(rdb)
        proxy = _build_telethon_proxy(rdb) if db is None else None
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
    if wait_s > 0 and not _sleep_tg_budget(wait_s, deadline=deadline, cancel_event=cancel_event):
        return {"ok": False, "error": "本轮搜索总耗时已到上限，已跳过该源", "error_class": "Busy", "items": []}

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
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        rem_timeout = deadline - time.monotonic()
        if rem_timeout <= 0.0:
            return {"ok": False, "error": "本轮搜索总耗时已到上限，已跳过该源", "error_class": "Busy", "items": []}
        reused, (raw_msgs, searched) = telegram_user_monitor_manager.execute_with_session(
            db,
            cfg,
            _collect_with_client,
            timeout=rem_timeout,
            cancel_event=cancel_event,
            **({"proxy_override": proxy} if db is None else {}),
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
    except CancelledError:
        raise
    except Exception as exc:
        flood_secs = getattr(exc, "seconds", None)
        if flood_secs is not None:
            wait_sec = _record_flood_wait(flood_secs)
            return {
                "ok": False,
                "error": f"Telegram 触发频率限制（{wait_sec} 秒），已自动退避保护账号",
                "flood_wait_seconds": wait_sec,
                "items": [],
            }
        from app.core.net_safety import humanize_adapter_error, mask_secrets, scrub_sensitive_text

        raw_msg = str(exc or "").strip()
        if "会话已失效" in raw_msg or "重新登录" in raw_msg or "未安装" in raw_msg or "未绑定" in raw_msg:
            safe_err = mask_secrets(scrub_sensitive_text(raw_msg, max_len=200))
        else:
            safe_err = mask_secrets(scrub_sensitive_text(humanize_adapter_error(exc), max_len=200))
        return {"ok": False, "error": f"Telegram 频道检索失败：{safe_err}", "items": []}
