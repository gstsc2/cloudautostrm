from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps.long_task import long_task
from app.core.deps import CurrentUser, get_current_user, require_permissions, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.errors import bad_request, unauthorized
from app.core.permissions import DRIVE_ACCOUNT_WRITE, TASK_READ, TASK_WRITE
from app.core.settings import settings
from app.db.session import get_db
from app.schemas.dl302_settings import (
    DL302CASRapidDryRunIn,
    DL302CASRapidDryRunOut,
    DL302CASTaskItemOut,
    DL302CASTaskListOut,
    DL302CASTaskOut,
    DL302CasGenerateIn,
    DL302CasGenerateOut,
    DL302ConfigOut,
    DL302ConfigUpdateIn,
    DL302InternalCasRefreshIn,
    DL302InternalCasRefreshOut,
    DL302StrmGenerateIn,
    DL302StrmGenerateOut,
    DL302StrmPlatformMigrateJobIn,
    DL302StrmPlatformMigratePreviewIn,
    DL302StrmPlatformMigrateRollbackIn,
    DL302SupportedDriverOut,
)
from app.services import audit, strm_health
from app.services.dl302_strm_parts import platform_migrate as strm_platform_migrate
from app.services.dl302_cas import (
    cancel_dl302_cas_task,
    delete_dl302_cas_task,
    get_dl302_cas_task,
    handle_dl302_cas_root_dir_change,
    list_dl302_cas_task_items,
    list_dl302_cas_tasks,
    pause_dl302_cas_task,
    purge_dl302_cas_tasks,
    refresh_dl302_cas_output_directory_cache,
    resume_dl302_cas_task,
    submit_dl302_cas_task,
    submit_dl302_cas_task_delta,
)
from app.services.dl302_strm import (
    PreviewBusyError,
    audit_strm_prefixes_cached,
    cancel_strm_prefix_audit_job,
    cleanup_dl302_strm_outputs,
    ensure_strm_prefix_url,
    get_active_strm_sync_job,
    get_dl302_strm_summary,
    get_strm_prefix_audit_job,
    get_strm_sync_job,
    get_strm_sync_states,
    invalidate_strm_prefix_audit_cache,
    list_account_strm_sources,
    list_strm_source_accounts,
    pause_strm_account_scan,
    pause_strm_sync_job,
    preview_strm_directory,
    preview_strm_file,
    rebuild_dl302_strm,
    rewrite_strm_prefix,
    run_strm_sync,
    submit_strm_prefix_audit_job,
    submit_strm_sync_job,
)
from app.services.dl302_settings import get_or_create_dl302_setting, list_supported_dl302_drivers, load_dl302_config, update_dl302_setting
from app.thirdparty.dl302_grpc_client import reload_dl302  # noqa: F401


router = APIRouter()
logger = logging.getLogger(__name__)


def _require_internal_runtime_token(request: Request) -> None:
    expected = str(settings.internal_runtime_notify_token or "").strip()
    provided = str(request.headers.get("x-internal-token") or "").strip()
    if not expected or not provided or not secrets.compare_digest(provided, expected):
        raise unauthorized("DL302_INTERNAL_TOKEN_INVALID", "内部调用凭证无效")


def _build_dl302_config_out(
    db: Session,
    item,
    *,
    strm_rebuild_job_id: str | None = None,
) -> DL302ConfigOut:
    payload = load_dl302_config(item)
    payload["strm_summary"] = get_dl302_strm_summary(db, mode=str(payload.get("strm_mode") or "auto"))
    payload["strm_rebuild_job_id"] = strm_rebuild_job_id
    return DL302ConfigOut(**payload)


@router.get("/drivers", response_model=list[DL302SupportedDriverOut], dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_supported_drivers(db: Session = Depends(get_db)) -> list[DL302SupportedDriverOut]:
    return [DL302SupportedDriverOut(**item) for item in list_supported_dl302_drivers(db)]


@router.get("/config", response_model=DL302ConfigOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_config(request: Request, db: Session = Depends(get_db)) -> DL302ConfigOut:
    item = get_or_create_dl302_setting(db)
    payload = load_dl302_config(item)
    if not str(payload.get("strm_prefix_url") or "").strip():
        derived = ensure_strm_prefix_url(db, request=request, persist_if_empty=False)
        if derived:
            payload["strm_prefix_url"] = derived
    payload["strm_summary"] = get_dl302_strm_summary(db, mode=str(payload.get("strm_mode") or "auto"))
    return DL302ConfigOut(**payload)


@router.patch("/config", response_model=DL302ConfigOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
@long_task(module="dl302_strm", action="config_update", budget_s=120.0, task_name="保存 302/STRM 配置")
def patch_dl302_config(
    request: Request,
    payload: DL302ConfigUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DL302ConfigOut:
    previous_item = get_or_create_dl302_setting(db)
    previous_config = load_dl302_config(previous_item)
    item = update_dl302_setting(db, payload=payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.config.update",
        target_type="dl302_setting",
        target_id="config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(item)
    config = load_dl302_config(item)
    from app.services.playback_sync import notify_playback_sync

    # B-M3: 仅在 proxy_targets / intranet_cidrs / strm_root_dir 实际变更时才重载 :8097 反代，避免改其他选项踢断在播流
    proxy_reload_needed = any(
        (key in payload.model_fields_set) and (previous_config.get(key) != config.get(key))
        for key in ("proxy_targets", "intranet_cidrs", "strm_root_dir")
    )
    notify_playback_sync(
        reload_reverse_proxy=proxy_reload_needed,
        clear_dl2_cache=("dl2_url_token" in payload.model_fields_set),
    )
    # CAS 生成目录改动必须在 STRM 重建之前收尾：旧目录的残留缓存行会被 STRM 生成按前缀读到，
    # 新目录则要等刷新落库后才有内容，刷新完成时 _trigger_dl302_strm_after_scan 会再自动重建一次。
    cas_root_change = handle_dl302_cas_root_dir_change(
        db,
        previous_cas_root_dir=previous_config.get("cas_root_dir"),
        current_cas_root_dir=config.get("cas_root_dir"),
        source="dl302.config.cas_root_dir",
    )
    if bool(cas_root_change.get("changed")):
        logger.info(
            "dl302 cas root dir changed previous=%s current=%s purged_entries=%s purged_accounts=%s queued_accounts=%s skipped_accounts=%s",
            cas_root_change.get("previous_cas_root_dir"),
            cas_root_change.get("cas_root_dir"),
            cas_root_change.get("purged_entries"),
            cas_root_change.get("purged_account_ids"),
            cas_root_change.get("queued_account_ids"),
            cas_root_change.get("skipped_account_ids"),
        )
    rebuild_job_id: str | None = None
    # 仅在 STRM 开启、已配置访问前缀 URL 且全站至少存在 1 个已配 STRM 扫描路径的启用账号时，
    # 配置变更才触发 0-API 存量重写；0 已配路径账号（含纯播放号）仅保存配置，绝不触发空树重写或误删外部 /strm（STAGING-B1）
    _ready_strm_accounts = [
        acc
        for acc in list_strm_source_accounts(db)
        if list_account_strm_sources(config, acc)
    ]
    if (
        bool(config.get("strm_enabled"))
        and bool(str(config.get("strm_prefix_url") or "").strip())
        and bool(_ready_strm_accounts)
    ):
        strm_content_keys = (
            "strm_enabled",
            "strm_mode",
            "strm_layout",
            "strm_root_dir",
            "strm_prefix_url",
            "strm_include_cas_root_dir",
            "strm_embed_fid_anchor",
            "strm_source_priority",
            "cas_root_dir",
            "dl2_url_token",
        )
        strm_config_changed = any(
            (key in payload.model_fields_set) and (previous_config.get(key) != config.get(key))
            for key in strm_content_keys
        )
        if strm_config_changed:
            if (
                str(previous_config.get("strm_root_dir") or "") != str(config.get("strm_root_dir") or "")
                or str(previous_config.get("strm_mode") or "auto") != str(config.get("strm_mode") or "auto")
            ):
                cleanup_dl302_strm_outputs(
                    root_dir=str(previous_config.get("strm_root_dir") or "/strm"),
                    mode=str(previous_config.get("strm_mode") or "auto"),
                )
            # v2.46.1 / v2.50.0 (M-08) / v2.52.0: 仅当 STRM 内容核心配置真实变更时触发带进度条的 0-API 后台重写作业
            import os as _os
            from app.core.settings import settings as _app_settings
            from app.services.dl302_strm_parts.jobs import submit_strm_rebuild_job

            if _app_settings.environment == "test" or _os.environ.get("PYTEST_CURRENT_TEST"):
                result = rebuild_dl302_strm(
                    db,
                    request=request,
                    trigger="config_update",
                    persist_prefix_if_empty=True,
                )
                db.commit()
                db.refresh(item)
                if not bool(result.get("ok")):
                    logger.warning("dl302 strm rebuild skipped after config update: %s", result.get("message"))
            else:
                rebuild_job_id = submit_strm_rebuild_job(
                    db,
                    trigger="config_update",
                    persist_prefix_if_empty=True,
                )
    return _build_dl302_config_out(db, item, strm_rebuild_job_id=rebuild_job_id)


@router.post("/strm/generate", response_model=DL302StrmGenerateOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
@long_task(module="dl302_strm", action="strm_generate", budget_s=300.0, task_name="手动生成 STRM")
def post_dl302_strm_generate(
    request: Request,
    payload: DL302StrmGenerateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DL302StrmGenerateOut:
    # BUG-032: strm_enabled=False 时直接返回 ok=False，不再伪装 ok=True + total=0
    current_cfg = load_dl302_config(get_or_create_dl302_setting(db))
    if not bool(current_cfg.get("strm_enabled")):
        effective_mode = str(payload.mode or current_cfg.get("strm_mode") or "auto")
        if effective_mode not in {"auto", "independent"}:
            effective_mode = "auto"
        root_dir = str(current_cfg.get("strm_root_dir") or "/strm")
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="dl302.strm.generate",
            target_type="dl302_setting",
            target_id="config",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=False,
            detail="skipped=strm_disabled",
        )
        db.commit()
        return DL302StrmGenerateOut(
            ok=False,
            mode=effective_mode,  # type: ignore[arg-type]
            strm_root_dir=root_dir,
            message="STRM 未启用，请检查环境变量 STRM_ENABLED 设置",
        )

    # M-03: 0 个配置扫描路径的账号时拒绝执行生成，避免暗填并持久化 strm_prefix_url
    source_accounts = list_strm_source_accounts(db)
    has_ready_accounts = bool(
        source_accounts and any(list_account_strm_sources(current_cfg, acc) for acc in source_accounts)
    )
    if not has_ready_accounts:
        effective_mode = str(payload.mode or current_cfg.get("strm_mode") or "auto")
        if effective_mode not in {"auto", "independent"}:
            effective_mode = "auto"
        root_dir = str(current_cfg.get("strm_root_dir") or "/strm")
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="dl302.strm.generate",
            target_type="dl302_setting",
            target_id="config",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=False,
            detail="skipped=no_scan_path",
        )
        db.commit()
        return DL302StrmGenerateOut(
            ok=False,
            mode=effective_mode,  # type: ignore[arg-type]
            strm_root_dir=root_dir,
            message="当前没有已配置 STRM 扫描路径的启用网盘账号，请先前往「网盘账号」配置扫描目录",
        )

    result = rebuild_dl302_strm(
        db,
        request=request,
        trigger="manual",
        mode=payload.mode,
        persist_prefix_if_empty=bool(payload.persist_prefix_if_empty),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.generate",
        target_type="dl302_setting",
        target_id="config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(result.get("ok")),
        detail=f"mode={result.get('mode') or payload.mode or ''}",
    )
    db.commit()
    return DL302StrmGenerateOut(**result)


class DL302StrmHealthCheckIn(BaseModel):
    probe_http: bool = False
    auto_heal: bool = False
    limit: int = Field(default=500, ge=1, le=5000)


@router.post("/strm/health-check", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_health_check(
    request: Request,
    payload: DL302StrmHealthCheckIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-039: STRM 死链巡检与一键自愈重建。"""
    body = payload or DL302StrmHealthCheckIn()
    res = strm_health.run_strm_health_check(
        db,
        probe_http=bool(body.probe_http),
        auto_heal=bool(body.auto_heal),
        limit=int(body.limit),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.health_check",
        target_type="dl302_setting",
        target_id="strm",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"checked={res.get('checked')} broken={res.get('broken')} healed={res.get('healed')}",
    )
    db.commit()
    return res


class DL302StrmRewritePrefixIn(BaseModel):
    new_prefix: str = Field(min_length=8, max_length=512)
    old_prefix: str | None = Field(default=None, max_length=512)
    root_dir: str | None = Field(default=None, max_length=512)
    dry_run: bool = True
    backup: bool = True
    apply_to_config: bool = False


class DL302StrmSyncIn(BaseModel):
    mode: str = Field(default="incremental", pattern="^(full|incremental)$")
    account_ids: list[int] | None = None
    dry_run: bool = False
    prune_orphans: bool = False
    refresh_first: bool = True
    include_staging: bool = False
    request_interval_sec: float | None = Field(default=None, ge=0.2, le=30.0)
    max_concurrency: int | None = Field(default=None, ge=1, le=4)
    skip_static_if_cached: bool | None = None
    force_empty_overwrite: bool = False


@router.get("/strm/prefix-audit", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_prefix_audit(refresh: bool = Query(default=False)):
    """F-057 / P0-2: 审计磁盘上现有 .strm 文件的播放地址前缀分布（抽样 + TTL 缓存 + Single-Flight，磁盘遍历期间不占 DB 连接）。"""
    return audit_strm_prefixes_cached(force=refresh)


@router.post("/strm/prefix-audit/jobs", dependencies=[Depends(require_permissions(TASK_READ))])
def post_dl302_strm_prefix_audit_job():
    """v2.45.7: 提交 PB 级后台全量不抽样 STRM 前缀审计作业（单飞防重入、0 DB 长连接、可随时取消）。"""
    return submit_strm_prefix_audit_job()


@router.get("/strm/prefix-audit/jobs/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_prefix_audit_job_detail(job_id: str):
    """v2.45.7: 查询后台全量 STRM 前缀审计作业进度与结果。"""
    from app.core.errors import not_found

    snap = get_strm_prefix_audit_job(job_id)
    if snap is None:
        raise not_found("STRM_PREFIX_AUDIT_JOB_NOT_FOUND", f"未找到前缀审计作业：{job_id}")
    return {"ok": True, **snap}


@router.post("/strm/prefix-audit/jobs/{job_id}/cancel", dependencies=[Depends(require_permissions(TASK_READ))])
def post_dl302_strm_prefix_audit_job_cancel(job_id: str):
    """v2.45.7: 取消运行中或排队中的后台全量 STRM 前缀审计作业。"""
    from app.core.errors import not_found

    snap = cancel_strm_prefix_audit_job(job_id)
    if snap is None:
        raise not_found("STRM_PREFIX_AUDIT_JOB_NOT_FOUND", f"未找到前缀审计作业：{job_id}")
    return {"ok": True, **snap}


@router.get("/strm/preview", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_preview(
    request: Request,
    dir_path: str = Query(default="", max_length=1024),
    view: str = Query(default="disk", pattern="^(disk|planned)$"),
    q: str = Query(default="", max_length=256),
    limit: int = Query(default=100, ge=10, le=500),
    accounts_only: bool = Query(default=False),
):
    """P0-2 / v2.56.1: 只读预览 STRM 目录树或仅返回各网盘目录缓存状态（accounts_only=true 毫秒返回不触发全库差异扫描）。"""
    from app.core.errors import ApiError, bad_request

    try:
        return preview_strm_directory(
            None,
            request=request,
            dir_path=dir_path,
            view=view,
            q=q,
            limit=limit,
            accounts_only=accounts_only,
        )
    except ValueError as exc:
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", str(exc)) from exc
    except PreviewBusyError as exc:
        raise ApiError(code="STRM_PREVIEW_BUSY", message=str(exc), http_status=429) from exc


@router.get("/strm/file-preview", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_file_preview(
    request: Request,
    rel_path: str = Query(..., min_length=1, max_length=1024),
):
    """P2-2 (M-21): 只读查看单个 .strm / .nfo / -mediainfo.json 文件内容，按需短会话 + 单文件反推，不持长连接池。"""
    return preview_strm_file(None, request=request, rel_path=rel_path)


@router.post("/strm/rewrite-prefix", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_rewrite_prefix(
    request: Request,
    payload: DL302StrmRewritePrefixIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-057: 原地批量替换 .strm 首行地址前缀（支持 dry-run、ZIP 备份与同步更新配置）。"""
    from app.core.errors import bad_request
    from app.core.net_safety import is_path_within
    from pathlib import Path

    if payload.root_dir:
        cfg = load_dl302_config(get_or_create_dl302_setting(db))
        allowed_root = Path(str(cfg.get("strm_root_dir") or "/strm")).resolve()
        if not is_path_within(Path(payload.root_dir).resolve(), allowed_root, strict_child=False):
            raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", f"root_dir 必须位于已配置的 STRM 根目录（{allowed_root}）内")
    try:
        res = rewrite_strm_prefix(
            db,
            new_prefix=payload.new_prefix,
            old_prefix=payload.old_prefix,
            root_dir=payload.root_dir,
            dry_run=bool(payload.dry_run),
            backup=bool(payload.backup),
            apply_to_config=bool(payload.apply_to_config),
        )
    except ValueError as exc:
        raise bad_request("STRM_PREFIX_INVALID", str(exc)) from exc

    if not payload.dry_run:
        invalidate_strm_prefix_audit_cache()

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.rewrite_prefix",
        target_type="dl302_setting",
        target_id="strm",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"dry_run={payload.dry_run} changed={res.get('changed', 0)}",
    )
    db.commit()
    return res


@router.get("/strm/migrate/browse-dirs", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_migrate_browse_dirs(
    path: str | None = Query(default=None, max_length=1024),
):
    """只读浏览允许根（/strm、/media、/downloads）内的目录，供跨平台迁移选择源/目标路径（无长 DB 会话）。"""
    return strm_platform_migrate.browse_migration_dirs(None, raw_path=path)


@router.post("/strm/migrate/preview", dependencies=[Depends(require_permissions(TASK_READ))])
def post_dl302_strm_migrate_preview(
    request: Request,
    payload: DL302StrmPlatformMigratePreviewIn,
):
    """跨平台 STRM 原地改写或本地 NFO/海报导入预演（Dry-Run，零写盘、零删文件，短会话读缓存后立即释放）。"""
    return strm_platform_migrate.preview_platform_strm_migration(
        None,
        request=request,
        mode=payload.mode,
        source_dir=payload.source_dir,
        target_dir=payload.target_dir,
        account_ids=payload.account_ids,
        strip_prefix=payload.strip_prefix,
        prepend_prefix=payload.prepend_prefix,
        only_matched_strm_dirs=bool(payload.only_matched_strm_dirs),
        overwrite_existing=bool(payload.overwrite_existing),
        transfer_mode=payload.transfer_mode,
        auto_queue_missing_nfo=bool(payload.auto_queue_missing_nfo),
        prune_orphan_strm=bool(payload.prune_orphan_strm),
    )


@router.post("/strm/migrate/preview/jobs", dependencies=[Depends(require_permissions(TASK_READ))])
def post_dl302_strm_migrate_preview_job(
    request: Request,
    payload: DL302StrmPlatformMigratePreviewIn,
):
    """提交后台异步预演分析任务（Dry-Run，零写盘、无长 DB 会话，支持实时进度轮询与页面刷新续传）。"""
    return strm_platform_migrate.submit_platform_strm_preview_job(
        None,
        request=request,
        mode=payload.mode,
        source_dir=payload.source_dir,
        target_dir=payload.target_dir,
        account_ids=payload.account_ids,
        strip_prefix=payload.strip_prefix,
        prepend_prefix=payload.prepend_prefix,
        only_matched_strm_dirs=bool(payload.only_matched_strm_dirs),
        overwrite_existing=bool(payload.overwrite_existing),
        transfer_mode=payload.transfer_mode,
        auto_queue_missing_nfo=bool(payload.auto_queue_missing_nfo),
        prune_orphan_strm=bool(payload.prune_orphan_strm),
    )


@router.get("/strm/migrate/preview/jobs/active", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_migrate_active_preview_job(
    mode: str | None = Query(default=None, max_length=32),
):
    """查询当前运行中或最近一次预演任务快照（用于页面刷新自动恢复实时进度条或最近一次预演结果）。"""
    return strm_platform_migrate.get_active_platform_strm_preview_job(mode=mode)


@router.get("/strm/migrate/preview/jobs/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_migrate_preview_job(job_id: str):
    """按 job_id 查询异步预演任务实时进度与最终分析结果。"""
    return strm_platform_migrate.get_platform_strm_preview_job(job_id)


@router.post("/strm/migrate/preview/jobs/{job_id}/cancel", dependencies=[Depends(require_permissions(TASK_READ))])
def post_dl302_strm_migrate_preview_cancel(job_id: str):
    """取消正在运行的跨平台迁移异步预演分析任务。"""
    return strm_platform_migrate.cancel_platform_strm_preview_job(job_id)


@router.post("/strm/migrate/jobs", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_migrate_job(
    request: Request,
    payload: DL302StrmPlatformMigrateJobIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """提交后台异步跨平台 STRM 原地改写（保 NFO/海报）或只读本地元数据导入任务。"""
    res = strm_platform_migrate.submit_platform_strm_migrate_job(
        db,
        request=request,
        mode=payload.mode,
        source_dir=payload.source_dir,
        target_dir=payload.target_dir,
        account_ids=payload.account_ids,
        strip_prefix=payload.strip_prefix,
        prepend_prefix=payload.prepend_prefix,
        only_matched_strm_dirs=bool(payload.only_matched_strm_dirs),
        overwrite_existing=bool(payload.overwrite_existing),
        transfer_mode=payload.transfer_mode,
        backup=bool(payload.backup),
        auto_queue_missing_nfo=bool(payload.auto_queue_missing_nfo),
        prune_orphan_strm=bool(payload.prune_orphan_strm),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.platform_migrate.start",
        target_type="dl302_setting",
        target_id=str(res.get("job_id") or "strm_migrate"),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"mode={payload.mode} src={payload.source_dir or '-'} dst={payload.target_dir or '-'}",
    )
    db.commit()
    return res


@router.get("/strm/migrate/jobs/active", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_migrate_active_job():
    """查询当前活动或最近一次跨平台迁移作业进度及可回滚 ZIP 备份列表。"""
    return strm_platform_migrate.get_active_platform_migrate_job()


@router.post("/strm/migrate/jobs/{job_id}/pause", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_migrate_pause(
    request: Request,
    job_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """安全暂停运行中的跨平台 STRM/元数据迁移任务。"""
    res = strm_platform_migrate.pause_platform_migrate_job(job_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.platform_migrate.pause",
        target_type="dl302_setting",
        target_id=str(job_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:200],
    )
    db.commit()
    return res


@router.post("/strm/migrate/rollback", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_migrate_rollback(
    request: Request,
    payload: DL302StrmPlatformMigrateRollbackIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """从跨平台原地改写自动生成的 ZIP 备份原子还原旧 `.strm` 文件。"""
    res = strm_platform_migrate.rollback_platform_strm_migration(
        db,
        backup_filename=payload.backup_filename,
        target_dir=payload.target_dir,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.platform_migrate.rollback",
        target_type="dl302_setting",
        target_id=str(payload.backup_filename),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"restored={res.get('restored', 0)} target={res.get('target_dir', '')}",
    )
    db.commit()
    return res


@router.post("/strm/reconcile", dependencies=[Depends(require_permissions(TASK_WRITE))])
@long_task(module="strm_reconcile", action="reconcile", budget_s=180.0, task_name="孤儿 STRM 对账")
def post_dl302_strm_reconcile(
    request: Request,
    dry_run: bool = Query(False),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """R2-52: 手动触发孤儿 .strm 对账，孤儿移入 .trash/ 而非直接删除。"""
    from app.services.dl302_strm import reconcile_orphan_strm_files

    try:
        res = reconcile_orphan_strm_files(db, dry_run=dry_run, trigger="manual")
    except ValueError as exc:
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", str(exc)) from exc
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.reconcile",
        target_type="dl302_setting",
        target_id="strm",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"dry_run={dry_run} orphans={res.get('orphan_count', 0)} trashed={res.get('trashed_count', 0)}",
    )
    db.commit()
    return res


def _run_reconcile_with_optional_override(request: Request, *, sample_limit: int) -> dict:
    """F-M12: 生产环境零长 DB 会话执行三方对账；若测试显式 override get_db 则透传测试会话。"""
    from app.services.three_way_reconcile import build_three_way_reconcile

    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_fn = overrides.get(get_db)
    if callable(override_fn):
        res = override_fn()
        if hasattr(res, "__next__"):
            test_db = next(res)
            try:
                return build_three_way_reconcile(test_db, sample_limit=sample_limit)
            finally:
                next(res, None)
        return build_three_way_reconcile(res, sample_limit=sample_limit)
    return build_three_way_reconcile(None, sample_limit=sample_limit)


@router.get("/reconcile/three-way", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_dl302_three_way_reconcile(
    request: Request,
    sample_limit: int = Query(80, ge=10, le=5000),
    limit: int | None = Query(None, ge=10, le=5000),
    include_drive_scan: bool = Query(False),
    job_id: str | None = Query(None),
):
    """v2.9.0 / F-070 / F-M12: 三方差集只读对账（短会话解耦，磁盘遍历零持 DB 连接）。
    - 默认（include_drive_scan=false）：保持同步快速返回（缓存 ↔ STRM ↔ 外部媒体库，<1s）。
    - include_drive_scan=true：启动后台网盘实时列举任务并立即 HTTP 202 返回 job_id。
    - 传 job_id：查询指定后台对账任务的进度与报告。
    """
    from fastapi.responses import JSONResponse
    from app.core.errors import not_found
    from app.services.three_way_reconcile import (
        get_three_way_reconcile_job,
        start_three_way_drive_scan_job,
    )

    if job_id:
        job = get_three_way_reconcile_job(job_id)
        if job is None:
            raise not_found("RECONCILE_JOB_NOT_FOUND", f"对账任务 {job_id} 不存在或已过期")
        return job
    effective_limit = int(limit) if limit is not None else int(sample_limit)
    if include_drive_scan:
        queued = start_three_way_drive_scan_job(limit=effective_limit)
        return JSONResponse(status_code=202, content=queued)
    return _run_reconcile_with_optional_override(request, sample_limit=effective_limit)


@router.get("/reconcile/jobs/{job_id}", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_dl302_reconcile_job(job_id: str):
    """F-070: 查询后台网盘实时三方对账任务进度与结果。"""
    from app.core.errors import not_found
    from app.services.three_way_reconcile import get_three_way_reconcile_job

    job = get_three_way_reconcile_job(job_id)
    if job is None:
        raise not_found("RECONCILE_JOB_NOT_FOUND", f"对账任务 {job_id} 不存在或已过期")
    return job


@router.get("/reconcile/export", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def export_dl302_reconcile_report(
    request: Request,
    format: str = Query("csv", pattern="^(csv|json)$"),
    include_drive_scan: bool = Query(False),
    job_id: str | None = Query(None),
):
    """F-070 / F-M12: 导出三方差集对账报告（CSV UTF-8 BOM / JSON 附件下载，零长 DB 会话）。"""
    import json as _json
    from datetime import datetime, timezone
    from fastapi.responses import Response
    from app.core.errors import not_found
    from app.services.three_way_reconcile import (
        export_three_way_reconcile_csv,
        get_latest_drive_scan_report,
        get_three_way_reconcile_job,
    )

    report: dict | None = None
    if job_id:
        job = get_three_way_reconcile_job(job_id)
        if job is None or not isinstance(job.get("report"), dict):
            raise not_found("RECONCILE_REPORT_NOT_READY", "指定对账任务不存在或尚未完成")
        report = job["report"]
    elif include_drive_scan:
        report = get_latest_drive_scan_report()
        if report is None:
            report = _run_reconcile_with_optional_override(request, sample_limit=5000)
    else:
        report = _run_reconcile_with_optional_override(request, sample_limit=5000)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if format == "json":
        body = _json.dumps(report, ensure_ascii=False, indent=2)
        return Response(
            content=body.encode("utf-8"),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="reconcile-report-{stamp}.json"'},
        )
    csv_text = export_three_way_reconcile_csv(report)
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="reconcile-report-{stamp}.csv"'},
    )


class ThreeWayRepairIn(BaseModel):
    action: str = Field(..., pattern="^(generate_missing_strm|trash_orphans|refresh_targets)$")


@router.post("/reconcile/repair", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_three_way_repair(
    request: Request,
    payload: ThreeWayRepairIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.9.0: 三方差集一键修复（补生成缺失 STRM / 孤儿移入 .trash/ / 刷新外部媒体库）。"""
    from app.services.three_way_reconcile import repair_three_way_reconcile

    res = repair_three_way_reconcile(db, action=payload.action)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=f"dl302.reconcile.{payload.action}",
        target_type="dl302_setting",
        target_id="strm",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:200],
    )
    db.commit()
    return res


@router.post("/strm/sync", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_sync(
    request: Request,
    payload: DL302StrmSyncIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-060: 显式 STRM 全量同步（默认不删孤儿）或增量同步（合并 manifest 绝不删）。"""
    body = payload or DL302StrmSyncIn()
    res = run_strm_sync(
        db,
        request=request,
        mode=body.mode,
        account_ids=body.account_ids,
        dry_run=bool(body.dry_run),
        prune_orphans=bool(body.prune_orphans),
        refresh_first=bool(body.refresh_first),
        include_staging=bool(body.include_staging),
        request_interval_sec=body.request_interval_sec,
        max_concurrency=body.max_concurrency,
        skip_static_if_cached=body.skip_static_if_cached,
        force_empty_overwrite=bool(body.force_empty_overwrite),
        trigger="manual",
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=f"dl302.strm.sync.{body.mode}",
        target_type="dl302_setting",
        target_id="strm",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"mode={body.mode} added={res.get('added', 0)} updated={res.get('updated', 0)} pruned={res.get('pruned', 0)}",
    )
    db.commit()
    return res


@router.post("/strm/sync/jobs", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_sync_job(
    request: Request,
    payload: DL302StrmSyncIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """提交后台异步 STRM 全量/增量同步任务（支持大库进度条、可调间隔/并发与手动安全暂停续扫）。"""
    body = payload or DL302StrmSyncIn()
    res = submit_strm_sync_job(
        db,
        request=request,
        mode=body.mode,
        account_ids=body.account_ids,
        dry_run=bool(body.dry_run),
        prune_orphans=bool(body.prune_orphans),
        refresh_first=bool(body.refresh_first),
        include_staging=bool(body.include_staging),
        request_interval_sec=body.request_interval_sec,
        max_concurrency=body.max_concurrency,
        skip_static_if_cached=body.skip_static_if_cached,
        force_empty_overwrite=bool(body.force_empty_overwrite),
        trigger="manual",
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=f"dl302.strm.sync.job.{body.mode}",
        target_type="dl302_setting",
        target_id=str(res.get("job_id") or "strm"),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"mode={body.mode} accounts={body.account_ids or 'all'} interval={body.request_interval_sec} conc={body.max_concurrency}",
    )
    db.commit()
    return res


@router.get("/strm/sync/jobs/active", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_sync_job_active(db: Session = Depends(get_db)):
    """查询当前活动/最近一次后台 STRM 同步任务及未完成扫盘断点列表。"""
    return get_active_strm_sync_job(db)


@router.get("/strm/sync/jobs/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_sync_job_detail(job_id: str):
    """轮询指定后台 STRM 同步任务实时进度。"""
    return get_strm_sync_job(job_id)


@router.post("/strm/sync/jobs/{job_id}/pause", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_sync_job_pause(
    request: Request,
    job_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """安全暂停运行中的后台 STRM 同步任务并落盘断点，供下次继续续扫。"""
    res = pause_strm_sync_job(job_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.sync.job.pause",
        target_type="dl302_setting",
        target_id=str(job_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:200],
    )
    db.commit()
    return res


@router.post("/strm/sync/accounts/{account_id}/pause", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_sync_account_pause(
    request: Request,
    account_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.46.2: 安全暂停指定账号正在后台运行的目录缓存扫盘并保留断点。"""
    res = pause_strm_account_scan(account_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.sync.account.pause",
        target_type="drive_account",
        target_id=str(account_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:200],
    )
    db.commit()
    return res


@router.get("/strm/sync/state", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_sync_state(db: Session = Depends(get_db)):
    """F-060: 查询各账号最近一次 STRM 全量/增量同步状态。"""
    return get_strm_sync_states(db)


@router.get("/cas/engine", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_cas_engine_info() -> dict[str, object]:
    """v2.32.0: 查询自研 Python CAS 引擎状态、支持秒传网盘与哈希复用缓存统计。"""
    from app.services import core_client

    return core_client.get_cas_engine_stats()


@router.post("/cas/accounts/{account_id}/tasks", response_model=DL302CasGenerateOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_cas_task(
    request: Request,
    account_id: int,
    payload: DL302CasGenerateIn = Body(default=DL302CasGenerateIn()),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DL302CasGenerateOut:
    from app.db.session import with_db_retry
    from app.services import operation_logs

    rid = getattr(getattr(request, "state", None), "rid", None)
    try:
        if payload.base_path or payload.dir_paths or payload.file_paths:
            task = submit_dl302_cas_task_delta(
                int(account_id),
                db,
                base_path=payload.base_path,
                dir_paths=payload.dir_paths,
                file_paths=payload.file_paths,
                fast_compute=bool(payload.fast_compute),
            )
        else:
            task = submit_dl302_cas_task(int(account_id), db, fast_compute=bool(payload.fast_compute))
    except Exception as exc:
        try:
            db.rollback()
        except Exception as rb_exc:
            logger.debug("CAS submit rollback skipped: %s", rb_exc)
        operation_logs.write_operation_log(
            None,
            module="dl302_cas",
            action="submit",
            status="failed",
            trigger="manual",
            target_type="drive_account",
            target_id=str(account_id),
            summary=f"提交 CAS 任务失败（账号 #{account_id}）",
            error_message=str(getattr(exc, "message", None) or exc)[:1000],
        )
        raise

    # R2-74: 审计与提交走统一 with_db_retry（撞锁自动 rollback 重试；耗尽后抛原锁异常由全局 handler 映射 503 DB_BUSY）
    def _commit_audit() -> None:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="dl302.cas.submit",
            target_type="drive_account",
            target_id=str(account_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"task_id={task.get('task_id')}",
        )
        db.commit()

    try:
        with_db_retry(db, _commit_audit, attempts=3, base_delay=0.35, module="dl302_cas", action="submit", rid=rid)
    except Exception as exc:
        operation_logs.write_operation_log(
            None,
            module="dl302_cas",
            action="submit",
            status="failed",
            trigger="manual",
            target_type="drive_account",
            target_id=str(account_id),
            summary=f"CAS 任务已提交但写审计失败（task_id={task.get('task_id')}）",
            error_message=str(exc)[:1000],
        )
        raise

    operation_logs.write_operation_log(
        None,
        module="dl302_cas",
        action="submit",
        status="success",
        trigger="manual",
        target_type="drive_account",
        target_id=str(account_id),
        summary=f"提交 CAS 任务 {task.get('task_id')}（fast={bool(payload.fast_compute)}）",
    )
    return DL302CasGenerateOut(
        ok=True,
        task=DL302CASTaskOut(**task),
        message="CAS 任务已提交",
    )


@router.post("/internal/cas/refresh-lsdir", response_model=DL302InternalCasRefreshOut)
def post_dl302_internal_cas_refresh_lsdir(
    request: Request,
    payload: DL302InternalCasRefreshIn,
    db: Session = Depends(get_db),
) -> DL302InternalCasRefreshOut:
    _require_internal_runtime_token(request)
    result = refresh_dl302_cas_output_directory_cache(
        db,
        drive_type=payload.drive_type,
        account=payload.account,
        task_id=payload.task_id,
        relative_dir_paths=payload.relative_dir_paths,
    )
    return DL302InternalCasRefreshOut(**result)


@router.get("/cas/accounts/{account_id}/tasks", response_model=DL302CASTaskListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_cas_task_list(account_id: int, db: Session = Depends(get_db)) -> DL302CASTaskListOut:
    tasks = list_dl302_cas_tasks(int(account_id), db, limit=5)
    return DL302CASTaskListOut(tasks=[DL302CASTaskOut(**item) for item in tasks])


@router.get("/cas/tasks/{task_id}", response_model=DL302CASTaskOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_cas_task_detail(task_id: str) -> DL302CASTaskOut:
    return DL302CASTaskOut(**get_dl302_cas_task(task_id))


@router.get("/cas/tasks/{task_id}/items", response_model=list[DL302CASTaskItemOut], dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_cas_task_item_list(task_id: str) -> list[DL302CASTaskItemOut]:
    return [DL302CASTaskItemOut(**item) for item in list_dl302_cas_task_items(task_id)]


@router.post(
    "/cas/accounts/{account_id}/rapid-dry-run",
    response_model=DL302CASRapidDryRunOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def post_dl302_cas_rapid_dry_run(
    account_id: int,
    payload: DL302CASRapidDryRunIn,
    db: Session = Depends(get_db),
) -> DL302CASRapidDryRunOut:
    """v2.36.2: 单文件只读秒传试算（绝不建任务、绝不写 .cas、绝不在目标网盘创建任何文件）。"""
    from app.services import core_client
    from app.services.dl302_cas import resolve_account

    if core_client.get_core_mode() == "absent":
        core_client.raise_core_unavailable("原生 CAS 引擎")

    account = resolve_account(int(account_id), db)
    result = core_client.dry_run_cas_rapid_probe(
        db,
        account=account,
        file_path=payload.file_path,
        target_account_ids=payload.target_account_ids,
        allow_stream_hash=bool(payload.allow_stream_hash),
        hashes_override=payload.hashes,
        file_size_override=payload.file_size,
    )
    return DL302CASRapidDryRunOut(**result)


@router.post("/cas/tasks/{task_id}/pause", response_model=DL302CASTaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_cas_task_pause(
    request: Request,
    task_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DL302CASTaskOut:
    task = pause_dl302_cas_task(task_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.pause",
        target_type="dl302_cas_task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return DL302CASTaskOut(**task)


@router.post("/cas/tasks/{task_id}/resume", response_model=DL302CASTaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_cas_task_resume(
    request: Request,
    task_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DL302CASTaskOut:
    task = resume_dl302_cas_task(task_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.resume",
        target_type="dl302_cas_task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return DL302CASTaskOut(**task)


@router.post("/cas/tasks/{task_id}/cancel", response_model=DL302CASTaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_cas_task_cancel(
    request: Request,
    task_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DL302CASTaskOut:
    task = cancel_dl302_cas_task(task_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.cancel",
        target_type="dl302_cas_task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return DL302CASTaskOut(**task)


class DL302CasTaskPurgeIn(BaseModel):
    account_id: int | None = None
    statuses: list[str] | None = Field(default=None, description="默认清理全部终态（failed/done/success/cancelled），也可指定子集")


class DL302CasLegacyMigrateIn(BaseModel):
    dry_run: bool = True
    limit: int = Field(default=50, ge=1, le=200)


class DL302CasAssetCleanupIn(BaseModel):
    dry_run: bool = True


@router.get("/cas/assets", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_cas_assets(
    filter_mode: str = Query(default="all", pattern="^(all|multi|single|orphan)$"),
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """返回本地 CAS 多源灾备资产覆盖率、各盘副本分布与孤儿清单列表。"""
    from app.services import core_client

    return core_client.list_cas_assets(db, filter_mode=filter_mode, q=q, limit=limit)


@router.post("/cas/assets/cleanup", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_cas_assets_cleanup(
    request: Request,
    payload: DL302CasAssetCleanupIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """预览或一键清理无启用源账号/损坏的孤儿 `.cas` 清单。"""
    from app.services import core_client

    body = payload or DL302CasAssetCleanupIn()
    res = core_client.cleanup_orphan_cas_manifests(db, dry_run=bool(body.dry_run))
    if not body.dry_run:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="dl302.cas.purge",
            target_type="dl302_cas",
            target_id="orphan_manifests",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"deleted_orphans={res.get('deleted', 0)}",
        )
        db.commit()
    return res


@router.post("/cas/migrate-legacy", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_cas_migrate_legacy(
    request: Request,
    payload: DL302CasLegacyMigrateIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """扫描目录缓存中尚未被本地 cas_store 纳管的旧版 CASX `.cas` 侧车，支持预览统计或批量跨盘秒传转换。"""
    from app.services import core_client

    body = payload or DL302CasLegacyMigrateIn()
    res = core_client.migrate_legacy_casx_files(
        db,
        dry_run=bool(body.dry_run),
        limit=int(body.limit),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.migrate_legacy",
        target_type="dl302_cas",
        target_id="legacy_casx",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=f"dry_run={body.dry_run} unmanaged={res.get('unmanaged_count', 0)} converted={res.get('converted', 0)}",
    )
    db.commit()
    return res


@router.post("/cas/tasks/purge", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_cas_tasks_purge(
    request: Request,
    payload: DL302CasTaskPurgeIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    result = purge_dl302_cas_tasks(
        db,
        account_id=payload.account_id if payload else None,
        statuses=payload.statuses if payload else None,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.purge",
        target_type="dl302_cas_task",
        target_id=str(payload.account_id) if (payload and payload.account_id is not None) else "all",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"deleted_tasks={result.get('deleted_tasks', 0)} statuses={result.get('statuses')}",
    )
    db.commit()
    return result


@router.delete("/cas/tasks/{task_id}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_dl302_cas_task_route(
    request: Request,
    task_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    result = delete_dl302_cas_task(task_id, db=db)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.delete",
        target_type="dl302_cas_task",
        target_id=str(task_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return result


class StrmBackfillNfoIn(BaseModel):
    dir_prefix: str | None = Field(default=None, max_length=500)
    mode: str = Field(default="missing_only", pattern="^(missing_only|overwrite)$")
    download_images: bool = True
    download_episode_thumbs: bool = False
    async_mode: bool = False
    concurrency: int = Field(default=3, ge=1, le=6)
    tmdb_qps: float = Field(default=5.0, ge=0.5, le=12.0)


@router.post("/strm/backfill-nfo", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_backfill_nfo(
    request: Request,
    payload: StrmBackfillNfoIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """R2-90 / v2.52.0: 扫描本地 STRM 库并补齐缺失的 movie.nfo / tvshow.nfo / poster.jpg / fanart.jpg（支持异步后台进度与限速并发）。"""
    from app.services.media_post.nfo import backfill_strm_nfo_and_artwork
    from app.services.strm_scrape import scraper

    body = payload or StrmBackfillNfoIn()
    if body.async_mode:
        res = scraper.submit_scrape_job(
            dir_prefix=body.dir_prefix,
            mode=body.mode,
            download_images=body.download_images,
            download_episode_thumbs=body.download_episode_thumbs,
            auto_refresh_index=True,
            concurrency=body.concurrency,
            tmdb_qps=body.tmdb_qps,
        )
    else:
        res = backfill_strm_nfo_and_artwork(
            db,
            dir_prefix=body.dir_prefix,
            mode=body.mode,
            download_images=body.download_images,
            download_episode_thumbs=body.download_episode_thumbs,
            concurrency=body.concurrency,
            tmdb_qps=body.tmdb_qps,
        )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.backfill_nfo",
        target_type="strm",
        target_id=body.dir_prefix or "all",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok", True)),
    )
    db.commit()
    return res


class CasAutomationConfigIn(BaseModel):
    enabled: bool = False
    event_trigger_enabled: bool = False
    debounce_seconds: int = Field(default=60, ge=10, le=600)
    schedule_enabled: bool = False
    schedule_hour: int = Field(default=3, ge=0, le=23)
    schedule_minute: int = Field(default=30, ge=0, le=59)
    fast_compute_only: bool = True
    max_files_per_run: int = Field(default=20, ge=1, le=500)
    max_bytes_per_run_gb: int = Field(default=50, ge=1, le=1000)
    quiet_window_enabled: bool = False
    quiet_window_start: str = "01:00"
    quiet_window_end: str = "06:30"
    account_ids: list[int] = Field(default_factory=list)
    target_account_ids: list[int] = Field(default_factory=list)


class CasAutomationRunIn(BaseModel):
    account_id: int | None = None
    force_ignore_quiet: bool = True


@router.get("/cas/automation", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_cas_automation(db: Session = Depends(get_db)) -> dict[str, object]:
    """v2.45.0: 查询 CAS 自动化配置与防抖队列/最近运行状态。"""
    from app.services.cas_automation import get_cas_automation_status

    return get_cas_automation_status(db)


@router.put("/cas/automation", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_dl302_cas_automation(
    request: Request,
    payload: CasAutomationConfigIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """v2.45.0: 更新 CAS 自动化配置并热重载夜间低峰定时补漏任务。"""
    from app.services.cas_automation import get_cas_automation_status, save_cas_automation_config

    save_cas_automation_config(db, payload.model_dump())
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.automation.update",
        target_type="cas_automation",
        target_id="global",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return get_cas_automation_status(db)


@router.post("/cas/automation/run", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_cas_automation_run(
    request: Request,
    payload: CasAutomationRunIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """v2.45.0: 手动立即执行一次 CAS 自动化增量补漏。"""
    from app.services.cas_automation import run_cas_auto_reconcile

    body = payload or CasAutomationRunIn()
    res = run_cas_auto_reconcile(
        trigger="manual",
        force_ignore_quiet=bool(body.force_ignore_quiet),
        account_id=body.account_id,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.automation.run",
        target_type="cas_automation",
        target_id=str(body.account_id or "all"),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok", True)),
    )
    db.commit()
    return res


class StaticLibraryProbeConfigIn(BaseModel):
    enabled: bool = False
    interval_minutes: int = Field(default=360, ge=30, le=10080)
    max_top_dirs_per_account: int = Field(default=30, ge=1, le=200)
    account_ids: list[int] = Field(default_factory=list)
    trigger_strm_sync: bool = True


class StaticLibraryProbeRunIn(BaseModel):
    account_ids: list[int] | None = None
    dry_run: bool = False


@router.get("/static-probe", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_static_probe(db: Session = Depends(get_db)) -> dict[str, object]:
    """v2.45.7: 查询静态大库父目录 mtime 低频轻探针配置与运行状态。"""
    from app.services.static_library_probe import get_static_library_probe_status

    return get_static_library_probe_status(db)


@router.put("/static-probe", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_dl302_static_probe(
    request: Request,
    payload: StaticLibraryProbeConfigIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """v2.45.7: 更新静态大库父目录 mtime 轻探针配置并热重载定时任务。"""
    from app.services.static_library_probe import get_static_library_probe_status, save_static_library_probe_config

    save_static_library_probe_config(db, payload.model_dump())
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.static_probe.update",
        target_type="static_library_probe",
        target_id="global",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return get_static_library_probe_status(db)


@router.post("/static-probe/run", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_static_probe_run(
    request: Request,
    payload: StaticLibraryProbeRunIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    """v2.45.7: 手动触发一轮静态大库父目录 mtime 轻探针（网盘 I/O 期间不持 DB 长连接）。"""
    from app.services.static_library_probe import run_static_library_mtime_probe, write_probe_run_audit

    body = payload or StaticLibraryProbeRunIn()
    res = run_static_library_mtime_probe(
        None,
        trigger="manual",
        account_ids=body.account_ids,
        dry_run=bool(body.dry_run),
    )
    write_probe_run_audit(
        actor_user_id=current.user.id,
        target_id=",".join(str(x) for x in (body.account_ids or [])) or "all",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok", True)),
    )
    return res


class DL302SidecarMirrorRunIn(BaseModel):
    account_id: int | None = None
    dry_run: bool = False
    max_files: int = Field(default=200, ge=1, le=2000)
    sync: bool = False
    categories: list[str] | None = None
    overwrite_existing: bool = False


@router.get("/strm/mirror-sidecars/status", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_mirror_sidecars_status() -> dict[str, object]:
    """v2.52.1: 查询伴随元数据镜像后台实时进度（含百分比/ETA/当前文件）与最近执行结果。"""
    from app.services.dl302_strm_parts.sidecar_mirror import get_sidecar_mirror_status

    return get_sidecar_mirror_status()


@router.post("/strm/mirror-sidecars/stop", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_mirror_sidecars_stop() -> dict[str, object]:
    """v2.52.1: 协作式安全停止后台正在执行的伴随元数据镜像任务。"""
    from app.services.dl302_strm_parts.sidecar_mirror import stop_sidecar_mirror

    return stop_sidecar_mirror()


@router.post("/strm/mirror-sidecars", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dl302_strm_mirror_sidecars(
    request: Request,
    payload: DL302SidecarMirrorRunIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, object]:
    """v2.52.1: 触发 STRM 伴随元数据镜像（支持类型筛选与本地非空文件保护；实拉默认后台直连限速异步）。"""
    from app.services.dl302_strm_parts.sidecar_mirror import run_sidecar_mirror_for_api

    body = payload or DL302SidecarMirrorRunIn()
    return run_sidecar_mirror_for_api(
        account_id=body.account_id,
        dry_run=bool(body.dry_run),
        max_files=int(body.max_files or 200),
        sync=bool(body.sync),
        categories=body.categories,
        overwrite_existing=bool(body.overwrite_existing),
        actor_user_id=current.user.id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


class DL302StrmDeleteSyncQuickEnableIn(BaseModel):
    enable_115_realtime: bool = True
    enable_115_delete_sync: bool = True
    interval_seconds: int = Field(default=30, ge=15, le=120)
    enable_auto_refresh_media: bool = True
    account_ids: list[int] | None = None


@router.get("/strm/delete-sync/status", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dl302_strm_delete_sync_status(db: Session = Depends(get_db)) -> dict[str, object]:
    """v2.55.0: 查询全栈「删源即时联动」就绪态（站内 0 秒直推 + 115 实时守护 + Emby/Jellyfin 局部刷新）。"""
    from app.services.dl302_strm_parts.delete_sync import get_strm_delete_sync_status

    return get_strm_delete_sync_status(db)


@router.post(
    "/strm/delete-sync/quick-enable",
    dependencies=[Depends(require_permissions(TASK_WRITE, DRIVE_ACCOUNT_WRITE))],
)
def post_dl302_strm_delete_sync_quick_enable(
    request: Request,
    payload: DL302StrmDeleteSyncQuickEnableIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """v2.55.0: 一键开启/配置「删源即时联动」（115 实时守护 + 删除同步清理 STRM/空作品目录 + Emby 局部刷新）。"""
    from app.services.dl302_strm_parts.delete_sync import quick_enable_strm_delete_sync
    from app.services.lsdir_engine.life_115_daemon import life_115_realtime_daemon

    body = payload or DL302StrmDeleteSyncQuickEnableIn()
    res = quick_enable_strm_delete_sync(
        db,
        enable_115_realtime=bool(body.enable_115_realtime),
        enable_115_delete_sync=bool(body.enable_115_delete_sync),
        interval_seconds=int(body.interval_seconds or 30),
        enable_auto_refresh_media=bool(body.enable_auto_refresh_media),
        account_ids=body.account_ids,
        defer_wake=True,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.delete_sync.quick_enable",
        target_type="dl302_setting",
        target_id="global",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:200],
    )
    db.commit()
    try:
        life_115_realtime_daemon.notify_config_changed()
    except Exception as wake_exc:
        logger.debug("wake 115 realtime daemon after route commit skipped: %s", wake_exc)
    return res
