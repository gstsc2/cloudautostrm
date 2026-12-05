"""v2.29.0 AI 智能体（Agent）ReAct 执行引擎、会话管理与三档分级审批闭环。"""

from __future__ import annotations

from datetime import datetime, timezone
import base64
import binascii
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
import uuid
from typing import Any

import requests
from sqlalchemy import delete, desc, select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted
from app.core.deps import CurrentUser
from app.core.errors import bad_request, forbidden, not_found
from app.models.ai_agent import AgentActionApproval, AgentMessage, AgentSession
from app.services import audit
from app.services.ai_agent.config import AgentConfig, load_agent_config
from app.services.ai_agent.tools import (
    TOOL_MAP,
    execute_tool,
    get_openai_tools_for_user,
    has_tool_permission,
    truncate_tool_output,
)

logger = logging.getLogger(__name__)

_MAX_HISTORY_MESSAGES = 30
_MAX_CHAT_IMAGES = 3
_MAX_CHAT_IMAGE_BYTES = 4 * 1024 * 1024  # 单张解码上限 4 MiB 防 OOM
_MAX_META_JSON_BYTES = 48 * 1024  # 严格 < MySQL 8.0 TEXT 64 KiB 上限，避免 DataError 1406
_DATA_IMAGE_URI_RE = re.compile(
    r"^data:(image/(?:png|jpeg|jpg|webp|gif));base64,([A-Za-z0-9+/=\s]+)$",
    re.I,
)
_UPLOAD_FILENAME_RE = re.compile(r"^[a-f0-9]{32}\.(?:png|jpg|jpeg|webp|gif)$")
_MIME_TO_EXT: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_EXT_TO_MIME: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}
_JSON_TOOL_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def resolve_agent_uploads_dir() -> Path:
    from app.core.settings import settings

    return Path(settings.resolved_app_data_dir) / "agent_uploads"


def save_chat_images_to_disk(session_id: int, cleaned_images: list[str]) -> list[dict[str, Any]]:
    """v2.42.1 (Major-4): 将校验通过的 base64 图片落盘至 data/agent_uploads/<session_id>/，
    AgentMessage.meta_json 仅存轻量引用元数据（严格 < 48 KB），彻底规避 MySQL TEXT 64KB 爆列与 SQLite 膨胀。
    """
    if not cleaned_images:
        return []
    session_dir = resolve_agent_uploads_dir() / str(int(session_id))
    session_dir.mkdir(parents=True, exist_ok=True)
    refs: list[dict[str, Any]] = []
    for uri in cleaned_images:
        m = _DATA_IMAGE_URI_RE.match(uri)
        if not m:
            continue
        mime = m.group(1).lower()
        if mime == "image/jpg":
            mime = "image/jpeg"
        ext = _MIME_TO_EXT.get(mime, "png")
        raw = base64.b64decode(m.group(2), validate=True)
        fname = f"{uuid.uuid4().hex}.{ext}"
        fpath = session_dir / fname
        fpath.write_bytes(raw)
        try:
            os.chmod(fpath, 0o600)
        except OSError as exc:
            logger.debug("agent_uploads chmod skipped path=%s: %s", fpath, exc)
        refs.append({"file": fname, "mime": mime, "bytes": len(raw)})
    return refs


def read_agent_upload_file(
    db: Session,
    current: CurrentUser,
    *,
    session_id: int,
    filename: str,
) -> tuple[bytes, str]:
    """鉴权并校验会话归属后读取用户上传的图片附件。"""
    from app.core.net_safety import is_path_within

    _get_owned_session(db, current, session_id)
    clean_name = str(filename or "").strip()
    if not _UPLOAD_FILENAME_RE.match(clean_name):
        raise not_found("AI_AGENT_UPLOAD_NOT_FOUND", "图片附件不存在")
    base_dir = resolve_agent_uploads_dir() / str(int(session_id))
    target = base_dir / clean_name
    if not target.is_file() or target.is_symlink() or not is_path_within(target, base_dir, strict_child=True):
        raise not_found("AI_AGENT_UPLOAD_NOT_FOUND", "图片附件不存在或已被清理")
    ext = clean_name.rsplit(".", 1)[-1].lower()
    return target.read_bytes(), _EXT_TO_MIME.get(ext, "application/octet-stream")


def cleanup_session_uploads(session_id: int) -> None:
    """删除会话时同步清理对应磁盘图片附件目录。"""
    session_dir = resolve_agent_uploads_dir() / str(int(session_id))
    if session_dir.is_dir():
        try:
            shutil.rmtree(session_dir, ignore_errors=True)
        except OSError as exc:
            logger.debug("cleanup_session_uploads skipped session=%s: %s", session_id, exc)


def purge_expired_agent_uploads(*, retention_days: int = 30, dry_run: bool = False) -> int:
    """按保留期清理过期的 AI 多模态图片附件（并清理空会话目录）。"""
    root = resolve_agent_uploads_dir()
    if not root.is_dir():
        return 0
    cutoff = time.time() - max(1, int(retention_days)) * 86400
    removed = 0
    for session_dir in list(root.iterdir()):
        if not session_dir.is_dir() or session_dir.is_symlink():
            continue
        for fpath in list(session_dir.iterdir()):
            if not fpath.is_file() or fpath.is_symlink():
                continue
            try:
                if fpath.stat().st_mtime < cutoff:
                    if not dry_run:
                        fpath.unlink(missing_ok=True)
                    removed += 1
            except OSError as exc:
                logger.debug("purge_expired_agent_uploads stat/unlink skipped %s: %s", fpath, exc)
        if not dry_run:
            try:
                if not any(session_dir.iterdir()):
                    session_dir.rmdir()
            except OSError as exc:
                logger.debug("purge_expired_agent_uploads rmdir skipped %s: %s", session_dir, exc)
    return removed


def validate_chat_images(raw_images: list[str] | None) -> list[str]:
    """v2.41.3: 严格校验用户上传的 base64 图片（白名单 MIME + 解码体积 ≤ 4 MiB + 最多 3 张）。"""
    if not raw_images:
        return []
    if not isinstance(raw_images, list):
        raise bad_request("VALIDATION_ERROR", "images 参数格式无效")
    if len(raw_images) > _MAX_CHAT_IMAGES:
        raise bad_request("VALIDATION_ERROR", f"单条消息最多附带 {_MAX_CHAT_IMAGES} 张图片")
    cleaned: list[str] = []
    for idx, item in enumerate(raw_images, 1):
        uri = str(item or "").strip()
        if not uri:
            continue
        m = _DATA_IMAGE_URI_RE.match(uri)
        if not m:
            raise bad_request(
                "VALIDATION_ERROR",
                f"第 {idx} 张图片格式不受支持，仅允许 PNG / JPG / WEBP / GIF 图片",
            )
        mime = m.group(1).lower()
        if mime == "image/jpg":
            mime = "image/jpeg"
        b64_compact = re.sub(r"\s+", "", m.group(2))
        if len(b64_compact) > int(_MAX_CHAT_IMAGE_BYTES * 4 / 3) + 16:
            raise bad_request("VALIDATION_ERROR", f"第 {idx} 张图片超过 4 MB 上限，请压缩后再试")
        try:
            decoded = base64.b64decode(b64_compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise bad_request("VALIDATION_ERROR", f"第 {idx} 张图片编码损坏，无法解析") from exc
        if not decoded:
            raise bad_request("VALIDATION_ERROR", f"第 {idx} 张图片内容为空")
        if len(decoded) > _MAX_CHAT_IMAGE_BYTES:
            raise bad_request("VALIDATION_ERROR", f"第 {idx} 张图片超过 4 MB 上限，请压缩后再试")
        cleaned.append(f"data:{mime};base64,{b64_compact}")
    return cleaned


def _resolve_multimodal_model(db: Session, cfg: AgentConfig, *, has_images: bool) -> str:
    """带图消息优先使用已配置的视觉模型（vision_model），未单独配置则沿用当前会话模型。"""
    if not has_images:
        return cfg.effective_model
    try:
        from app.services.monitor_organize.ai_provider import load_ai_config

        shared = load_ai_config(db)
        vm = str(getattr(shared, "vision_model", "") or "").strip()
        if vm and (cfg.use_shared_ai_config or cfg.effective_source == "shared_ai"):
            return vm
    except Exception as exc:
        logger.debug("解析共享 vision_model 失败，回落当前模型: %s", exc)
    return cfg.effective_model


def _utc_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except Exception as exc:
        logger.debug("解析 Agent JSON 字段失败，回退默认值: %s", exc)
        return fallback


def _serialize_session(row: AgentSession, *, pending_count: int = 0) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "title": str(row.title or "新对话"),
        "pending_approvals": int(pending_count),
        "created_at": _utc_iso(row.created_at),
        "updated_at": _utc_iso(row.updated_at),
    }


def _serialize_message(row: AgentMessage) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "session_id": int(row.session_id),
        "role": str(row.role),
        "content": row.content or "",
        "tool_calls": _safe_json_loads(row.tool_calls_json, None),
        "tool_name": row.tool_name,
        "tool_call_id": row.tool_call_id,
        "meta": _safe_json_loads(row.meta_json, None),
        "created_at": _utc_iso(row.created_at),
    }


_SENSITIVE_APPROVAL_TOOLS = frozenset(
    {"update_notification_config", "update_wecom_agent_config", "manage_drive_account"}
)
_SENSITIVE_ARG_KEYWORDS = (
    "secret",
    "token",
    "password",
    "passwd",
    "pwd",
    "key",
    "qywx_am",
    "cookie",
    "authorization",
    "aes",
)


def _has_sensitive_arg(value: Any) -> bool:
    if isinstance(value, dict):
        for k, v in value.items():
            kl = str(k or "").strip().lower()
            if isinstance(v, (dict, list)):
                if _has_sensitive_arg(v):
                    return True
            elif any(kw in kl for kw in _SENSITIVE_ARG_KEYWORDS):
                sv = str(v or "").strip()
                if sv and sv != "***":
                    return True
        return False
    if isinstance(value, list):
        return any(_has_sensitive_arg(item) for item in value)
    return False


def _mask_approval_args(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            kl = str(k or "").strip().lower()
            if isinstance(v, (dict, list)):
                out[k] = _mask_approval_args(v)
            elif any(kw in kl for kw in _SENSITIVE_ARG_KEYWORDS) and str(v or "").strip():
                out[k] = "***"
            else:
                out[k] = v
        return out
    if isinstance(value, list):
        return [_mask_approval_args(item) for item in value]
    return value


def _mask_tool_calls_for_storage(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """落库 AgentMessage.tool_calls_json 前统一脱敏所有敏感参数，严禁明文 Secret/Token 进入消息表。"""
    masked: list[dict[str, Any]] = []
    for tc in calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = str(fn.get("name") or "").strip()
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            parsed = _safe_json_loads(raw_args, None)
            if isinstance(parsed, (dict, list)):
                safe_args_str = json.dumps(_mask_approval_args(parsed), ensure_ascii=False)
            elif name in _SENSITIVE_APPROVAL_TOOLS and raw_args.strip():
                safe_args_str = "{}"
            else:
                safe_args_str = raw_args
        elif isinstance(raw_args, (dict, list)):
            safe_args_str = json.dumps(_mask_approval_args(raw_args), ensure_ascii=False)
        else:
            safe_args_str = "{}"
        masked.append(
            {
                "id": str(tc.get("id") or ""),
                "type": str(tc.get("type") or "function"),
                "function": {"name": name, "arguments": safe_args_str},
            }
        )
    return masked


def _encode_approval_args_for_storage(tool_name: str, args: dict[str, Any]) -> str:
    """待审批参数若涉及敏感工具或敏感键，使用 Fernet 加密落库（避免 pending 态明文泄露）。"""
    raw_json = json.dumps(args or {}, ensure_ascii=False)
    if str(tool_name or "") in _SENSITIVE_APPROVAL_TOOLS or _has_sensitive_arg(args):
        enc = encrypt_secret(raw_json)
        return str(enc or raw_json)
    return raw_json


def _decode_approval_args_from_storage(raw: str | None) -> dict[str, Any]:
    """透明读取审批参数：自动解密 enc:v1: 密文，并向后兼容历史明文 JSON。"""
    if not raw:
        return {}
    text = str(raw)
    if is_encrypted(text):
        decrypted = decrypt_secret(text, table="agent_action_approvals", field="arguments_json")
        if not decrypted:
            return {}
        text = str(decrypted)
    parsed = _safe_json_loads(text, {})
    return parsed if isinstance(parsed, dict) else {}


def sanitize_legacy_agent_secrets(db: Session) -> dict[str, int]:
    """启动期幂等清洗历史存量表中的未脱敏工具参数与待审批凭据（零数据库迁移）。"""
    messages_masked = 0
    approvals_encrypted = 0
    approvals_masked = 0

    msg_rows = (
        db.execute(select(AgentMessage).where(AgentMessage.tool_calls_json.is_not(None)))
        .scalars()
        .all()
    )
    for row in msg_rows:
        parsed = _safe_json_loads(row.tool_calls_json, None)
        if not isinstance(parsed, list) or not parsed:
            continue
        masked_calls = _mask_tool_calls_for_storage(parsed)
        new_json = json.dumps(masked_calls, ensure_ascii=False)
        if new_json != str(row.tool_calls_json or ""):
            row.tool_calls_json = new_json
            messages_masked += 1

    ap_rows = (
        db.execute(select(AgentActionApproval).where(AgentActionApproval.arguments_json.is_not(None)))
        .scalars()
        .all()
    )
    for ap in ap_rows:
        raw = str(ap.arguments_json or "")
        if not raw or is_encrypted(raw):
            continue
        parsed_args = _safe_json_loads(raw, None)
        if not isinstance(parsed_args, dict) or not _has_sensitive_arg(parsed_args):
            continue
        if str(ap.status or "") == "pending":
            ap.arguments_json = _encode_approval_args_for_storage(str(ap.tool_name or ""), parsed_args)
            approvals_encrypted += 1
        else:
            ap.arguments_json = json.dumps(_mask_approval_args(parsed_args), ensure_ascii=False)
            approvals_masked += 1

    if messages_masked or approvals_encrypted or approvals_masked:
        db.flush()
    return {
        "messages_masked": messages_masked,
        "approvals_encrypted": approvals_encrypted,
        "approvals_masked": approvals_masked,
    }


def _serialize_approval(row: AgentActionApproval) -> dict[str, Any]:
    raw_args = _decode_approval_args_from_storage(row.arguments_json)
    safe_args = _mask_approval_args(raw_args)
    return {
        "id": int(row.id),
        "session_id": int(row.session_id),
        "tool_call_id": str(row.tool_call_id),
        "tool_name": str(row.tool_name),
        "risk_level": str(row.risk_level),
        "title": str(row.title),
        "summary": row.summary or "",
        "arguments": safe_args,
        "status": str(row.status),
        "result": _safe_json_loads(row.result_json, None),
        "decided_at": _utc_iso(row.decided_at),
        "created_at": _utc_iso(row.created_at),
    }


# =============================================================================
# 会话 CRUD
# =============================================================================


def list_sessions(db: Session, current: CurrentUser, *, limit: int = 40) -> list[dict[str, Any]]:
    uid = int(current.user.id)
    rows = (
        db.execute(
            select(AgentSession)
            .where(AgentSession.user_id == uid)
            .order_by(desc(AgentSession.updated_at), desc(AgentSession.id))
            .limit(max(1, min(100, int(limit))))
        )
        .scalars()
        .all()
    )
    if not rows:
        return []
    session_ids = [int(r.id) for r in rows]
    pending_rows = (
        db.execute(
            select(AgentActionApproval.session_id).where(
                AgentActionApproval.session_id.in_(session_ids),
                AgentActionApproval.status == "pending",
            )
        )
        .scalars()
        .all()
    )
    pending_map: dict[int, int] = {}
    for sid in pending_rows:
        pending_map[int(sid)] = pending_map.get(int(sid), 0) + 1
    return [_serialize_session(r, pending_count=pending_map.get(int(r.id), 0)) for r in rows]


def create_session(db: Session, current: CurrentUser, *, title: str | None = None) -> dict[str, Any]:
    clean_title = str(title or "").strip()[:180] or "新对话"
    row = AgentSession(user_id=int(current.user.id), title=clean_title)
    db.add(row)
    db.flush()
    db.commit()
    db.refresh(row)
    return _serialize_session(row, pending_count=0)


def _get_owned_session(db: Session, current: CurrentUser, session_id: int) -> AgentSession:
    row = db.get(AgentSession, int(session_id))
    if row is None or int(row.user_id) != int(current.user.id):
        raise not_found("AI_AGENT_SESSION_NOT_FOUND", f"智能体会话 #{session_id} 不存在")
    return row


def get_session_detail(db: Session, current: CurrentUser, session_id: int) -> dict[str, Any]:
    sess = _get_owned_session(db, current, session_id)
    msgs = (
        db.execute(
            select(AgentMessage)
            .where(AgentMessage.session_id == int(sess.id))
            .order_by(AgentMessage.id.asc())
        )
        .scalars()
        .all()
    )
    approvals = (
        db.execute(
            select(AgentActionApproval)
            .where(AgentActionApproval.session_id == int(sess.id))
            .order_by(AgentActionApproval.id.asc())
        )
        .scalars()
        .all()
    )
    pending_count = sum(1 for a in approvals if a.status == "pending")
    return {
        "session": _serialize_session(sess, pending_count=pending_count),
        "messages": [_serialize_message(m) for m in msgs],
        "approvals": [_serialize_approval(a) for a in approvals],
    }


def delete_session(db: Session, current: CurrentUser, session_id: int) -> dict[str, Any]:
    sess = _get_owned_session(db, current, session_id)
    sid = int(sess.id)
    db.execute(delete(AgentActionApproval).where(AgentActionApproval.session_id == sid))
    db.execute(delete(AgentMessage).where(AgentMessage.session_id == sid))
    db.delete(sess)
    db.commit()
    cleanup_session_uploads(sid)
    return {"ok": True, "deleted_session_id": sid}


# =============================================================================
# LLM 调用与 ReAct 编排
# =============================================================================


def _build_system_prompt(cfg: AgentConfig, *, fallback_json_mode: bool = False, tools_schema: list[dict[str, Any]] | None = None) -> str:
    base = (
        "你是 cloudautostrm 的内置 AI 运维与媒体库智能体助手，可以通过调用系统工具直接帮助用户管理与操作整个项目。\n"
        "核心行为准则：\n"
        "1. 严禁编造网盘路径、任务 ID、账号名或检查结果；不确定时先调用只读查询工具核实。\n"
        "2. 对于重命名（library_repair / renumber）、整理（monitor_organize）、跨盘搬运（migrate）或删除（delete_library_media），优先先执行 dry_run=true / preview 预览给用户看清楚影响范围，再在用户确认后执行真实变更。\n"
        "3. 系统内置三档安全闸门：只读工具会自动执行；中危/高危工具在需要确认时会被系统自动挂起并弹出确认卡片，此时请简洁明了地提示用户核对卡片并点击「批准执行」。\n"
        "4. 用简洁、结构化的中文回复，重点数据（文件数、体积、状态、耗时、报错原因）清晰列出。"
    )
    if cfg.system_prompt_extra:
        base += f"\n\n用户补充偏好：\n{cfg.system_prompt_extra}"
    if fallback_json_mode and tools_schema:
        tool_briefs = [
            f"- {t['function']['name']}: {t['function']['description']} | params={json.dumps(t['function']['parameters'], ensure_ascii=False)}"
            for t in tools_schema
        ]
        base += (
            "\n\n【工具调用兼容协议】当前模型网关不支持原生 Function Calling。若需调用工具，请只输出一个 ```json 代码块，格式为："
            '{"tool_call": {"name": "工具名", "arguments": {}}}\n'
            "可用工具列表：\n" + "\n".join(tool_briefs)
        )
    return base


def _build_openai_messages(
    db: Session,
    session_id: int,
    system_prompt: str,
    *,
    include_tool_roles: bool = True,
    attach_images_for_msg_id: int | None = None,
    active_images: list[str] | None = None,
) -> list[dict[str, Any]]:
    rows = (
        db.execute(
            select(AgentMessage)
            .where(AgentMessage.session_id == int(session_id))
            .order_by(AgentMessage.id.desc())
            .limit(_MAX_HISTORY_MESSAGES)
        )
        .scalars()
        .all()
    )
    rows.reverse()
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for row in rows:
        role = str(row.role)
        meta = _safe_json_loads(row.meta_json, {}) or {}
        if role == "assistant" and isinstance(meta, dict) and meta.get("awaiting_approval"):
            # UI 提示气泡不送入 LLM 上下文，保证 tool 消息严格紧跟带 tool_calls 的 assistant 消息
            continue
        if role == "user":
            user_text = row.content or ""
            # 仅当前轮携带真实图片 base64，历史轮次不重复传大图防止 Token 暴涨
            if attach_images_for_msg_id is not None and int(row.id) == int(attach_images_for_msg_id) and active_images:
                parts: list[dict[str, Any]] = [{"type": "text", "text": user_text or "请帮我分析这张图片。"}]
                for img_uri in active_images:
                    parts.append({"type": "image_url", "image_url": {"url": img_uri}})
                messages.append({"role": "user", "content": parts})
            else:
                hist_img_cnt = int(meta.get("image_count") or 0) if isinstance(meta, dict) else 0
                if hist_img_cnt > 0:
                    user_text = f"{user_text}\n[附带了 {hist_img_cnt} 张历史图片]" if user_text else f"[附带了 {hist_img_cnt} 张历史图片]"
                messages.append({"role": "user", "content": user_text})
        elif role == "assistant":
            tc = _safe_json_loads(row.tool_calls_json, None)
            if include_tool_roles and isinstance(tc, list) and tc:
                messages.append(
                    {
                        "role": "assistant",
                        "content": row.content or "",
                        "tool_calls": tc,
                    }
                )
            else:
                messages.append({"role": "assistant", "content": row.content or ""})
        elif role == "tool":
            if include_tool_roles and row.tool_call_id:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(row.tool_call_id),
                        "name": str(row.tool_name or "tool"),
                        "content": row.content or "{}",
                    }
                )
            else:
                messages.append(
                    {
                        "role": "user",
                        "content": f"[工具 `{row.tool_name or 'tool'}` 执行结果]\n{row.content or '{}'}",
                    }
                )
    # 防止截断窗口开头落到孤立的 tool 消息导致 OpenAI 报 400
    while len(messages) > 1 and messages[1].get("role") == "tool":
        messages.pop(1)
    return messages


def _extract_fallback_tool_call(text: str) -> list[dict[str, Any]]:
    if not text:
        return []
    m = _JSON_TOOL_BLOCK_RE.search(text)
    raw = m.group(1) if m else text.strip()
    if not raw.startswith("{"):
        return []
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        logger.debug("JSON 兼容模式未解析出 tool_call: %s", exc)
        return []
    if not isinstance(parsed, dict) or not isinstance(parsed.get("tool_call"), dict):
        return []
    tc = parsed["tool_call"]
    name = str(tc.get("name") or "").strip()
    args = tc.get("arguments") if isinstance(tc.get("arguments"), dict) else {}
    if not name or name not in TOOL_MAP:
        return []
    return [
        {
            "id": f"call_{uuid.uuid4().hex[:12]}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }
    ]


def _call_llm_completion(
    cfg: AgentConfig,
    *,
    messages: list[dict[str, Any]],
    tools_schema: list[dict[str, Any]],
    session_id: str | None = None,
    model_override: str | None = None,
    has_images: bool = False,
) -> tuple[str, list[dict[str, Any]], dict[str, Any], bool]:
    """调用 OpenAI 兼容接口（自动适配 `/chat/completions`、`/responses`、`/messages` 及 OpenCode Go 会话头），返回 (content, tool_calls, usage_meta, used_fallback)。"""
    from app.services.monitor_organize.ai_provider import post_openai_compatible

    eff_model = str(model_override or "").strip() or cfg.effective_model
    started = time.monotonic()
    data, err, meta_info = post_openai_compatible(
        base_url=cfg.effective_base_url,
        api_key=cfg.effective_api_key,
        model=eff_model,
        messages=messages,
        timeout=cfg.timeout,
        temperature=cfg.temperature,
        tools=tools_schema or None,
        tool_choice="auto" if tools_schema else None,
        session_id=session_id,
        post_fn=requests.post,
    )
    used_fallback = False
    if data is None and tools_schema and meta_info.get("tools_unsupported"):
        # 自动降级到纯文本 JSON 工具调用兼容模式
        logger.warning("AI Agent 网关不支持原生 tools 字段，降级为 JSON 工具调用兼容模式")
        used_fallback = True
        fb_msgs = [dict(m) for m in messages]
        if fb_msgs and fb_msgs[0].get("role") == "system":
            fb_msgs[0]["content"] = _build_system_prompt(cfg, fallback_json_mode=True, tools_schema=tools_schema)
        data, err, meta_info = post_openai_compatible(
            base_url=cfg.effective_base_url,
            api_key=cfg.effective_api_key,
            model=eff_model,
            messages=fb_msgs,
            timeout=cfg.timeout,
            temperature=cfg.temperature,
            tools=None,
            tool_choice=None,
            session_id=session_id,
            post_fn=requests.post,
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if data is None:
        err_text = str(err or f"大模型接口返回 HTTP {meta_info.get('status_code') or 0}")
        err_low = err_text.lower()
        if has_images and any(
            k in err_low
            for k in ("image", "vision", "multimodal", "content must be a string", "unsupported content type", "image_url")
        ):
            raise bad_request(
                "AI_AGENT_UPSTREAM_ERROR",
                f"当前模型（{eff_model}）暂不支持直接看图，请在「设置 → AI 模型配置」切换多模态模型或填写视觉模型（vision_model）。原始错误：{err_text[:200]}",
            )
        raise bad_request("AI_AGENT_UPSTREAM_ERROR", err_text)
    choices = data.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise bad_request("AI_AGENT_UPSTREAM_ERROR", "大模型返回结果缺少 choices")
    msg = choices[0].get("message") or {}
    content = str(msg.get("content") or "").strip()
    tool_calls = msg.get("tool_calls") if isinstance(msg.get("tool_calls"), list) else []
    if used_fallback and not tool_calls:
        tool_calls = _extract_fallback_tool_call(content)
        if tool_calls:
            content = ""
    meta = {
        "model": str(data.get("model") or eff_model),
        "latency_ms": elapsed_ms,
        "usage": data.get("usage") if isinstance(data.get("usage"), dict) else None,
        "fallback_json_mode": used_fallback,
    }
    return content, tool_calls, meta, used_fallback


def _parse_tool_arguments(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    text = str(raw_args or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except Exception as exc:
        logger.warning("解析模型工具调用参数 JSON 失败: %s", exc)
        return {}


def _run_agent_loop(
    db: Session,
    current: CurrentUser,
    sess: AgentSession,
    cfg: AgentConfig,
    *,
    active_user_msg_id: int | None = None,
    active_images: list[str] | None = None,
) -> dict[str, Any]:
    tools_schema = get_openai_tools_for_user(current)
    created_messages: list[AgentMessage] = []
    created_approvals: list[AgentActionApproval] = []
    steps_used = 0
    fallback_mode = False
    turn_has_images = bool(active_images)
    turn_model = _resolve_multimodal_model(db, cfg, has_images=turn_has_images)

    # P1-3 (M-16): commit() 前提取纯标量 sess_id，禁止在 LLM HTTP 长调用前访问过期 ORM 属性触发重新开启事务
    sess_id = int(sess.id)
    while steps_used < cfg.max_tool_steps:
        steps_used += 1
        messages = _build_openai_messages(
            db,
            sess_id,
            _build_system_prompt(cfg, fallback_json_mode=fallback_mode, tools_schema=tools_schema),
            include_tool_roles=not fallback_mode,
            attach_images_for_msg_id=active_user_msg_id if turn_has_images else None,
            active_images=active_images if turn_has_images else None,
        )
        # 写锁红线：发起 LLM HTTP 网络调用前提交并释放数据库事务
        db.commit()
        content, tool_calls, meta, used_fb = _call_llm_completion(
            cfg,
            messages=messages,
            tools_schema=[] if fallback_mode else tools_schema,
            session_id=f"cloudautostrm-agent-{sess_id}",
            model_override=turn_model,
            has_images=turn_has_images,
        )
        if used_fb:
            fallback_mode = True

        if not tool_calls:
            assistant_msg = AgentMessage(
                session_id=sess_id,
                role="assistant",
                content=content or "已完成操作。",
                meta_json=json.dumps(meta, ensure_ascii=False),
            )
            db.add(assistant_msg)
            sess_row = db.get(AgentSession, sess_id)
            if sess_row is not None:
                sess_row.updated_at = datetime.utcnow()
            db.commit()
            db.refresh(assistant_msg)
            created_messages.append(assistant_msg)
            break

        # 规范化 tool_calls 并落库 assistant 消息
        normalized_calls: list[dict[str, Any]] = []
        for tc in tool_calls:
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:12]}")
            name = str(fn.get("name") or "").strip()
            args_str = fn.get("arguments")
            if not isinstance(args_str, str):
                args_str = json.dumps(args_str or {}, ensure_ascii=False)
            normalized_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": args_str},
                }
            )

        stored_calls = _mask_tool_calls_for_storage(normalized_calls)
        assistant_msg = AgentMessage(
            session_id=int(sess.id),
            role="assistant",
            content=content,
            tool_calls_json=json.dumps(stored_calls, ensure_ascii=False),
            meta_json=json.dumps(meta, ensure_ascii=False),
        )
        db.add(assistant_msg)
        db.flush()
        created_messages.append(assistant_msg)

        pending_in_this_turn: list[AgentActionApproval] = []
        for tc in normalized_calls:
            call_id = tc["id"]
            tool_name = tc["function"]["name"]
            args = _parse_tool_arguments(tc["function"]["arguments"])
            spec = TOOL_MAP.get(tool_name)
            if spec is None:
                out_str = truncate_tool_output({"ok": False, "error": f"未知工具：{tool_name}"})
                tmsg = AgentMessage(
                    session_id=int(sess.id),
                    role="tool",
                    tool_name=tool_name,
                    tool_call_id=call_id,
                    content=out_str,
                    meta_json=json.dumps({"risk_level": "read", "ok": False}, ensure_ascii=False),
                )
                db.add(tmsg)
                db.flush()
                created_messages.append(tmsg)
                continue

            risk = spec.resolve_risk(args)
            needs_approval = (risk == "high") or (risk == "medium" and not cfg.auto_execute_medium)
            if needs_approval:
                title, summary = spec.build_approval_text(args)
                approval = AgentActionApproval(
                    session_id=int(sess.id),
                    user_id=int(current.user.id),
                    tool_call_id=call_id,
                    tool_name=tool_name,
                    risk_level=risk,
                    title=title[:255],
                    summary=summary,
                    arguments_json=_encode_approval_args_for_storage(tool_name, args),
                    status="pending",
                )
                db.add(approval)
                db.flush()
                pending_in_this_turn.append(approval)
                created_approvals.append(approval)
            else:
                t0 = time.monotonic()
                db.commit()
                result = execute_tool(db, current, tool_name, args)
                cost_ms = int((time.monotonic() - t0) * 1000)
                out_str = truncate_tool_output(result)
                tmsg = AgentMessage(
                    session_id=int(sess.id),
                    role="tool",
                    tool_name=tool_name,
                    tool_call_id=call_id,
                    content=out_str,
                    meta_json=json.dumps(
                        {"risk_level": risk, "latency_ms": cost_ms, "ok": bool(result.get("ok", True))},
                        ensure_ascii=False,
                    ),
                )
                db.add(tmsg)
                db.flush()
                created_messages.append(tmsg)

        sess.updated_at = datetime.utcnow()
        db.commit()

        if pending_in_this_turn:
            # 挂起等待用户点击「批准执行 / 拒绝」，向用户输出清晰汇总提示
            lines = ["以下操作涉及写入或高危变更，已暂停等待你的确认："]
            for ap in pending_in_this_turn:
                badge = "高危" if ap.risk_level == "high" else "中危"
                lines.append(f"- **[{badge}] {ap.title}**：{ap.summary}")
            lines.append("\n请核对下方确认卡片，点击 **「批准执行」** 后我将继续完成，或点击 **「拒绝」** 取消。")
            wait_msg = AgentMessage(
                session_id=int(sess.id),
                role="assistant",
                content="\n".join(lines),
                meta_json=json.dumps({"awaiting_approval": True, "approval_ids": [int(a.id) for a in pending_in_this_turn]}, ensure_ascii=False),
            )
            db.add(wait_msg)
            sess.updated_at = datetime.utcnow()
            db.commit()
            db.refresh(wait_msg)
            created_messages.append(wait_msg)
            break
    else:
        limit_msg = AgentMessage(
            session_id=int(sess.id),
            role="assistant",
            content=f"已达到单轮最大工具调用步数上限（{cfg.max_tool_steps} 步），为避免死循环已暂停。如需继续请直接告诉我。",
            meta_json=json.dumps({"max_steps_reached": True}, ensure_ascii=False),
        )
        db.add(limit_msg)
        sess.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(limit_msg)
        created_messages.append(limit_msg)

    detail = get_session_detail(db, current, int(sess.id))
    return {
        "ok": True,
        "session": detail["session"],
        "new_messages": [_serialize_message(m) for m in created_messages],
        "new_approvals": [_serialize_approval(a) for a in created_approvals],
        "messages": detail["messages"],
        "approvals": detail["approvals"],
    }


def send_chat_message(
    db: Session,
    current: CurrentUser,
    *,
    session_id: int,
    content: str,
    images: list[str] | None = None,
) -> dict[str, Any]:
    text = str(content or "").strip()
    cleaned_images = validate_chat_images(images)
    if not text and not cleaned_images:
        raise bad_request("AI_AGENT_EMPTY_MESSAGE", "消息内容与图片不能同时为空")
    if not text and cleaned_images:
        text = "请帮我分析这张图片。"
    cfg = load_agent_config(db)
    if not cfg.enabled:
        raise bad_request("AI_AGENT_DISABLED", "AI 智能体功能未启用，请先在智能体设置中开启")
    if not cfg.available:
        raise bad_request(
            "AI_AGENT_NOT_CONFIGURED",
            "尚未配置可用的大模型 API（请先在「设置 → AI 识别」配置，或在智能体设置中填写独立 API）",
        )

    sess = _get_owned_session(db, current, session_id)
    # 如有未决审批卡片，提醒用户先处理（避免 tool_call_id 悬挂导致 OpenAI 400）
    pending = (
        db.execute(
            select(AgentActionApproval).where(
                AgentActionApproval.session_id == int(sess.id),
                AgentActionApproval.status == "pending",
            )
        )
        .scalars()
        .all()
    )
    if pending:
        raise bad_request(
            "AI_AGENT_APPROVAL_PENDING",
            f"当前会话还有 {len(pending)} 项待确认操作，请先点击「批准执行」或「拒绝」后再继续对话",
        )

    if sess.title == "新对话":
        sess.title = text.replace("\n", " ")[:40]
    image_refs = save_chat_images_to_disk(int(sess.id), cleaned_images) if cleaned_images else []
    user_meta = (
        json.dumps({"image_refs": image_refs, "image_count": len(image_refs)}, ensure_ascii=False)
        if image_refs
        else None
    )
    if user_meta and len(user_meta.encode("utf-8")) > _MAX_META_JSON_BYTES:
        user_meta = json.dumps({"image_count": len(image_refs)}, ensure_ascii=False)
    user_msg = AgentMessage(
        session_id=int(sess.id),
        role="user",
        content=text,
        meta_json=user_meta,
    )
    db.add(user_msg)
    sess.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(user_msg)
    return _run_agent_loop(
        db,
        current,
        sess,
        cfg,
        active_user_msg_id=int(user_msg.id),
        active_images=cleaned_images,
    )


def approve_action(
    db: Session,
    current: CurrentUser,
    *,
    approval_id: int,
    expected_session_id: int | None = None,
    allow_high_risk: bool = True,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    ap = db.get(AgentActionApproval, int(approval_id))
    if ap is None or int(ap.user_id) != int(current.user.id):
        raise not_found("AI_AGENT_APPROVAL_NOT_FOUND", f"待审批操作 #{approval_id} 不存在")
    if expected_session_id is not None and int(ap.session_id) != int(expected_session_id):
        raise not_found("AI_AGENT_APPROVAL_NOT_FOUND", f"待审批操作 #{approval_id} 不存在")
    if ap.status != "pending":
        raise bad_request("AI_AGENT_APPROVAL_ALREADY_DECIDED", f"该操作已处理（当前状态：{ap.status}）")
    if not allow_high_risk and str(ap.risk_level or "").strip().lower() == "high":
        raise forbidden(
            "AI_AGENT_HIGH_RISK_IM_FORBIDDEN",
            f"操作 #{approval_id}（{ap.title}）属于高危敏感操作，禁止在 IM 渠道内批准，请登录 Web 管理台核对后手动批准",
        )

    spec = TOOL_MAP.get(str(ap.tool_name or ""))
    if spec is not None and not has_tool_permission(current, spec.required_permission):
        raise forbidden(
            "AUTH_FORBIDDEN",
            f"当前账号缺少批准并执行 `{ap.tool_name}` 所需权限（{spec.required_permission}）",
        )

    sess = _get_owned_session(db, current, int(ap.session_id))
    sess_id = int(sess.id)
    tool_name = str(ap.tool_name or "")
    tool_call_id = str(ap.tool_call_id or "")
    risk_level = str(ap.risk_level or "medium")
    args = _decode_approval_args_from_storage(ap.arguments_json)

    # P0-5 (B-10): 原子 CAS 抢占 pending 状态，彻底杜绝并发双击/多端同时批准导致工具双执行
    from sqlalchemy import update as _sa_update

    cas_res = db.execute(
        _sa_update(AgentActionApproval)
        .where(
            AgentActionApproval.id == int(approval_id),
            AgentActionApproval.user_id == int(current.user.id),
            AgentActionApproval.status == "pending",
        )
        .values(
            status="approved",
            decided_by=int(current.user.id),
            decided_at=datetime.utcnow(),
        )
    )
    if int(cas_res.rowcount or 0) != 1:
        db.rollback()
        raise bad_request("AI_AGENT_APPROVAL_ALREADY_DECIDED", "该操作已由其他请求处理，请勿重复提交")
    db.commit()

    t0 = time.monotonic()
    result = execute_tool(db, current, tool_name, args)
    cost_ms = int((time.monotonic() - t0) * 1000)
    ok_flag = bool(result.get("ok", True))

    ap = db.get(AgentActionApproval, int(approval_id))
    if ap is not None:
        ap.status = "executed" if ok_flag else "failed"
        ap.result_json = truncate_tool_output(result)
        if tool_name in _SENSITIVE_APPROVAL_TOOLS or _has_sensitive_arg(args):
            ap.arguments_json = json.dumps(_mask_approval_args(args), ensure_ascii=False)

    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action=f"ai_agent.approve.{tool_name or 'tool'}",
        target_type="ai_agent_approval",
        target_id=str(approval_id),
        ip=ip,
        user_agent=user_agent,
        success=ok_flag,
        detail=f"session_id={sess_id} latency_ms={cost_ms}",
    )

    tmsg = AgentMessage(
        session_id=sess_id,
        role="tool",
        tool_name=tool_name or "tool",
        tool_call_id=tool_call_id,
        content=truncate_tool_output(result),
        meta_json=json.dumps(
            {"risk_level": risk_level, "approved": True, "latency_ms": cost_ms, "ok": ok_flag},
            ensure_ascii=False,
        ),
    )
    db.add(tmsg)
    sess = db.get(AgentSession, sess_id) or sess
    sess.updated_at = datetime.utcnow()
    db.commit()

    # 若同会话没有其它待审批项且 LLM 可用，自动让智能体总结执行结果
    still_pending = (
        db.execute(
            select(AgentActionApproval).where(
                AgentActionApproval.session_id == int(sess.id),
                AgentActionApproval.status == "pending",
            )
        )
        .scalars()
        .first()
    )
    cfg = load_agent_config(db)
    if still_pending is None and cfg.available:
        return _run_agent_loop(db, current, sess, cfg)

    detail = get_session_detail(db, current, int(sess.id))
    return {
        "ok": True,
        "session": detail["session"],
        "new_messages": [_serialize_message(tmsg)],
        "new_approvals": [],
        "messages": detail["messages"],
        "approvals": detail["approvals"],
    }


def reject_action(
    db: Session,
    current: CurrentUser,
    *,
    approval_id: int,
    reason: str | None = None,
    expected_session_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    ap = db.get(AgentActionApproval, int(approval_id))
    if ap is None or int(ap.user_id) != int(current.user.id):
        raise not_found("AI_AGENT_APPROVAL_NOT_FOUND", f"待审批操作 #{approval_id} 不存在")
    if expected_session_id is not None and int(ap.session_id) != int(expected_session_id):
        raise not_found("AI_AGENT_APPROVAL_NOT_FOUND", f"待审批操作 #{approval_id} 不存在")
    if ap.status != "pending":
        raise bad_request("AI_AGENT_APPROVAL_ALREADY_DECIDED", f"该操作已处理（当前状态：{ap.status}）")

    sess = _get_owned_session(db, current, int(ap.session_id))
    clean_reason = str(reason or "").strip() or "用户拒绝执行该操作"
    raw_ap_args = _decode_approval_args_from_storage(ap.arguments_json)
    tool_name = str(ap.tool_name or "")
    update_vals: dict[str, Any] = {
        "status": "rejected",
        "decided_by": int(current.user.id),
        "decided_at": datetime.utcnow(),
        "result_json": json.dumps({"ok": False, "rejected": True, "reason": clean_reason}, ensure_ascii=False),
    }
    if tool_name in _SENSITIVE_APPROVAL_TOOLS or _has_sensitive_arg(raw_ap_args):
        update_vals["arguments_json"] = json.dumps(_mask_approval_args(raw_ap_args), ensure_ascii=False)

    from sqlalchemy import update as _sa_update

    cas_res = db.execute(
        _sa_update(AgentActionApproval)
        .where(
            AgentActionApproval.id == int(approval_id),
            AgentActionApproval.user_id == int(current.user.id),
            AgentActionApproval.status == "pending",
        )
        .values(**update_vals)
    )
    if int(cas_res.rowcount or 0) != 1:
        db.rollback()
        raise bad_request("AI_AGENT_APPROVAL_ALREADY_DECIDED", "该操作已由其他请求处理，请勿重复提交")
    db.flush()

    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action=f"ai_agent.reject.{ap.tool_name}",
        target_type="ai_agent_approval",
        target_id=str(approval_id),
        ip=ip,
        user_agent=user_agent,
        success=True,
        detail=clean_reason[:200],
    )

    tmsg = AgentMessage(
        session_id=int(sess.id),
        role="tool",
        tool_name=str(ap.tool_name),
        tool_call_id=str(ap.tool_call_id),
        content=json.dumps({"ok": False, "rejected_by_user": True, "reason": clean_reason}, ensure_ascii=False),
        meta_json=json.dumps({"risk_level": str(ap.risk_level), "rejected": True, "ok": False}, ensure_ascii=False),
    )
    reply_msg = AgentMessage(
        session_id=int(sess.id),
        role="assistant",
        content=f"已按你的决定取消执行「{ap.title}」（未产生任何变更）。如需调整参数或换一种方案，随时告诉我。",
        meta_json=json.dumps({"rejected_approval_id": int(ap.id)}, ensure_ascii=False),
    )
    db.add(tmsg)
    db.add(reply_msg)
    sess.updated_at = datetime.utcnow()
    db.commit()

    detail = get_session_detail(db, current, int(sess.id))
    return {
        "ok": True,
        "session": detail["session"],
        "new_messages": [_serialize_message(tmsg), _serialize_message(reply_msg)],
        "new_approvals": [],
        "messages": detail["messages"],
        "approvals": detail["approvals"],
    }
