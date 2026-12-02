"""v2.37.13: 企业微信自建应用回调接入 AI 智能体（官方 WXBizMsgCrypt AES-256-CBC 加解密 + 异步主动回复）。

支持：
1. GET  /api/inbound/wecom：官方 URL 有效性校验（SHA1 验签 + AES 解密 echostr）；
2. POST /api/inbound/wecom：接收加密 XML 消息 → MsgId 去重 → 5 秒内立即返回 success →
   后台线程调用 AI 智能体（支持多轮对话、「新对话」「同意 <id>」「拒绝 <id>」及直发磁力/网盘链接自动转存），
   通过企业微信应用消息 API（自动缓存 access_token + 超长消息自动分段）主动回推结果；
3. 自动复用通知设置里已配的 QYWX_AM（corpid,corpsecret,agentid,touser）与 QYWX_ORIGIN，零数据库迁移、零新依赖。
"""

from __future__ import annotations

from datetime import datetime, timezone
import base64
from collections import deque
import hashlib
import hmac
import json
import logging
import re
import struct
import threading
import time
from typing import Any
import xml.etree.ElementTree as ET

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_secret, encrypt_secret
from app.core.net_safety import is_masked_secret_placeholder, mask_secrets, validate_outbound_url
from app.db.session import SessionLocal
from app.models.system_config import SystemConfig
from app.services import operation_logs, telegram_capture
from app.services.im_agent_bridge import (
    decide_im_agent_approval,
    format_im_agent_reply,
    run_im_agent_chat,
)
from app.services.notifications.settings import get_runtime_notification_config

logger = logging.getLogger(__name__)

WECOM_AGENT_CONFIG_KEY = "wecom_agent_config"
_WECOM_DEFAULT_ORIGIN = "https://qyapi.weixin.qq.com"

_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: dict[str, tuple[float, str]] = {}

_DEDUP_LOCK = threading.Lock()
_SEEN_MSG_IDS: deque[str] = deque(maxlen=500)
_SEEN_MSG_SET: set[str] = set()

_CALLBACK_DIAG_LOCK = threading.Lock()
_LAST_CALLBACK_DIAG: dict[str, Any] | None = None


def _record_wecom_callback(
    *,
    method: str,
    status: str,
    detail: str,
    from_user: str = "",
    msg_preview: str = "",
) -> None:
    global _LAST_CALLBACK_DIAG
    entry = {
        "at": datetime.now(timezone.utc).isoformat(),
        "method": str(method or "POST").upper(),
        "status": str(status or "unknown"),
        "from_user": str(from_user or ""),
        "msg_preview": str(msg_preview or "")[:80],
        "detail": mask_secrets(str(detail or ""))[:260],
    }
    with _CALLBACK_DIAG_LOCK:
        _LAST_CALLBACK_DIAG = entry


def get_last_wecom_callback() -> dict[str, Any] | None:
    with _CALLBACK_DIAG_LOCK:
        return dict(_LAST_CALLBACK_DIAG) if isinstance(_LAST_CALLBACK_DIAG, dict) else None

_APPROVE_CMD_RE = re.compile(r"^(?:同意|批准|确认|approve)\s*#?(\d+)$", re.I)
_REJECT_CMD_RE = re.compile(r"^(?:拒绝|取消|reject)\s*#?(\d+)(?:\s+(.*))?$", re.I)
_RESET_CMDS = {"/new", "/reset", "新对话", "重置对话", "清空对话"}

# 企业微信自建应用默认底部自定义菜单（最多 3 个一级菜单，每个最多 5 个二级菜单）
DEFAULT_WECOM_MENU_BUTTONS: list[dict[str, Any]] = [
    {
        "name": "系统概览",
        "sub_button": [
            {"type": "click", "name": "健康检查", "key": "cas_health"},
            {"type": "click", "name": "媒体库概览", "key": "cas_library"},
            {"type": "click", "name": "网盘账号空间", "key": "cas_drives"},
            {"type": "click", "name": "最近运行日志", "key": "cas_logs"},
        ],
    },
    {
        "name": "追剧整理",
        "sub_button": [
            {"type": "click", "name": "我的追剧任务", "key": "cas_drama_tasks"},
            {"type": "click", "name": "监控整理任务", "key": "cas_organize_tasks"},
            {"type": "click", "name": "STRM 状态", "key": "cas_strm_status"},
        ],
    },
    {
        "name": "AI 助手",
        "sub_button": [
            {"type": "click", "name": "开始新对话", "key": "cas_new_chat"},
            {"type": "click", "name": "查看所有能力", "key": "cas_help"},
        ],
    },
]

WECOM_MENU_EVENT_PROMPTS: dict[str, str] = {
    "cas_health": "请帮我检查当前 cloudautostrm 系统健康状态和各探针是否正常。",
    "cas_library": "请帮我查看当前媒体库与 Emby/STRM 概览统计。",
    "cas_drives": "请帮我查看所有已启用的网盘账号状态、剩余空间，以及最近的网盘账号运行日志和异常。",
    "cas_logs": "请帮我查看最近几条运行日志和是否有报错。",
    "cas_drama_tasks": "请列出当前正在追更的追剧任务和最近执行状态。",
    "cas_organize_tasks": "请列出当前的监控整理任务列表及运行状态。",
    "cas_strm_status": "请查看当前 STRM 生成与 302 播放通道状态。",
    "cas_new_chat": "/new",
    "cas_help": "请简明列出你在企业微信里能帮我做的全部操作与常用指令示例。",
}


# =============================================================================
# 官方 WXBizMsgCrypt 加解密（SHA1 验签 + AES-256-CBC + PKCS#7 32 字节块填充）
# =============================================================================


def compute_wecom_signature(token: str, timestamp: str, nonce: str, encrypt_text: str) -> str:
    items = sorted([str(token or ""), str(timestamp or ""), str(nonce or ""), str(encrypt_text or "")])
    return hashlib.sha1("".join(items).encode("utf-8")).hexdigest()


def verify_wecom_signature(
    token: str,
    timestamp: str,
    nonce: str,
    encrypt_text: str,
    msg_signature: str,
) -> bool:
    if not (token and timestamp and nonce and encrypt_text and msg_signature):
        return False
    expected = compute_wecom_signature(token, timestamp, nonce, encrypt_text)
    return hmac.compare_digest(expected, str(msg_signature).strip())


def _decode_aes_key(encoding_aes_key: str) -> bytes:
    raw = str(encoding_aes_key or "").strip()
    if len(raw) != 43:
        raise ValueError("EncodingAESKey 长度必须为 43 位")
    key = base64.b64decode(raw + "=")
    if len(key) != 32:
        raise ValueError("EncodingAESKey 解码后长度必须为 32 字节")
    return key


def encrypt_wecom_message(encoding_aes_key: str, corp_id: str, plaintext: str) -> str:
    """按企业微信标准格式加密文本（主要用于单元测试与自检）。"""
    key = _decode_aes_key(encoding_aes_key)
    iv = key[:16]
    msg_bytes = plaintext.encode("utf-8")
    corp_bytes = str(corp_id or "").encode("utf-8")
    body = b"0123456789abcdef" + struct.pack(">I", len(msg_bytes)) + msg_bytes + corp_bytes
    pad_len = 32 - (len(body) % 32)
    padded = body + bytes([pad_len] * pad_len)
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    enc = cipher.encryptor()
    ct = enc.update(padded) + enc.finalize()
    return base64.b64encode(ct).decode("ascii")


def decrypt_wecom_message(encoding_aes_key: str, corp_id: str, encrypted_b64: str) -> str:
    """按企业微信官方 WXBizMsgCrypt 规范解密消息密文并校验 CorpID。"""
    key = _decode_aes_key(encoding_aes_key)
    iv = key[:16]
    ct = base64.b64decode(str(encrypted_b64 or "").strip())
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    dec = cipher.decryptor()
    plain = dec.update(ct) + dec.finalize()
    if not plain:
        raise ValueError("解密结果为空")
    pad = plain[-1]
    if pad < 1 or pad > 32 or pad > len(plain):
        raise ValueError("PKCS#7 填充非法")
    unpadded = plain[:-pad]
    if len(unpadded) < 20:
        raise ValueError("解密消息头长度不足")
    msg_len = struct.unpack(">I", unpadded[16:20])[0]
    if 20 + msg_len > len(unpadded):
        raise ValueError("解密消息长度越界")
    msg_bytes = unpadded[20 : 20 + msg_len]
    recv_corp_id = unpadded[20 + msg_len :].decode("utf-8", errors="ignore")
    if corp_id and not hmac.compare_digest(recv_corp_id, str(corp_id).strip()):
        raise ValueError("企业微信 CorpID 校验不匹配")
    return msg_bytes.decode("utf-8")


# =============================================================================
# 配置管理（Fernet 加密落库 + 自动兼容读取 QYWX_AM / QYWX_ORIGIN）
# =============================================================================


def _parse_qywx_am(db: Session) -> dict[str, str]:
    notif = get_runtime_notification_config(db, include_wecom_agent_fallback=False)
    origin = str(notif.get("QYWX_ORIGIN") or "").strip().rstrip("/") or _WECOM_DEFAULT_ORIGIN
    raw_am = str(notif.get("QYWX_AM") or "").strip()
    parts = [p.strip() for p in raw_am.split(",")] if raw_am else []
    if len(parts) >= 4 and all(parts[:4]):
        return {
            "corp_id": parts[0],
            "corp_secret": parts[1],
            "agent_id": parts[2],
            "default_touser": parts[3],
            "api_origin": origin,
        }
    return {
        "corp_id": "",
        "corp_secret": "",
        "agent_id": "",
        "default_touser": "",
        "api_origin": origin,
    }


def load_wecom_agent_config(db: Session) -> dict[str, Any]:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == WECOM_AGENT_CONFIG_KEY)
    ).scalars().first()
    raw: dict[str, Any] = {}
    if row and row.config_json:
        try:
            parsed = json.loads(row.config_json)
            if isinstance(parsed, dict):
                raw = parsed
        except Exception as exc:
            logger.debug("parse wecom_agent_config failed: %s", exc)

    qywx = _parse_qywx_am(db)

    def _dec(key: str, fallback: str = "") -> str:
        val = str(raw.get(key) or "").strip()
        if not val:
            return fallback
        try:
            return decrypt_secret(val) or ""
        except Exception as exc:
            logger.warning("decrypt wecom_agent field %s failed: %s", key, exc)
            return ""

    corp_id = str(raw.get("corp_id") or "").strip() or qywx["corp_id"]
    corp_secret = _dec("corp_secret_enc", qywx["corp_secret"])
    agent_id = str(raw.get("agent_id") or "").strip() or qywx["agent_id"]
    token = _dec("token_enc", "")
    encoding_aes_key = _dec("encoding_aes_key_enc", "")
    api_origin = (str(raw.get("api_origin") or "").strip() or qywx["api_origin"] or _WECOM_DEFAULT_ORIGIN).rstrip("/")
    allowed_users = [str(u).strip() for u in (raw.get("allowed_users") or []) if str(u).strip()]
    allow_all_users = bool(raw.get("allow_all_users", False))
    default_touser = str(raw.get("default_touser") or "").strip() or qywx["default_touser"]

    return {
        "enabled": bool(raw.get("enabled", False)),
        "corp_id": corp_id,
        "corp_secret": corp_secret,
        "agent_id": agent_id,
        "token": token,
        "encoding_aes_key": encoding_aes_key,
        "api_origin": api_origin,
        "allowed_users": allowed_users,
        "allow_all_users": allow_all_users,
        "default_touser": default_touser,
        "auto_save_links": bool(raw.get("auto_save_links", True)),
        "inherited_from_notify": bool(qywx["corp_id"] and not str(raw.get("corp_id") or "").strip()),
    }


def mask_wecom_agent_config(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "enabled": bool(cfg.get("enabled")),
        "corp_id": str(cfg.get("corp_id") or ""),
        "agent_id": str(cfg.get("agent_id") or ""),
        "api_origin": str(cfg.get("api_origin") or _WECOM_DEFAULT_ORIGIN),
        "allowed_users": list(cfg.get("allowed_users") or []),
        "allow_all_users": bool(cfg.get("allow_all_users", False)),
        "default_touser": str(cfg.get("default_touser") or ""),
        "auto_save_links": bool(cfg.get("auto_save_links", True)),
        "has_corp_secret": bool(cfg.get("corp_secret")),
        "has_token": bool(cfg.get("token")),
        "has_encoding_aes_key": bool(cfg.get("encoding_aes_key")),
        "corp_secret": "***" if cfg.get("corp_secret") else "",
        "token": "***" if cfg.get("token") else "",
        "encoding_aes_key": "***" if cfg.get("encoding_aes_key") else "",
        "callback_path": "/api/inbound/wecom",
        "inherited_from_notify": bool(cfg.get("inherited_from_notify")),
        "last_callback": get_last_wecom_callback(),
    }


def save_wecom_agent_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == WECOM_AGENT_CONFIG_KEY)
    ).scalars().first()
    stored: dict[str, Any] = {}
    if row and row.config_json:
        try:
            parsed = json.loads(row.config_json)
            if isinstance(parsed, dict):
                stored = parsed
        except Exception as exc:
            logger.debug("parse existing wecom_agent_config failed: %s", exc)

    if "enabled" in payload and payload["enabled"] is not None:
        stored["enabled"] = bool(payload["enabled"])
    if "corp_id" in payload and payload["corp_id"] is not None:
        stored["corp_id"] = str(payload["corp_id"]).strip()
    if "agent_id" in payload and payload["agent_id"] is not None:
        stored["agent_id"] = str(payload["agent_id"]).strip()
    if "default_touser" in payload and payload["default_touser"] is not None:
        stored["default_touser"] = str(payload["default_touser"]).strip()
    if "auto_save_links" in payload and payload["auto_save_links"] is not None:
        stored["auto_save_links"] = bool(payload["auto_save_links"])
    if "api_origin" in payload and payload["api_origin"] is not None:
        origin = str(payload["api_origin"]).strip().rstrip("/") or _WECOM_DEFAULT_ORIGIN
        validate_outbound_url(origin)
        stored["api_origin"] = origin
    if "allowed_users" in payload and payload["allowed_users"] is not None:
        raw_u = payload["allowed_users"]
        if isinstance(raw_u, str):
            stored["allowed_users"] = [x.strip() for x in re.split(r"[\r\n,;，；]+", raw_u) if x.strip()]
        elif isinstance(raw_u, list):
            stored["allowed_users"] = [str(x).strip() for x in raw_u if str(x).strip()]
    if "allow_all_users" in payload and payload["allow_all_users"] is not None:
        stored["allow_all_users"] = bool(payload["allow_all_users"])

    for plain_k, enc_k in (
        ("corp_secret", "corp_secret_enc"),
        ("token", "token_enc"),
        ("encoding_aes_key", "encoding_aes_key_enc"),
    ):
        if plain_k in payload and payload[plain_k] is not None:
            val = str(payload[plain_k]).strip()
            if not val:
                stored[enc_k] = ""
            elif not is_masked_secret_placeholder(val):
                if plain_k == "encoding_aes_key" and len(val) != 43:
                    raise ValueError("EncodingAESKey 必须为 43 位字符")
                stored[enc_k] = encrypt_secret(val)

    data_json = json.dumps(stored, ensure_ascii=False)
    if row is None:
        db.add(SystemConfig(config_key=WECOM_AGENT_CONFIG_KEY, config_json=data_json))
    else:
        row.config_json = data_json
    db.flush()
    merged = load_wecom_agent_config(db)

    # 统一企微应用配置：按需同步凭据到通知设置 QYWX_AM / QYWX_ORIGIN 及 wecom_app 推送开关，消除两处重复填写
    should_sync_notify = bool(payload.get("sync_notify")) or ("notify_enabled" in payload and payload["notify_enabled"] is not None)
    if should_sync_notify:
        from app.services.notifications.settings import update_notification_setting

        notif_cfg = get_runtime_notification_config(db, include_wecom_agent_fallback=False)
        cid = str(merged.get("corp_id") or "").strip()
        sec = str(merged.get("corp_secret") or "").strip()
        aid = str(merged.get("agent_id") or "").strip()
        touser = str(merged.get("default_touser") or "").strip() or "@all"
        origin = str(merged.get("api_origin") or "").strip().rstrip("/")
        if cid and sec and aid:
            notif_cfg["QYWX_AM"] = f"{cid},{sec},{aid},{touser}"
        if origin:
            notif_cfg["QYWX_ORIGIN"] = origin
        if "notify_enabled" in payload and payload["notify_enabled"] is not None:
            ch_map = notif_cfg.get("__channel_enabled")
            ch_map = dict(ch_map) if isinstance(ch_map, dict) else {}
            ch_map["wecom_app"] = bool(payload["notify_enabled"])
            notif_cfg["__channel_enabled"] = ch_map
        update_notification_setting(db, config=notif_cfg)

    return merged


# =============================================================================
# 企业微信应用消息发送（access_token 缓存 + 自动分段防 2048 字节截断）
# =============================================================================


def _get_wecom_access_token(origin: str, corp_id: str, corp_secret: str, timeout: int = 15) -> str:
    cache_key = f"{origin}|{corp_id}|{hashlib.sha256(corp_secret.encode('utf-8')).hexdigest()[:12]}"
    now = time.monotonic()
    with _TOKEN_CACHE_LOCK:
        hit = _TOKEN_CACHE.get(cache_key)
        if hit and now < hit[0]:
            return hit[1]

    validate_outbound_url(origin, resolve_dns=True)
    resp = requests.get(
        f"{origin}/cgi-bin/gettoken",
        params={"corpid": corp_id, "corpsecret": corp_secret},
        timeout=(8, timeout),
        allow_redirects=False,
    )
    resp.raise_for_status()
    data = resp.json() if resp.text else {}
    if not isinstance(data, dict) or int(data.get("errcode") or 0) != 0 or not data.get("access_token"):
        errmsg = str((data or {}).get("errmsg") or "获取企业微信 access_token 失败")
        raise RuntimeError(f"企业微信鉴权失败：{errmsg}")
    token = str(data["access_token"])
    expires_in = max(300, int(data.get("expires_in") or 7200) - 300)
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE[cache_key] = (now + expires_in, token)
    return token


def _chunk_utf8_text(text: str, max_bytes: int = 1800) -> list[str]:
    if not text:
        return [""]
    chunks: list[str] = []
    cur: list[str] = []
    cur_bytes = 0
    for ch in text:
        b = len(ch.encode("utf-8"))
        if cur and cur_bytes + b > max_bytes:
            chunks.append("".join(cur))
            cur = [ch]
            cur_bytes = b
        else:
            cur.append(ch)
            cur_bytes += b
    if cur:
        chunks.append("".join(cur))
    return chunks


def send_wecom_app_text(
    cfg: dict[str, Any],
    *,
    to_user: str,
    content: str,
    timeout: int = 15,
) -> dict[str, Any]:
    origin = str(cfg.get("api_origin") or _WECOM_DEFAULT_ORIGIN).rstrip("/")
    corp_id = str(cfg.get("corp_id") or "").strip()
    corp_secret = str(cfg.get("corp_secret") or "").strip()
    agent_id = str(cfg.get("agent_id") or "").strip()
    if not (corp_id and corp_secret and agent_id):
        raise ValueError("企业微信应用凭据不完整（需填写 CorpID、Secret 与 AgentID）")
    if not to_user:
        raise ValueError("缺少企业微信接收用户 UserID")

    access_token = _get_wecom_access_token(origin, corp_id, corp_secret, timeout=timeout)
    chunks = _chunk_utf8_text(content, max_bytes=1800)
    total = len(chunks)
    for idx, part in enumerate(chunks, 1):
        body_text = f"[{idx}/{total}]\n{part}" if total > 1 else part
        resp = requests.post(
            f"{origin}/cgi-bin/message/send",
            params={"access_token": access_token},
            json={
                "touser": to_user,
                "msgtype": "text",
                "agentid": int(agent_id) if agent_id.isdigit() else agent_id,
                "text": {"content": body_text},
                "safe": 0,
            },
            timeout=(8, timeout),
            allow_redirects=False,
        )
        resp.raise_for_status()
        res_json = resp.json() if resp.text else {}
        if not isinstance(res_json, dict) or int(res_json.get("errcode") or 0) != 0:
            raise RuntimeError(str((res_json or {}).get("errmsg") or f"errcode={res_json.get('errcode')}"))
    return {"ok": True, "chunks": total, "to_user": to_user}


def test_wecom_agent_send(db: Session, *, to_user: str | None = None) -> dict[str, Any]:
    cfg = load_wecom_agent_config(db)
    target_user = str(to_user or cfg.get("default_touser") or "").strip()
    if not target_user:
        return {"ok": False, "message": "请填写测试接收人 UserID（或在默认接收人/通知设置 QYWX_AM 中配置）"}
    try:
        send_wecom_app_text(
            cfg,
            to_user=target_user,
            content="✅ cloudautostrm 企业微信 AI 智能体通道测试成功！现在可直接给本应用发消息调用智能体（如查询追剧任务、媒体库健康、资源搜索等）。",
        )
        return {"ok": True, "message": f"企业微信测试消息已发送至 {target_user}"}
    except Exception as exc:
        return {"ok": False, "message": f"企业微信发送失败：{mask_secrets(str(exc))[:200]}"}


# =============================================================================
# 回调验签、解密与异步处理
# =============================================================================


def verify_wecom_callback_url(
    db: Session,
    *,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    echostr: str,
) -> str:
    cfg = load_wecom_agent_config(db)
    if not (cfg.get("token") and cfg.get("encoding_aes_key") and cfg.get("corp_id")):
        _record_wecom_callback(
            method="GET",
            status="not_configured",
            detail="企微后台发起 URL 校验，但系统尚未完整填写 CorpID / Token / EncodingAESKey",
        )
        raise ValueError("企业微信回调尚未配置 Token / EncodingAESKey / CorpID")
    if not verify_wecom_signature(cfg["token"], timestamp, nonce, echostr, msg_signature):
        _record_wecom_callback(
            method="GET",
            status="signature_failed",
            detail="企微后台 URL 校验签名失败（请核对两边填写的 Token 是否完全一致）",
        )
        raise PermissionError("企业微信回调签名校验失败")
    try:
        plain = decrypt_wecom_message(cfg["encoding_aes_key"], cfg["corp_id"], echostr)
    except Exception as exc:
        _record_wecom_callback(
            method="GET",
            status="decrypt_failed",
            detail=f"企微后台 URL 校验解密失败（请核对 EncodingAESKey 与 CorpID）：{exc}",
        )
        raise
    _record_wecom_callback(
        method="GET",
        status="verified",
        detail="企微后台接收消息服务器 URL 校验通过（SHA1 验签与 AES 解密成功）",
    )
    return plain


def _mark_msg_seen(msg_id: str) -> bool:
    if not msg_id:
        return False
    with _DEDUP_LOCK:
        if msg_id in _SEEN_MSG_SET:
            return True
        if len(_SEEN_MSG_IDS) == _SEEN_MSG_IDS.maxlen:
            old = _SEEN_MSG_IDS.popleft()
            _SEEN_MSG_SET.discard(old)
        _SEEN_MSG_IDS.append(msg_id)
        _SEEN_MSG_SET.add(msg_id)
        return False


def _process_wecom_text_background(cfg: dict[str, Any], from_user: str, content: str, msg_id: str) -> None:
    try:
        with SessionLocal() as db:
            text = content.strip()
            if not text:
                return

            reply_text = ""
            # 1) 重置对话
            if text.lower() in _RESET_CMDS:
                res = run_im_agent_chat(
                    db,
                    channel="wecom",
                    peer_id=from_user,
                    text="你好，请简要介绍你能帮我管理的 cloudautostrm 能力。",
                    reset=True,
                )
                reply_text = "🆕 已开启全新 AI 智能体会话。\n\n" + format_im_agent_reply(res, channel="wecom")
            # 2) 审批指令：同意 <id> / 拒绝 <id>
            elif (m_app := _APPROVE_CMD_RE.match(text)) is not None:
                aid = int(m_app.group(1))
                res = decide_im_agent_approval(db, channel="wecom", peer_id=from_user, approval_id=aid, approve=True)
                reply_text = format_im_agent_reply(res, channel="wecom")
            elif (m_rej := _REJECT_CMD_RE.match(text)) is not None:
                aid = int(m_rej.group(1))
                reason = (m_rej.group(2) or "").strip()
                res = decide_im_agent_approval(
                    db, channel="wecom", peer_id=from_user, approval_id=aid, approve=False, reason=reason
                )
                reply_text = format_im_agent_reply(res, channel="wecom")
            # 3) 直接发送磁力/网盘链接自动转存或离线
            elif cfg.get("auto_save_links") and telegram_capture.extract_resource_links(text):
                cap = telegram_capture.process_captured_message(
                    db,
                    source="wecom_app",
                    chat_id=from_user,
                    chat_title=f"企微({from_user})",
                    message_id=msg_id,
                    text=text,
                    dry_run=False,
                )
                db.commit()
                lines = [f"⚡ 检测到 {cap.get('matched_links', 0)} 条资源链接："]
                for item in (cap.get("results") or [])[:8]:
                    lines.append(f"• [{item.get('drive_type')}] {item.get('title')} → {item.get('message')}")
                reply_text = "\n".join(lines)
            # 4) 默认调用 AI 智能体
            else:
                res = run_im_agent_chat(db, channel="wecom", peer_id=from_user, text=text)
                reply_text = format_im_agent_reply(res, channel="wecom")

            send_wecom_app_text(cfg, to_user=from_user, content=reply_text)
            _record_wecom_callback(
                method="POST",
                status="replied",
                from_user=from_user,
                msg_preview=text,
                detail=f"AI 智能体已处理并成功回推消息给 {from_user}",
            )
            operation_logs.write_operation_log(
                db,
                module="telegram",
                action="wecom_agent",
                status="success",
                trigger="webhook",
                target_type="wecom_user",
                target_id=from_user,
                target_name=f"企业微信({from_user})",
                summary=f"企微智能体已回复（消息：{text[:40]}）",
            )
            db.commit()
    except Exception as exc:
        safe = mask_secrets(str(exc))[:240]
        logger.warning("wecom agent background process failed user=%s err=%s", from_user, safe)
        _record_wecom_callback(
            method="POST",
            status="reply_failed",
            from_user=from_user,
            msg_preview=content.strip(),
            detail=f"AI 处理或回推企微失败：{safe}",
        )
        try:
            with SessionLocal() as err_db:
                operation_logs.write_operation_log(
                    err_db,
                    module="telegram",
                    action="wecom_agent",
                    status="failed",
                    trigger="webhook",
                    target_type="wecom_user",
                    target_id=from_user,
                    target_name=f"企业微信({from_user})",
                    summary=f"企微智能体处理/回推失败：{safe[:160]}",
                )
                err_db.commit()
        except Exception as log_exc:
            logger.debug("wecom failure operation_log write failed: %s", log_exc)
        try:
            send_wecom_app_text(cfg, to_user=from_user, content=f"❌ 处理失败：{safe}")
        except Exception as send_exc:
            logger.warning("wecom error reply send failed user=%s err=%s", from_user, mask_secrets(str(send_exc))[:200])


def handle_wecom_callback_post(
    db: Session,
    *,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    body_xml: str,
    sync_for_test: bool = False,
) -> dict[str, Any]:
    """校验并解密企业微信加密 XML，去重后异步调用 AI 智能体并立即返回 success。"""
    cfg = load_wecom_agent_config(db)
    if not cfg.get("enabled"):
        logger.warning("wecom callback ignored: wecom_agent_config is disabled")
        _record_wecom_callback(
            method="POST",
            status="disabled",
            detail="收到企微消息回调，但「双向 AI 对话」开关未开启，已忽略",
        )
        return {"ok": False, "action": "disabled", "message": "企业微信智能体回调未启用"}
    if not (cfg.get("token") and cfg.get("encoding_aes_key") and cfg.get("corp_id")):
        logger.warning("wecom callback ignored: missing token/encoding_aes_key/corp_id")
        _record_wecom_callback(
            method="POST",
            status="not_configured",
            detail="收到企微消息回调，但 CorpID / Token / EncodingAESKey 未填写完整",
        )
        return {"ok": False, "action": "not_configured", "message": "企业微信回调凭据不完整"}

    try:
        outer = ET.fromstring(body_xml or "")
        enc_el = outer.find("Encrypt")
        encrypt_text = (enc_el.text or "").strip() if enc_el is not None else ""
    except Exception as exc:
        _record_wecom_callback(method="POST", status="bad_xml", detail=f"解析加密 XML 失败：{exc}")
        raise ValueError(f"解析企业微信加密 XML 失败：{exc}") from exc

    if not verify_wecom_signature(cfg["token"], timestamp, nonce, encrypt_text, msg_signature):
        _record_wecom_callback(
            method="POST",
            status="signature_failed",
            detail="消息签名校验失败（请核对两边 Token 是否一致）",
        )
        raise PermissionError("企业微信消息签名校验失败")

    inner_xml = decrypt_wecom_message(cfg["encoding_aes_key"], cfg["corp_id"], encrypt_text)
    inner = ET.fromstring(inner_xml)
    msg_type = (inner.findtext("MsgType") or "").strip().lower()
    from_user = (inner.findtext("FromUserName") or "").strip()
    content = (inner.findtext("Content") or "").strip()
    msg_id = (inner.findtext("MsgId") or "").strip()
    create_time = (inner.findtext("CreateTime") or "").strip()

    # 支持企业微信自定义菜单点击事件（MsgType=event, Event=click, EventKey=...）
    if msg_type == "event":
        event_name = (inner.findtext("Event") or "").strip().lower()
        event_key = (inner.findtext("EventKey") or "").strip()
        if event_name == "click" and event_key and from_user:
            content = WECOM_MENU_EVENT_PROMPTS.get(event_key, event_key)
            msg_id = msg_id or f"event:{from_user}:{create_time}:{event_key}"
        else:
            _record_wecom_callback(
                method="POST",
                status="ignored",
                from_user=from_user,
                detail=f"收到企业微信事件（Event={event_name or 'unknown'}），非菜单点击，已忽略",
            )
            return {"ok": True, "action": "ignored", "msg_type": msg_type, "event": event_name}
    elif msg_type != "text" or not content or not from_user:
        _record_wecom_callback(
            method="POST",
            status="ignored",
            from_user=from_user,
            detail=f"收到非文本或空消息（MsgType={msg_type or 'unknown'}），已忽略",
        )
        return {"ok": True, "action": "ignored", "msg_type": msg_type}

    allowed = [str(u).strip() for u in (cfg.get("allowed_users") or []) if str(u).strip()]
    allowed_lower = {u.lower() for u in allowed}
    allow_all = bool(cfg.get("allow_all_users", False))
    if not allow_all and (not allowed_lower or from_user.lower() not in allowed_lower):
        detail = (
            f"用户 {from_user} 未在白名单中且未勾选「允许所有企业成员」（当前白名单 {len(allowed)} 人），消息已安全拦截"
        )
        logger.warning("wecom user %s rejected by whitelist (allowed_count=%d allow_all=%s)", from_user, len(allowed), allow_all)
        _record_wecom_callback(
            method="POST",
            status="forbidden_user",
            from_user=from_user,
            msg_preview=content,
            detail=detail,
        )
        try:
            operation_logs.write_operation_log(
                db,
                module="telegram",
                action="wecom_agent",
                status="failed",
                trigger="webhook",
                target_type="wecom_user",
                target_id=from_user,
                target_name=f"企业微信({from_user})",
                summary=detail[:200],
            )
            db.commit()
        except Exception as log_exc:
            logger.debug("wecom whitelist log write failed: %s", log_exc)
        return {"ok": True, "action": "forbidden_user", "from_user": from_user}

    if _mark_msg_seen(msg_id):
        return {"ok": True, "action": "duplicate", "msg_id": msg_id}

    _record_wecom_callback(
        method="POST",
        status="queued",
        from_user=from_user,
        msg_preview=content,
        detail=f"已收到 {from_user} 的消息，正在调用 AI 智能体处理...",
    )
    if sync_for_test:
        _process_wecom_text_background(cfg, from_user, content, msg_id)
    else:
        threading.Thread(
            target=_process_wecom_text_background,
            args=(cfg, from_user, content, msg_id),
            name=f"wecom-agent-{msg_id or 'msg'}",
            daemon=True,
        ).start()
    return {"ok": True, "action": "queued", "from_user": from_user, "msg_id": msg_id}


# =============================================================================
# 企业微信自建应用自定义菜单管理（/cgi-bin/menu/create|get|delete）
# =============================================================================


def _require_wecom_menu_creds(cfg: dict[str, Any]) -> tuple[str, str, str, str]:
    origin = str(cfg.get("api_origin") or _WECOM_DEFAULT_ORIGIN).rstrip("/")
    corp_id = str(cfg.get("corp_id") or "").strip()
    corp_secret = str(cfg.get("corp_secret") or "").strip()
    agent_id = str(cfg.get("agent_id") or "").strip()
    if not (corp_id and corp_secret and agent_id):
        raise ValueError("请先填写并保存企业微信应用的 CorpID、AgentId 与 Secret")
    return origin, corp_id, corp_secret, agent_id


def _load_wecom_menu_snapshot(db: Session) -> tuple[list[dict[str, Any]] | None, str | None]:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == WECOM_AGENT_CONFIG_KEY)
    ).scalars().first()
    if not row or not row.config_json:
        return None, None
    try:
        parsed = json.loads(row.config_json)
        if not isinstance(parsed, dict):
            return None, None
        buttons = parsed.get("last_synced_menu_buttons")
        synced_at = str(parsed.get("last_synced_menu_at") or "").strip() or None
        if isinstance(buttons, list) and buttons:
            return buttons, synced_at
    except Exception as exc:
        logger.debug("parse wecom menu snapshot failed: %s", exc)
    return None, None


def _save_wecom_menu_snapshot(db: Session, buttons: list[dict[str, Any]] | None) -> str | None:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == WECOM_AGENT_CONFIG_KEY)
    ).scalars().first()
    stored: dict[str, Any] = {}
    if row and row.config_json:
        try:
            parsed = json.loads(row.config_json)
            if isinstance(parsed, dict):
                stored = parsed
        except Exception as exc:
            logger.debug("parse existing wecom_agent_config for menu snapshot failed: %s", exc)
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z") if buttons else None
    if buttons:
        stored["last_synced_menu_buttons"] = buttons
        stored["last_synced_menu_at"] = now_iso
    else:
        stored.pop("last_synced_menu_buttons", None)
        stored.pop("last_synced_menu_at", None)
    data_json = json.dumps(stored, ensure_ascii=False)
    if row is None:
        db.add(SystemConfig(config_key=WECOM_AGENT_CONFIG_KEY, config_json=data_json))
    else:
        row.config_json = data_json
    db.commit()
    return now_iso


def get_wecom_agent_menu(db: Session) -> dict[str, Any]:
    """返回内置默认菜单模板、本地最近同步快照及当前企业微信应用线上的自定义菜单。"""
    cfg = load_wecom_agent_config(db)
    local_synced_buttons, local_synced_at = _load_wecom_menu_snapshot(db)
    remote_buttons: list[dict[str, Any]] | None = None
    remote_error: str | None = None
    remote_unsupported = False
    remote_note: str | None = None
    if cfg.get("corp_id") and cfg.get("corp_secret") and cfg.get("agent_id"):
        try:
            origin, corp_id, corp_secret, agent_id = _require_wecom_menu_creds(cfg)
            access_token = _get_wecom_access_token(origin, corp_id, corp_secret)
            resp = requests.get(
                f"{origin}/cgi-bin/menu/get",
                params={"access_token": access_token, "agentid": agent_id},
                timeout=(8, 15),
                allow_redirects=False,
            )
            if resp.status_code == 404:
                remote_unsupported = True
                remote_note = "当前企业微信 API 代理未转发 /cgi-bin/menu/get（常见于 MoviePilot 类代理），不影响下方「一键同步默认菜单」下发。"
            else:
                resp.raise_for_status()
                data = resp.json() if resp.text else {}
                if isinstance(data, dict):
                    errcode = int(data.get("errcode") or 0)
                    if errcode == 0 and isinstance(data.get("button"), list):
                        remote_buttons = data["button"]
                    elif errcode in (46003, 60011):  # 菜单不存在属正常空态
                        remote_buttons = []
                    else:
                        remote_error = mask_secrets(str(data.get("errmsg") or f"errcode={errcode}"))[:200]
        except Exception as exc:
            remote_error = mask_secrets(str(exc))[:200]
    return {
        "ok": True,
        "default_buttons": DEFAULT_WECOM_MENU_BUTTONS,
        "remote_buttons": remote_buttons,
        "remote_error": remote_error,
        "remote_unsupported": remote_unsupported,
        "remote_note": remote_note,
        "local_synced_buttons": local_synced_buttons,
        "local_synced_at": local_synced_at,
    }


def sync_wecom_agent_menu(db: Session, *, buttons: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """将默认或自定义菜单下发同步至企业微信自建应用底部菜单栏。"""
    cfg = load_wecom_agent_config(db)
    origin, corp_id, corp_secret, agent_id = _require_wecom_menu_creds(cfg)
    target_buttons = buttons if (isinstance(buttons, list) and len(buttons) > 0) else DEFAULT_WECOM_MENU_BUTTONS
    if len(target_buttons) > 3:
        raise ValueError("企业微信自定义菜单最多支持 3 个一级菜单")
    access_token = _get_wecom_access_token(origin, corp_id, corp_secret)
    resp = requests.post(
        f"{origin}/cgi-bin/menu/create",
        params={"access_token": access_token, "agentid": agent_id},
        json={"button": target_buttons},
        timeout=(8, 15),
        allow_redirects=False,
    )
    if resp.status_code == 404:
        raise RuntimeError("当前企业微信 API 代理未转发 /cgi-bin/menu/create，请在代理端放开 /cgi-bin/menu/create 或 /cgi-bin/ 转发后重试。")
    resp.raise_for_status()
    data = resp.json() if resp.text else {}
    if not isinstance(data, dict) or int(data.get("errcode") or 0) != 0:
        errmsg = mask_secrets(str((data or {}).get("errmsg") or f"errcode={(data or {}).get('errcode')}"))[:200]
        raise RuntimeError(f"同步企业微信菜单失败：{errmsg}")
    synced_at = _save_wecom_menu_snapshot(db, target_buttons)
    return {
        "ok": True,
        "buttons": target_buttons,
        "synced_at": synced_at,
        "message": f"已成功同步 {len(target_buttons)} 组自定义菜单至企业微信应用（若微信端未立即刷新，退出应用聊天窗口重新进入即可看到）",
    }


def delete_wecom_agent_menu(db: Session) -> dict[str, Any]:
    """清空企业微信自建应用的自定义菜单。"""
    cfg = load_wecom_agent_config(db)
    origin, corp_id, corp_secret, agent_id = _require_wecom_menu_creds(cfg)
    access_token = _get_wecom_access_token(origin, corp_id, corp_secret)
    resp = requests.get(
        f"{origin}/cgi-bin/menu/delete",
        params={"access_token": access_token, "agentid": agent_id},
        timeout=(8, 15),
        allow_redirects=False,
    )
    if resp.status_code == 404:
        raise RuntimeError("当前企业微信 API 代理未转发 /cgi-bin/menu/delete（常见于 MoviePilot 类代理），无法通过该代理清空菜单；请在代理端放开该路径转发，或前往企业微信后台关闭自定义菜单。")
    resp.raise_for_status()
    data = resp.json() if resp.text else {}
    errcode = int((data or {}).get("errcode") or 0) if isinstance(data, dict) else -1
    if errcode not in (0, 46003):
        errmsg = mask_secrets(str((data or {}).get("errmsg") or f"errcode={errcode}"))[:200]
        raise RuntimeError(f"清空企业微信菜单失败：{errmsg}")
    _save_wecom_menu_snapshot(db, None)
    return {"ok": True, "message": "已清空企业微信应用自定义菜单"}
