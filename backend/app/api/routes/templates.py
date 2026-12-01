"""F-069: 任务套装模板 REST API（挂载于 `/api/templates`）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.permissions import TASK_WRITE
from app.db.session import get_db
from app.models.item_template import ItemTemplate
from app.services import audit, item_templates as tpl_service

router = APIRouter()


class ItemTemplateSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    uid: str
    name: str
    description: str | None = None
    is_builtin: bool = False
    sections: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class ItemTemplateDetailOut(ItemTemplateSummaryOut):
    payload: dict[str, Any] = Field(default_factory=dict)


class ItemTemplateCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    payload: dict[str, Any] | None = None
    from_task_id: int | None = None
    from_source_id: int | None = None
    from_organize_task_id: int | None = None
    from_workflow_id: int | None = None


class ItemTemplateInstantiateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count: int = Field(default=1, ge=1, le=20)
    name_pattern: str = Field(default="{template} - {idx}", min_length=1, max_length=200)
    dir_path_override: str | None = Field(default=None, max_length=512)
    target_root_override: str | None = Field(default=None, max_length=512)
    enable: bool = False


def _summary_out(row: ItemTemplate) -> ItemTemplateSummaryOut:
    parsed = tpl_service.parse_template_payload(row)
    sections = [k for k in ("drama_task", "monitor_source", "organize_task", "workflow") if isinstance(parsed.get(k), dict)]
    return ItemTemplateSummaryOut(
        id=row.id,
        uid=row.uid,
        name=row.name,
        description=row.description,
        is_builtin=tpl_service.is_builtin_template(row),
        sections=sections,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _detail_out(row: ItemTemplate) -> ItemTemplateDetailOut:
    parsed = tpl_service.parse_template_payload(row)
    sections = [k for k in ("drama_task", "monitor_source", "organize_task", "workflow") if isinstance(parsed.get(k), dict)]
    return ItemTemplateDetailOut(
        id=row.id,
        uid=row.uid,
        name=row.name,
        description=row.description,
        is_builtin=tpl_service.is_builtin_template(row),
        sections=sections,
        payload=parsed,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("", response_model=list[ItemTemplateSummaryOut], dependencies=[Depends(require_permissions(TASK_WRITE))])
def list_item_templates(
    builtin: bool | None = Query(default=None, description="T10: true=仅返回内置官方模板，false=仅自定义模板"),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """模板列表（不含 payload 明细；支持 `?builtin=true` 筛选内置官方模板）。"""
    return [_summary_out(r) for r in tpl_service.list_templates(db, builtin=builtin)]


@router.get("/{template_ref}", response_model=ItemTemplateDetailOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def get_item_template(
    template_ref: str,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """模板详情（支持数字 id 或 uid，含完整 payload）。"""
    return _detail_out(tpl_service.get_template(db, template_ref))


@router.post("", response_model=ItemTemplateDetailOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def create_item_template(
    request: Request,
    payload: ItemTemplateCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """新建任务套装模板，支持传入 from_task_id / from_source_id / from_organize_task_id / from_workflow_id 反推配置。"""
    row = tpl_service.create_template(
        db,
        name=payload.name,
        description=payload.description,
        payload=payload.payload,
        from_task_id=payload.from_task_id,
        from_source_id=payload.from_source_id,
        from_organize_task_id=payload.from_organize_task_id,
        from_workflow_id=payload.from_workflow_id,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="template.create",
        target_type="item_template",
        target_id=str(row.id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"name={row.name}",
    )
    db.commit()
    db.refresh(row)
    return _detail_out(row)


@router.post("/{template_ref}/instantiate", dependencies=[Depends(require_permissions(TASK_WRITE))])
def instantiate_item_template(
    request: Request,
    template_ref: str,
    payload: ItemTemplateInstantiateIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """一键批量实例化模板 N 份（1~20，支持 id 或 uid），每对象独立提交、支持名称变量替换与工作流 cron 防撞车。"""
    body = payload or ItemTemplateInstantiateIn()
    res = tpl_service.instantiate_template(
        db,
        template_ref,
        count=body.count,
        name_pattern=body.name_pattern,
        dir_path_override=body.dir_path_override,
        target_root_override=body.target_root_override,
        enable=bool(body.enable),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="template.instantiate",
        target_type="item_template",
        target_id=str(res.get("template_id") or template_ref),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"count={body.count} created={len(res.get('created') or [])} skipped={len(res.get('skipped') or [])}",
    )
    db.commit()
    return res


@router.delete("/{template_ref}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_item_template(
    request: Request,
    template_ref: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除模板（内置官方模板只读不可删除，返回 400）。"""
    tpl_service.delete_template(db, template_ref)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="template.delete",
        target_type="item_template",
        target_id=str(template_ref),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return {"ok": True}
