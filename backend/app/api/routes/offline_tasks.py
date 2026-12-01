"""v2.9.0 / F-067: 磁力离线下载管理与调度闭环 REST API（挂载于 `/api/offline-tasks`）。"""

from __future__ import annotations

from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import bad_request
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import audit
from app.services.magnet_subscriptions import (
    create_magnet_subscription,
    delete_magnet_subscription,
    list_magnet_subscriptions,
    run_magnet_subscription,
    update_magnet_subscription,
)
from app.services.offline_ad_filter import (
    get_ad_filter_config,
    run_ad_filter_for_account,
    save_ad_filter_config,
)
from app.services.offline_downloads import (
    list_offline_tasks_view,
    poll_offline_tasks,
    submit_offline_task,
)
from app.services.resource_search_providers import MAGNET_RSS_PRESETS
from app.services.tasks import create_task, delete_task, get_task

router = APIRouter()


class OfflineTaskCreateIn(BaseModel):
    taskname: str = Field(..., min_length=1, max_length=255)
    shareurl: str = Field(..., min_length=8, max_length=4096)
    savepath: str = Field(default="/离线下载", min_length=1, max_length=1024)
    account_name: str | None = Field(default=None, max_length=128)
    auto_submit: bool = True
    force: bool = False


@router.get("", dependencies=[Depends(require_permissions(TASK_READ))])
def get_offline_tasks(db: Session = Depends(get_db)):
    return list_offline_tasks_view(db)


@router.post("", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_offline_task(
    request: Request,
    payload: OfflineTaskCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not str(payload.shareurl or "").strip().lower().startswith("magnet:?"):
        raise bad_request("OFFLINE_MAGNET_REQUIRED", "请输入合法的 magnet:? 磁力链接")
    task = create_task(
        db,
        task_type="offline",
        taskname=payload.taskname.strip(),
        shareurl=payload.shareurl.strip(),
        savepath=payload.savepath.strip() or "/离线下载",
        account_name=(payload.account_name or "").strip() or None,
        enabled=True,
        force=bool(payload.force),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="offline_task.create",
        target_type="task",
        target_id=str(task.id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    submit_result = None
    if payload.auto_submit:
        submit_result = submit_offline_task(db, task, trigger="manual")
    db.commit()
    db.refresh(task)
    return {
        "ok": True,
        "task_id": int(task.id),
        "submit_result": submit_result,
    }


@router.post("/{task_id:int}/submit", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_submit_offline_task(
    request: Request,
    task_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = get_task(db, task_id)
    res = submit_offline_task(db, task, trigger="manual")
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="offline_task.submit",
        target_type="task",
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
    )
    db.commit()
    return res


@router.post("/poll", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_poll_offline_tasks(db: Session = Depends(get_db)):
    return poll_offline_tasks(db, trigger="manual")


@router.delete("/{task_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_offline_task(
    request: Request,
    task_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    delete_task(db, task_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="offline_task.delete",
        target_type="task",
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- v2.36.0: 115 离线广告文件过滤 & 磁力搜索订阅源


class OfflineAdFilterConfigIn(BaseModel):
    enabled: bool | None = None
    blocked_extensions: list[str] | None = None
    blocked_keywords: list[str] | None = None
    custom_regexes: list[str] | None = None
    min_video_size_mb: float | None = None
    delete_small_txt: bool | None = None
    small_txt_max_kb: int | None = None
    remove_empty_dirs: bool | None = None


class OfflineAdFilterRunIn(BaseModel):
    account_name: str | None = Field(default=None, max_length=128)
    save_dir: str = Field(default="/离线下载", min_length=1, max_length=1024)
    dry_run: bool = True


class MagnetSubscriptionCreateIn(BaseModel):
    name: str = Field(default="", max_length=255)
    keyword: str = Field(..., min_length=1, max_length=255)
    enabled: bool = True
    source_keys: list[str] = Field(default_factory=lambda: ["torznab", "magnet_rss"])
    include_regex: str = Field(default="", max_length=200)
    exclude_regex: str = Field(default="", max_length=200)
    min_size_mb: float = Field(default=0.0, ge=0.0)
    max_size_mb: float = Field(default=0.0, ge=0.0)
    account_name: str = Field(default="", max_length=128)
    savepath: str = Field(default="/离线下载", max_length=1024)
    ad_filter_enabled: bool = True
    max_per_run: int = Field(default=5, ge=1, le=50)


class MagnetSubscriptionUpdateIn(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    keyword: str | None = Field(default=None, min_length=1, max_length=255)
    enabled: bool | None = None
    source_keys: list[str] | None = None
    include_regex: str | None = Field(default=None, max_length=200)
    exclude_regex: str | None = Field(default=None, max_length=200)
    min_size_mb: float | None = Field(default=None, ge=0.0)
    max_size_mb: float | None = Field(default=None, ge=0.0)
    account_name: str | None = Field(default=None, max_length=128)
    savepath: str | None = Field(default=None, max_length=1024)
    ad_filter_enabled: bool | None = None
    max_per_run: int | None = Field(default=None, ge=1, le=50)


class MagnetSubscriptionRunIn(BaseModel):
    dry_run: bool = False


@router.get("/magnet-presets", dependencies=[Depends(require_permissions(TASK_READ))])
def get_magnet_source_presets():
    """v2.36.0: 返回内置磁力 RSS / Torznab 推荐预设。"""
    return {"presets": MAGNET_RSS_PRESETS}


@router.get("/ad-filter/config", dependencies=[Depends(require_permissions(TASK_READ))])
def get_offline_ad_filter_config(db: Session = Depends(get_db)):
    return get_ad_filter_config(db)


@router.put("/ad-filter/config", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_offline_ad_filter_config(
    request: Request,
    payload: OfflineAdFilterConfigIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cfg = save_ad_filter_config(db, payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="offline_ad_filter.update",
        target_type="system_config",
        target_id="offline_ad_filter",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return cfg


@router.post("/ad-filter/run", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_run_offline_ad_filter(
    request: Request,
    payload: OfflineAdFilterRunIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = run_ad_filter_for_account(
        db,
        account_name=payload.account_name,
        save_dir=payload.save_dir,
        dry_run=payload.dry_run,
        trigger="manual",
    )
    if not payload.dry_run:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="offline_ad_filter.run",
            target_type="drive_account",
            target_id=str(res.get("account_name") or ""),
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            success=bool(res.get("ok")),
            detail=f"deleted={res.get('deleted_count')} dirs={res.get('deleted_dirs')}",
        )
        db.commit()
    return res


@router.get("/subscriptions", dependencies=[Depends(require_permissions(TASK_READ))])
def get_magnet_subscriptions(db: Session = Depends(get_db)):
    return {"items": list_magnet_subscriptions(db)}


@router.post("/subscriptions", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_magnet_subscription(
    request: Request,
    payload: MagnetSubscriptionCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = create_magnet_subscription(db, payload.model_dump())
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="magnet_subscription.create",
        target_type="magnet_subscription",
        target_id=str(item["id"]),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return item


@router.patch("/subscriptions/{sub_id}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_magnet_subscription(
    request: Request,
    sub_id: str,
    payload: MagnetSubscriptionUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = update_magnet_subscription(db, sub_id, payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="magnet_subscription.update",
        target_type="magnet_subscription",
        target_id=str(sub_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return item


@router.delete("/subscriptions/{sub_id}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_magnet_subscription_route(
    request: Request,
    sub_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    delete_magnet_subscription(db, sub_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="magnet_subscription.delete",
        target_type="magnet_subscription",
        target_id=str(sub_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return {"ok": True}


@router.post("/subscriptions/{sub_id}/run", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_run_magnet_subscription(
    request: Request,
    sub_id: str,
    payload: MagnetSubscriptionRunIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    dry_run = bool(payload.dry_run) if payload is not None else False
    res = run_magnet_subscription(db, sub_id, dry_run=dry_run, trigger="manual")
    if not dry_run:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="magnet_subscription.run",
            target_type="magnet_subscription",
            target_id=str(sub_id),
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"submitted={res.get('submitted_count')}",
        )
        db.commit()
    return res
