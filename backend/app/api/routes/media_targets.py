"""自建「外部媒体库目标」（Emby / Plex / 飞牛影视）的 API。

路由挂在 `/api/media-targets` 下（见 app/api/router.py）。权限不新造，复用任务那两档：
- 读（列表 / 查日志）：TASK_READ
- 写（新建 / 改 / 删 / 测试连接 / 刷新）：TASK_WRITE

行为约定：
- token 只入不出：响应里一律 `***`（有值）或 `null`（无值）；PATCH 时传 `***` 表示「保持原值」。
- `/test` 与 `/refresh` 会**真调** `app.extensions.plugins.{emby,plex,fnv}` 的类，并把结果写进
  `media_refresh_logs`；插件抛异常翻译成 `success=False` + `last_error`，HTTP 仍返回 200（不 500）。
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import bad_request, not_found
from app.core.net_safety import validate_outbound_url
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.models.media_post import ExternalMediaTarget, MediaRefreshLog
from app.schemas.media_post import (
    MASKED_TOKEN,
    MediaRefreshLogOut,
    MediaTargetCreateIn,
    MediaTargetOut,
    MediaTargetRefreshIn,
    MediaTargetRefreshOut,
    MediaTargetTestOut,
    MediaTargetUpdateIn,
    RemoteLibrariesOut,
    RemoteLibraryItemOut,
    mask_token,
)
from app.services import audit
from app.services.media_post import refresh as refresh_service

logger = logging.getLogger(__name__)
router = APIRouter()


def _audit(db: Session, current: CurrentUser, request: Request, *, action: str, target_type: str, target_id: str) -> None:
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )


def _decode_extra(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, ValueError):
        return None


def _to_out(target: ExternalMediaTarget) -> MediaTargetOut:
    """出参：敏感字段（token/password/secret/api_key）统一脱敏。"""
    return MediaTargetOut(
        id=target.id,
        name=target.name,
        kind=target.kind,
        url=target.url,
        token=mask_token(target.token),
        username=getattr(target, "username", None),
        password=mask_token(getattr(target, "password", None)),
        secret=mask_token(getattr(target, "secret", None)),
        api_key=mask_token(getattr(target, "api_key", None)),
        extra_config=_decode_extra(getattr(target, "extra_config_json", None)),
        library_id_or_path=target.library_id_or_path,
        path_prefix=target.path_prefix,
        enabled=bool(target.enabled),
        last_test_at=target.last_test_at,
        last_test_ok=target.last_test_ok,
        last_error=target.last_error,
        created_at=target.created_at,
        updated_at=target.updated_at,
    )


def _log_to_out(row: MediaRefreshLog) -> MediaRefreshLogOut:
    """出参：detail_json 解析回对象。"""
    detail = None
    if row.detail_json:
        try:
            detail = json.loads(row.detail_json)
        except (TypeError, ValueError):
            detail = row.detail_json
    return MediaRefreshLogOut(
        id=row.id,
        target_id=row.target_id,
        kind=row.kind,
        trigger=row.trigger,
        success=bool(row.success),
        message=row.message,
        detail=detail,
        created_at=row.created_at,
    )


def _get_target(db: Session, target_id: int) -> ExternalMediaTarget:
    target = db.get(ExternalMediaTarget, int(target_id))
    if target is None:
        raise not_found("media_target_not_found", f"媒体库目标不存在：{target_id}")
    return target


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------------------------------------------------------------- CRUD


@router.get("", response_model=list[MediaTargetOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_targets(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    """列出全部外部媒体库目标（token 已脱敏）。"""
    rows = db.execute(select(ExternalMediaTarget).order_by(ExternalMediaTarget.id.asc())).scalars().all()
    return [_to_out(row) for row in rows]


@router.post("", response_model=MediaTargetOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def create_target(
    request: Request,
    payload: MediaTargetCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """新建一个外部媒体库目标。"""
    kind = str(payload.kind or "").strip().lower()
    if kind not in ("emby", "plex", "fnv"):
        raise bad_request("media_target_kind_invalid", f"不支持的媒体库类型：{kind}")
    cleaned_url = payload.url.strip()
    try:
        validate_outbound_url(cleaned_url)
    except ValueError as exc:
        raise bad_request("MEDIA_TARGET_URL_INVALID", str(exc)) from exc
    target = ExternalMediaTarget(
        name=payload.name.strip(),
        kind=kind,
        url=cleaned_url,
        token=_clean_optional(payload.token),
        username=_clean_optional(payload.username),
        password=_clean_optional(payload.password),
        secret=_clean_optional(payload.secret),
        api_key=_clean_optional(payload.api_key),
        extra_config_json=json.dumps(payload.extra_config, ensure_ascii=False) if payload.extra_config else None,
        library_id_or_path=_clean_optional(payload.library_id_or_path),
        path_prefix=_clean_optional(payload.path_prefix),
        enabled=bool(payload.enabled),
    )
    db.add(target)
    db.flush()
    _audit(db, current, request, action="media_target.create", target_type="external_media_target", target_id=str(target.id))
    db.commit()
    db.refresh(target)
    return _to_out(target)


@router.patch("/{target_id:int}", response_model=MediaTargetOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_target(
    target_id: int,
    request: Request,
    payload: MediaTargetUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """局部更新目标；token 传 `***` 或省略表示保持原值。"""
    target = _get_target(db, target_id)
    data = payload.model_dump(exclude_unset=True)

    if "kind" in data and data["kind"] is not None:
        kind = str(data["kind"]).strip().lower()
        if kind not in ("emby", "plex", "fnv"):
            raise bad_request("media_target_kind_invalid", f"不支持的媒体库类型：{kind}")
        target.kind = kind
    if "name" in data and data["name"] is not None:
        target.name = str(data["name"]).strip()
    if "url" in data and data["url"] is not None:
        cleaned_url = str(data["url"]).strip()
        try:
            validate_outbound_url(cleaned_url)
        except ValueError as exc:
            raise bad_request("MEDIA_TARGET_URL_INVALID", str(exc)) from exc
        target.url = cleaned_url
    if "library_id_or_path" in data:
        target.library_id_or_path = _clean_optional(data["library_id_or_path"])
    if "path_prefix" in data:
        target.path_prefix = _clean_optional(data["path_prefix"])
    if "enabled" in data and data["enabled"] is not None:
        target.enabled = bool(data["enabled"])
    if "username" in data:
        target.username = _clean_optional(data["username"])
    if "extra_config" in data:
        extra = data["extra_config"]
        target.extra_config_json = json.dumps(extra, ensure_ascii=False) if isinstance(extra, dict) and extra else None
    for secret_field in ("token", "password", "secret", "api_key"):
        if secret_field in data:
            val = data[secret_field]
            text = "" if val is None else str(val).strip()
            if text and text != MASKED_TOKEN:
                setattr(target, secret_field, text)

    _audit(db, current, request, action="media_target.update", target_type="external_media_target", target_id=str(target.id))
    db.commit()
    db.refresh(target)
    return _to_out(target)


@router.delete("/{target_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_target(
    target_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除目标（连同它的刷新留痕一起级联删）。"""
    target = _get_target(db, target_id)
    _audit(db, current, request, action="media_target.delete", target_type="external_media_target", target_id=str(target.id))
    db.delete(target)
    db.commit()
    return {"ok": True, "deleted": int(target_id)}


# ---------------------------------------------------------------- 测试连接 / 刷新


@router.post(
    "/{target_id:int}/test",
    response_model=MediaTargetTestOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def test_target(
    target_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """真连一次目标服务器，结果写 MediaRefreshLog + 更新 last_test_*。失败也返回 200。"""
    target = _get_target(db, target_id)
    outcome = refresh_service.test_target(db, target, trigger="manual")
    _audit(db, current, request, action="media_target.test", target_type="external_media_target", target_id=str(target.id))
    db.commit()
    return MediaTargetTestOut(
        ok=bool(outcome["ok"]),
        target_id=int(target.id),
        kind=target.kind,
        message=outcome.get("message"),
        detail=outcome.get("detail"),
    )


@router.post(
    "/{target_id:int}/refresh",
    response_model=MediaTargetRefreshOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def refresh_target(
    target_id: int,
    request: Request,
    payload: MediaTargetRefreshIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """触发一次刷新（可带 paths）；结果写 MediaRefreshLog，失败不 500。"""
    target = _get_target(db, target_id)
    paths = list(getattr(payload, "paths", None) or [])
    outcome = refresh_service.refresh_target(db, target, paths=paths, trigger="manual")
    _audit(db, current, request, action="media_target.refresh", target_type="external_media_target", target_id=str(target.id))
    db.commit()
    return MediaTargetRefreshOut(
        ok=bool(outcome["ok"]),
        target_id=int(target.id),
        kind=target.kind,
        message=outcome.get("message"),
        detail=outcome.get("detail"),
    )


@router.get(
    "/{target_id:int}/remote-libraries",
    response_model=RemoteLibrariesOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_remote_libraries(
    target_id: int,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """拉取远端服务器（Emby / Plex / 飞牛影视）的媒体库列表。"""
    target = _get_target(db, target_id)
    outcome = refresh_service.list_remote_libraries(target)
    return RemoteLibrariesOut(
        ok=bool(outcome.get("ok")),
        target_id=int(target.id),
        kind=target.kind,
        libraries=[RemoteLibraryItemOut(**row) for row in (outcome.get("libraries") or [])],
        message=outcome.get("message"),
    )


@router.get(
    "/{target_id:int}/logs",
    response_model=list[MediaRefreshLogOut],
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def list_logs(
    target_id: int,
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """最近的刷新/测试留痕（新的在前）。"""
    _get_target(db, target_id)
    rows = refresh_service.recent_logs(db, target_id, limit=limit)
    return [_log_to_out(row) for row in rows]
