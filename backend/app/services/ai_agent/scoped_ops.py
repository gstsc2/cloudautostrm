"""v3.2.2: AI 智能体长 I/O 短会话编排器（LLM HTTP / 外部工具 / 企微 HTTP 期间零持 DB 连接）。"""

from __future__ import annotations

from app.services import pro_engine_bridge as _pro

from datetime import datetime
import json
import time
from typing import Any
import uuid

from sqlalchemy import select, update as _sa_update

from app.core.deps import CurrentUser
from app.core.errors import bad_request, forbidden, not_found
from app.db.session import session_scope
from app.models.ai_agent import AgentActionApproval, AgentMessage, AgentSession
from app.services import audit, wecom_agent
from app.services.ai_agent import runtime as _rt
from app.services.ai_agent.config import AgentConfig, load_agent_config, test_agent_connection
from app.services.ai_agent.tools import (
    TOOL_MAP,
    execute_tool,
    get_openai_tools_for_user,
    has_tool_permission,
    truncate_tool_output,
)


def _normalize_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    _pro.require_assistant()
    return _pro.module("assistant")._normalize_tool_calls(tool_calls)


def _persist_turn_calls_and_approvals(
    current: CurrentUser,
    *,
    sess_id: int,
    cfg: AgentConfig,
    content: str,
    meta: dict[str, Any],
    normalized_calls: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str, dict[str, Any], str]], list[tuple[int, str, str, str]]]:
    _pro.require_assistant()
    return _pro.module("assistant")._persist_turn_calls_and_approvals(current,
        sess_id=sess_id,
        cfg=cfg,
        content=content,
        meta=meta,
        normalized_calls=normalized_calls)


def _append_assistant_note_scoped(*, sess_id: int, content: str, meta: dict[str, Any]) -> dict[str, Any]:
    with session_scope() as db:
        msg = AgentMessage(
            session_id=sess_id,
            role="assistant",
            content=content,
            meta_json=json.dumps(meta, ensure_ascii=False),
        )
        db.add(msg)
        sess_row = db.get(AgentSession, sess_id)
        if sess_row is not None:
            sess_row.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(msg)
        return _rt._serialize_message(msg)


def _run_agent_loop_scoped(
    current: CurrentUser,
    *,
    sess_id: int,
    cfg: AgentConfig,
    active_user_msg_id: int | None = None,
    active_images: list[str] | None = None,
) -> dict[str, Any]:
    _pro.require_assistant()
    return _pro.module("assistant")._run_agent_loop_scoped(current,
        sess_id=sess_id,
        cfg=cfg,
        active_user_msg_id=active_user_msg_id,
        active_images=active_images)


def send_chat_message_scoped(
    current: CurrentUser,
    *,
    session_id: int,
    content: str,
    images: list[str] | None = None,
) -> dict[str, Any]:
    """短会话版 AI 对话入口：避免长 LLM HTTP / 工具 I/O 占用 SQLite 连接池。"""
    _pro.require_assistant()
    text = str(content or "").strip()
    cleaned_images = _rt.validate_chat_images(images)
    if not text and not cleaned_images:
        raise bad_request("AI_AGENT_EMPTY_MESSAGE", "消息内容与图片不能同时为空")
    if not text and cleaned_images:
        text = "请帮我分析这张图片。"

    with session_scope() as db:
        cfg = load_agent_config(db)
        if not cfg.enabled:
            raise bad_request("AI_AGENT_DISABLED", "AI 智能体功能未启用，请先在智能体设置中开启")
        if not cfg.available:
            raise bad_request(
                "AI_AGENT_NOT_CONFIGURED",
                "尚未配置可用的大模型 API（请先在「设置 → AI 识别」配置，或在智能体设置中填写独立 API）",
            )
        sess = _rt._get_owned_session(db, current, session_id)
        pending = (
            db.execute(
                select(AgentActionApproval.id).where(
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
        image_refs = _rt.save_chat_images_to_disk(int(sess.id), cleaned_images) if cleaned_images else []
        user_meta = (
            json.dumps({"image_refs": image_refs, "image_count": len(image_refs)}, ensure_ascii=False)
            if image_refs
            else None
        )
        if user_meta and len(user_meta.encode("utf-8")) > _rt._MAX_META_JSON_BYTES:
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
        sess_id = int(sess.id)
        user_msg_id = int(user_msg.id)

    return _run_agent_loop_scoped(
        current,
        sess_id=sess_id,
        cfg=cfg,
        active_user_msg_id=user_msg_id,
        active_images=cleaned_images,
    )


def approve_action_scoped(
    current: CurrentUser,
    *,
    approval_id: int,
    expected_session_id: int | None = None,
    allow_high_risk: bool = True,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    _pro.require_assistant()
    return _pro.module("assistant").approve_action_scoped(current,
        approval_id=approval_id,
        expected_session_id=expected_session_id,
        allow_high_risk=allow_high_risk,
        ip=ip,
        user_agent=user_agent)


def test_agent_connection_scoped(override: dict[str, Any] | None = None) -> dict[str, Any]:
    """短会话加载 AI Agent 配置后立即关闭连接，再发起外部 LLM 连通性测试。"""
    with session_scope() as db:
        cfg = load_agent_config(db)
    return test_agent_connection(None, override=override, cfg=cfg)


def test_wecom_agent_send_scoped(*, to_user: str | None = None) -> dict[str, Any]:
    with session_scope() as db:
        return wecom_agent.test_wecom_agent_send(db, to_user=to_user)


def get_wecom_agent_menu_scoped() -> dict[str, Any]:
    with session_scope() as db:
        return wecom_agent.get_wecom_agent_menu(db)


def sync_wecom_agent_menu_scoped(*, buttons: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    with session_scope() as db:
        return wecom_agent.sync_wecom_agent_menu(db, buttons=buttons)


def delete_wecom_agent_menu_scoped() -> dict[str, Any]:
    with session_scope() as db:
        return wecom_agent.delete_wecom_agent_menu(db)


__all__ = [
    "send_chat_message_scoped",
    "approve_action_scoped",
    "test_agent_connection_scoped",
    "test_wecom_agent_send_scoped",
    "get_wecom_agent_menu_scoped",
    "sync_wecom_agent_menu_scoped",
    "delete_wecom_agent_menu_scoped",
]
