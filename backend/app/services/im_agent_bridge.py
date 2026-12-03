"""v2.37.13: Telegram / 企业微信等 IM 渠道调用内置 AI 智能体的统一桥接服务。

- 复用 `app.services.ai_agent` 完整工具集、多轮会话与三档分级审批闭环；
- 通过 `SystemConfig(config_key='im_agent_sessions')` 零迁移维护各渠道会话映射；
- 统一脱敏与错误语义化，供 Telegram 机器人与企业微信自建应用回调共同调用。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, load_user_roles_permissions
from app.core.errors import ApiError
from app.core.net_safety import mask_secrets
from app.models.ai_agent import AgentSession
from app.models.system_config import SystemConfig
from app.models.user import User
from app.services.ai_agent import (
    approve_action,
    create_session,
    get_session_detail,
    reject_action,
    send_chat_message,
)

logger = logging.getLogger(__name__)

_IM_SESSION_MAP_KEY = "im_agent_sessions"
_IM_SESSION_LOCK = threading.Lock()


def resolve_im_admin_user(db: Session) -> CurrentUser:
    """解析系统管理员 CurrentUser（附带完整 RBAC 角色与权限），用于 IM 渠道代表管理员执行 Agent。"""
    users = list(
        db.scalars(
            select(User).where(User.is_active.is_(True)).order_by(User.id.asc())
        ).all()
    )
    if not users:
        raise ValueError("系统中尚未初始化可用的管理员账号")

    best_user: User | None = None
    best_roles: list[str] = []
    best_perms: set[str] = set()
    for u in users:
        roles, perms = load_user_roles_permissions(db, int(u.id))
        if best_user is None or len(perms) > len(best_perms) or ("admin" in [r.lower() for r in roles]):
            best_user = u
            best_roles = roles
            best_perms = set(perms)
            if "admin" in [r.lower() for r in roles]:
                break

    assert best_user is not None
    return CurrentUser(user=best_user, roles=best_roles, permissions=best_perms)


def _load_session_map(db: Session) -> dict[str, int]:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == _IM_SESSION_MAP_KEY)
    ).scalars().first()
    if not row or not row.config_json:
        return {}
    try:
        parsed = json.loads(row.config_json)
        if isinstance(parsed, dict):
            out: dict[str, int] = {}
            for k, v in parsed.items():
                try:
                    out[str(k)] = int(v)
                except (TypeError, ValueError) as exc:
                    logger.debug("skip invalid im session mapping %r=%r: %s", k, v, exc)
            return out
    except Exception as exc:
        logger.debug("parse im_agent_sessions config failed: %s", exc)
    return {}


def _save_session_map(db: Session, mapping: dict[str, int]) -> None:
    row = db.execute(
        select(SystemConfig).where(SystemConfig.config_key == _IM_SESSION_MAP_KEY)
    ).scalars().first()
    payload = json.dumps(mapping, ensure_ascii=False)
    if row is None:
        db.add(SystemConfig(config_key=_IM_SESSION_MAP_KEY, config_json=payload))
    else:
        row.config_json = payload
    db.flush()


def get_existing_im_session_id(
    db: Session,
    current: CurrentUser,
    *,
    channel: str,
    peer_id: str,
) -> int | None:
    key = f"{str(channel).strip().lower()}:{str(peer_id).strip()}"
    with _IM_SESSION_LOCK:
        mapping = _load_session_map(db)
        existing_id = mapping.get(key)
    if existing_id:
        row = db.get(AgentSession, int(existing_id))
        if row is not None and int(row.user_id) == int(current.user.id):
            return int(row.id)
    return None


def get_or_create_im_session(
    db: Session,
    current: CurrentUser,
    *,
    channel: str,
    peer_id: str,
    reset: bool = False,
) -> int:
    key = f"{str(channel).strip().lower()}:{str(peer_id).strip()}"
    with _IM_SESSION_LOCK:
        mapping = _load_session_map(db)
        existing_id = mapping.get(key)
        if not reset and existing_id:
            row = db.get(AgentSession, int(existing_id))
            if row is not None and int(row.user_id) == int(current.user.id):
                return int(row.id)

        label = "TG" if channel == "telegram" else ("企微" if channel == "wecom" else channel.upper())
        created = create_session(db, current, title=f"[{label}] 智能体对话")
        sid = int(created["id"])
        mapping[key] = sid
        _save_session_map(db, mapping)
        db.commit()
        return sid


def _extract_reply_and_approvals(res: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    new_msgs = res.get("new_messages") or res.get("messages") or []
    assistant_texts: list[str] = []
    for m in new_msgs:
        if isinstance(m, dict) and str(m.get("role") or "") == "assistant":
            txt = str(m.get("content") or "").strip()
            if txt:
                assistant_texts.append(txt)
    reply = assistant_texts[-1] if assistant_texts else "已完成处理。"

    pending: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for a in (res.get("new_approvals") or []) + (res.get("approvals") or []):
        if not isinstance(a, dict):
            continue
        if str(a.get("status") or "") != "pending":
            continue
        aid = int(a.get("id") or 0)
        if aid <= 0 or aid in seen_ids:
            continue
        seen_ids.add(aid)
        pending.append(
            {
                "id": aid,
                "title": str(a.get("title") or a.get("tool_name") or f"操作 #{aid}"),
                "tool_name": str(a.get("tool_name") or ""),
                "risk_level": str(a.get("risk_level") or "medium"),
                "summary": str(a.get("summary") or ""),
            }
        )
    return reply, pending


def run_im_agent_chat(
    db: Session,
    *,
    channel: str,
    peer_id: str,
    text: str,
    reset: bool = False,
) -> dict[str, Any]:
    """在指定 IM 渠道会话中发送消息给 AI 智能体，返回回复正文与待审批项列表。"""
    current = resolve_im_admin_user(db)
    sid = get_or_create_im_session(db, current, channel=channel, peer_id=peer_id, reset=reset)
    try:
        res = send_chat_message(db, current, session_id=sid, content=text)
        reply, pending = _extract_reply_and_approvals(res)
        return {
            "ok": True,
            "session_id": sid,
            "reply": reply,
            "pending_approvals": pending,
            "error_code": None,
        }
    except ApiError as exc:
        pending: list[dict[str, Any]] = []
        if exc.code == "AI_AGENT_APPROVAL_PENDING":
            try:
                detail = get_session_detail(db, current, sid)
                _, pending = _extract_reply_and_approvals(detail)
            except Exception as detail_exc:
                logger.debug("load pending approvals failed sid=%s: %s", sid, detail_exc)
        return {
            "ok": False,
            "session_id": sid,
            "reply": str(exc.message or exc.code),
            "pending_approvals": pending,
            "error_code": exc.code,
        }
    except Exception as exc:
        safe = mask_secrets(str(exc))[:240]
        logger.warning("IM agent chat failed channel=%s peer=%s err=%s", channel, peer_id, safe)
        return {
            "ok": False,
            "session_id": sid,
            "reply": f"AI 智能体调用失败：{safe}",
            "pending_approvals": [],
            "error_code": "AI_AGENT_CALL_FAILED",
        }


def decide_im_agent_approval(
    db: Session,
    *,
    channel: str,
    peer_id: str,
    approval_id: int,
    approve: bool,
    reason: str = "",
) -> dict[str, Any]:
    """在 IM 渠道中批准或拒绝 AI 智能体的待确认写操作（严格限定归属当前渠道会话）。"""
    current = resolve_im_admin_user(db)
    expected_sid = get_existing_im_session_id(db, current, channel=channel, peer_id=peer_id)
    if expected_sid is None:
        return {
            "ok": False,
            "reply": f"待审批操作 #{int(approval_id)} 不存在或不属于当前对话会话。",
            "pending_approvals": [],
            "error_code": "AI_AGENT_APPROVAL_NOT_FOUND",
        }
    try:
        if approve:
            res = approve_action(
                db,
                current,
                approval_id=int(approval_id),
                expected_session_id=expected_sid,
                allow_high_risk=False,
                ip=f"im:{channel}",
                user_agent=f"{channel}:{peer_id}",
            )
        else:
            res = reject_action(
                db,
                current,
                approval_id=int(approval_id),
                reason=reason or f"管理员在 {channel} 中拒绝执行",
                expected_session_id=expected_sid,
                ip=f"im:{channel}",
                user_agent=f"{channel}:{peer_id}",
            )
        reply, pending = _extract_reply_and_approvals(res)
        return {
            "ok": True,
            "reply": reply,
            "pending_approvals": pending,
            "error_code": None,
        }
    except ApiError as exc:
        return {
            "ok": False,
            "reply": str(exc.message or exc.code),
            "pending_approvals": [],
            "error_code": exc.code,
        }
    except Exception as exc:
        safe = mask_secrets(str(exc))[:240]
        return {
            "ok": False,
            "reply": f"审批操作失败：{safe}",
            "pending_approvals": [],
            "error_code": "AI_AGENT_APPROVAL_ERROR",
        }


def format_im_agent_reply(result: dict[str, Any], *, channel: str = "telegram") -> str:
    """将智能体回复与待审批项整理为适合 Telegram / 企业微信阅读的纯文本。"""
    lines = [str(result.get("reply") or "").strip() or "已完成处理。"]
    pending = list(result.get("pending_approvals") or [])
    if pending:
        lines.append("")
        lines.append("⚠️ 以下操作需要你的确认：")
        for ap in pending:
            aid = ap.get("id")
            title = ap.get("title") or ap.get("tool_name")
            risk = str(ap.get("risk_level") or "medium").upper()
            summary = str(ap.get("summary") or "").strip()
            lines.append(f"• #{aid} [{risk}] {title}" + (f"：{summary}" if summary else ""))
        has_high = any(str(ap.get("risk_level") or "").strip().lower() == "high" for ap in pending)
        if has_high:
            first_id = pending[0].get("id")
            if channel == "wecom":
                lines.append(f"⚠️ 含高危操作，安全策略要求前往 Web 管理台手动批准（IM 内仅可回复「拒绝 {first_id}」取消）。")
            else:
                lines.append("⚠️ 含高危操作，安全策略要求前往 Web 管理台手动批准（IM 内仅可点击「❌ 拒绝」取消）。")
        elif channel == "wecom":
            first_id = pending[0].get("id")
            lines.append(f"请直接回复「同意 {first_id}」批准执行，或回复「拒绝 {first_id}」取消。")
        else:
            lines.append("请点击下方按钮「✅ 批准执行」或「❌ 拒绝」。")
    return "\n".join(lines)
