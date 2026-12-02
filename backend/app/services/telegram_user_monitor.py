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

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import (
    is_masked_secret_placeholder,
    mask_secret_value,
    merge_preserved_secrets,
)
from app.db.session import SessionLocal
from app.models.system_config import SystemConfig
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
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == USER_MONITOR_CONFIG_KEY)).scalars().first()
    if row is None or not row.config_json:
        return base
    try:
        loaded = json.loads(row.config_json)
    except Exception as exc:
        logger.debug("telegram_user_monitor parse config failed: %s", exc)
        return base
    if not isinstance(loaded, dict):
        return base
    base.update(loaded)
    base["monitored_chats"] = _normalize_monitored_chats(base.get("monitored_chats"))
    base["include_keywords"] = _normalize_kw_list(base.get("include_keywords"))
    base["exclude_keywords"] = _normalize_kw_list(base.get("exclude_keywords"))
    return base


def _save_raw_user_monitor_config(db: Session, cfg: dict[str, Any]) -> None:
    raw_json = json.dumps(cfg, ensure_ascii=False)
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == USER_MONITOR_CONFIG_KEY)).scalars().first()
    if row is None:
        db.add(SystemConfig(config_key=USER_MONITOR_CONFIG_KEY, config_json=raw_json))
    else:
        row.config_json = raw_json
    db.flush()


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
        raise bad_request("TG_USER_AUTH_FAILED", f"发送 Telegram 登录验证码失败：{exc}") from exc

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
        raise bad_request("TG_USER_AUTH_FAILED", f"Telegram 登录校验失败：{exc}") from exc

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
    TelegramClient, _events, StringSession, _ = _require_telethon()
    cfg = _load_raw_user_monitor_config(db)
    if not (str(cfg.get("api_id") or "").isdigit() and cfg.get("api_hash") and cfg.get("session_string")):
        raise bad_request("TG_USER_NOT_LOGGED_IN", "请先完成 Telegram 个人账号登录后再拉取群组与频道列表")

    proxy = _build_telethon_proxy(db)

    async def _fetch() -> list[dict[str, Any]]:
        client = TelegramClient(
            StringSession(cfg["session_string"]),
            int(cfg["api_id"]),
            cfg["api_hash"],
            proxy=proxy,
            connection_retries=2,
        )
        await client.connect()
        try:
            dialogs = await client.get_dialogs(limit=max(1, min(200, int(limit or 100))))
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
        finally:
            await client.disconnect()

    try:
        return asyncio.run(_fetch())
    except Exception as exc:
        raise bad_request("TG_USER_DIALOGS_FAILED", f"拉取 Telegram 群组/频道列表失败：{exc}") from exc


def scan_recent_monitored_messages(
    db: Session,
    *,
    limit_per_chat: int = 20,
    dry_run: bool = False,
) -> dict[str, Any]:
    TelegramClient, _events, StringSession, _ = _require_telethon()
    cfg = _load_raw_user_monitor_config(db)
    if not (str(cfg.get("api_id") or "").isdigit() and cfg.get("api_hash") and cfg.get("session_string")):
        raise bad_request("TG_USER_NOT_LOGGED_IN", "请先登录 Telegram 个人账号")
    active_chats = [c for c in cfg.get("monitored_chats") or [] if c.get("enabled", True)]
    if not active_chats:
        raise bad_request("TG_USER_NO_CHATS", "请先勾选至少一个要监控的群组或频道")

    proxy = _build_telethon_proxy(db)
    limit = max(1, min(100, int(limit_per_chat or 20)))

    async def _pull() -> list[dict[str, Any]]:
        client = TelegramClient(
            StringSession(cfg["session_string"]),
            int(cfg["api_id"]),
            cfg["api_hash"],
            proxy=proxy,
            connection_retries=2,
        )
        await client.connect()
        pulled: list[dict[str, Any]] = []
        try:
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
        finally:
            await client.disconnect()
        return pulled

    messages = asyncio.run(_pull())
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
        self._stop = threading.Event()
        self._reload_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._connected = False
        self._last_error: str | None = None
        self._last_event_at: str | None = None
        self._captured_count = 0
        self._monitored_count = 0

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

    def _run(self) -> None:
        while not self._stop.is_set():
            self._reload_ev.clear()
            try:
                with SessionLocal() as db:
                    cfg = _load_raw_user_monitor_config(db)
            except Exception as exc:
                self._last_error = f"读取配置失败: {exc}"
                self._stop.wait(10.0)
                continue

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
                self._reload_ev.wait(timeout=8.0)
                continue

            try:
                asyncio.run(self._listen_loop(cfg, active_chats))
            except Exception as exc:
                self._connected = False
                self._last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("telegram user monitor loop error: %s", exc)
                self._reload_ev.wait(timeout=15.0)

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

        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            self._connected = False
            self._last_error = "Telegram 个人账号会话已失效，请重新登录"
            return

        self._connected = True
        self._last_error = None
        try:
            while not self._stop.is_set() and not self._reload_ev.is_set():
                await asyncio.sleep(1.5)
                if not client.is_connected():
                    break
        finally:
            self._connected = False
            await client.disconnect()


telegram_user_monitor_manager = TelegramUserMonitorManager()
