"""工作流编排引擎模型：`workflows`、`workflow_runs`、`workflow_run_steps`。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.crypto import EncryptedText
from app.db.base import Base

WORKFLOW_TRIGGER_TYPES = ("cron", "drama_hook", "webhook", "manual")
WORKFLOW_ON_FAILURE = ("stop", "continue")
WORKFLOW_RUN_STATUSES = ("running", "success", "failed", "skipped", "stopped")


class Workflow(Base):
    """可视化可编排工作流定义。"""

    __tablename__ = "workflows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")

    # cron / drama_hook / webhook / manual
    trigger_type: Mapped[str] = mapped_column(String(32), nullable=False, server_default="manual", index=True)
    crontab: Mapped[str | None] = mapped_column(String(64), nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default="Asia/Shanghai")

    # drama_hook 选项：空表示监听全部追剧任务
    hook_task_uids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    hook_require_new_files: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")

    # stop / continue
    on_failure: Mapped[str] = mapped_column(String(16), nullable=False, server_default="stop")
    steps_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    webhook_token: Mapped[str | None] = mapped_column(EncryptedText("workflows", "webhook_token"), nullable=True)

    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    runs = relationship("WorkflowRun", back_populates="workflow", cascade="all, delete-orphan")


class WorkflowRun(Base):
    """单次工作流执行实例。"""

    __tablename__ = "workflow_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_uid: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    workflow_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("workflows.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    trigger_source: Mapped[str] = mapped_column(String(64), nullable=False, server_default="manual")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="running", index=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    workflow = relationship("Workflow", back_populates="runs")
    steps = relationship(
        "WorkflowRunStep",
        back_populates="run",
        order_by="WorkflowRunStep.seq.asc()",
        cascade="all, delete-orphan",
    )


class WorkflowRunStep(Base):
    """工作流单步执行记录。"""

    __tablename__ = "workflow_run_steps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("workflow_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    module: Mapped[str] = mapped_column(String(64), nullable=False)
    step_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    run = relationship("WorkflowRun", back_populates="steps")


__all__ = [
    "Workflow",
    "WorkflowRun",
    "WorkflowRunStep",
    "WORKFLOW_TRIGGER_TYPES",
    "WORKFLOW_ON_FAILURE",
    "WORKFLOW_RUN_STATUSES",
]
