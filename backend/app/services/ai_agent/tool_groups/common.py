"""AI Agent 工具通用契约（AgentToolSpec、权限校验与输出截断，零业务服务循环依赖）。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser

logger = logging.getLogger(__name__)

_MAX_RESULT_CHARS = 12000


@dataclass(frozen=True)
class AgentToolSpec:
    name: str
    category: str  # organize | strm_playback | tasks_workflow | system_drive
    category_label: str
    label: str
    description: str
    default_risk: str  # read | medium | high
    required_permission: str | None
    parameters: dict[str, Any]
    handler: Callable[[Session, CurrentUser, dict[str, Any]], dict[str, Any]]
    risk_resolver: Callable[[dict[str, Any]], str] | None = None
    summary_builder: Callable[[dict[str, Any]], tuple[str, str]] | None = None

    def resolve_risk(self, args: dict[str, Any]) -> str:
        if self.risk_resolver is not None:
            return self.risk_resolver(args)
        return self.default_risk

    def build_approval_text(self, args: dict[str, Any]) -> tuple[str, str]:
        if self.summary_builder is not None:
            return self.summary_builder(args)
        args_preview = json.dumps(args, ensure_ascii=False)[:400]
        return f"执行：{self.label}", f"将调用 `{self.name}`，参数：{args_preview}"

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def to_catalog_item(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "category_label": self.category_label,
            "label": self.label,
            "description": self.description,
            "default_risk": self.default_risk,
            "required_permission": self.required_permission,
        }


def truncate_tool_output(data: Any) -> str:
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except Exception as exc:
        logger.warning("序列化工具输出失败，改用 str: %s", exc)
        text = str(data)
    if len(text) > _MAX_RESULT_CHARS:
        return text[: _MAX_RESULT_CHARS - 80] + "...(内容较长已截断，请缩小查询范围或分页查看)"
    return text


def _has_perm(current: CurrentUser, perm: str | None) -> bool:
    if not perm:
        return True
    perms = getattr(current, "permissions", None)
    if not perms:
        return False
    return perm in perms


def has_tool_permission(current: CurrentUser, perm: str | None) -> bool:
    """对外暴露的工具权限校验，严格遵循 Fail-Closed。"""
    return _has_perm(current, perm)
