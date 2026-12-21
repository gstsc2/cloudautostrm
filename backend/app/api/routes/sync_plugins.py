import json

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip, mask_dict_secrets
from app.core.permissions import PLUGIN_READ, PLUGIN_WRITE
from app.db.session import get_db
from app.extensions.runtime.sync_plugin_loader import SyncPluginLoader
from app.schemas.plugin import PluginOut, PluginUpdateIn
from app.services import audit
from app.services.custom_plugins import (
    check_dry_run_rate_limit,
    check_upload_rate_limit,
    dry_run_custom_plugin,
    ensure_custom_plugin_upload_allowed,
    get_custom_plugin_runtime_logs,
    render_custom_plugin_template,
)
from app.services.plugin_triggers import infer_plugin_category
from app.services.sync_plugin_legacy_migration import NEEDS_MANUAL, is_retired_builtin
from app.services.sync_plugins import (
    delete_custom_sync_plugin,
    list_sync_plugins,
    refresh_sync_plugins,
    update_sync_plugin,
    upload_custom_sync_plugin,
)


router = APIRouter()


def _is_visible_in_sync_plugin_list(item) -> bool:
    return not is_retired_builtin(item) or getattr(item.config, "runtime_status", None) == NEEDS_MANUAL


def _descriptor_map() -> dict[str, object]:
    loader = SyncPluginLoader()
    return {item.plugin_key: item for item in loader.discover()}


def _secret_keys_from_descriptor(descriptor: object | None) -> set[str]:
    fields = getattr(descriptor, "config_fields", None) or []
    return {str(f.get("key") or "") for f in fields if isinstance(f, dict) and f.get("secret") and f.get("key")}


def _out(item, descriptors: dict[str, object] | None = None) -> PluginOut:
    config = item.config
    descriptor = (descriptors or {}).get(item.plugin_key)
    # 旧数据可能含损坏 JSON 或明文凭据，提示只需名称与状态。
    editable = config is not None and not is_retired_builtin(item)
    raw_cfg = json.loads(config.config_json) if editable and config.config_json else {}
    masked_cfg = mask_dict_secrets(raw_cfg, explicit_secret_keys=_secret_keys_from_descriptor(descriptor))
    category = str(getattr(descriptor, "category", None) or infer_plugin_category(item.plugin_key, trigger_type="sync"))
    return PluginOut(
        id=item.id,
        plugin_key=item.plugin_key,
        module_name=item.module_name,
        source_type=item.source_type,
        version=item.version,
        installed=item.installed,
        discovered_at=item.discovered_at,
        enabled=bool(config.enabled) if config else False,
        priority=int(config.priority) if config else 0,
        runtime_status=config.runtime_status if config else None,
        last_checked_at=config.last_checked_at if config else None,
        last_error=config.last_error if editable else None,
        config=masked_cfg,
        config_fields=getattr(descriptor, "config_fields", []),
        default_task_config=json.loads(config.default_task_config_json) if editable and config.default_task_config_json else {},
        task_config_fields=getattr(descriptor, "task_config_fields", []),
        category=category,
        trigger_type="sync",
        cron=None,
    )


@router.get("", response_model=list[PluginOut], dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_sync_plugins(db: Session = Depends(get_db)):
    descriptors = _descriptor_map()
    return [_out(item, descriptors) for item in list_sync_plugins(db) if _is_visible_in_sync_plugin_list(item)]


@router.post("/refresh", response_model=list[PluginOut], dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def post_refresh_sync_plugins(request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    items = refresh_sync_plugins(db)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="sync_plugin.refresh",
        target_type="sync_plugin",
        target_id="*",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    descriptors = _descriptor_map()
    return [_out(item, descriptors) for item in items if _is_visible_in_sync_plugin_list(item)]


@router.get("/template", dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_sync_plugin_template():
    """下载标准自定义同步插件 Python 模板（带钩子与动态配置表单注释）。"""
    filename, content = render_custom_plugin_template("sync")
    return Response(
        content=content.encode("utf-8"),
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/upload", response_model=PluginOut, dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
async def post_upload_sync_plugin(
    request: Request,
    file: UploadFile = File(...),
    overwrite: bool = Query(default=False),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """上传自定义同步插件（仅超管，AST 结构/安全扫描 + 超时加载校验，持久化至 data/custom_plugins/sync，默认禁用）。"""
    ensure_custom_plugin_upload_allowed(current)
    check_upload_rate_limit(current.user.id)
    raw_bytes = await file.read()
    item = upload_custom_sync_plugin(
        db,
        filename=str(file.filename or ""),
        raw_bytes=raw_bytes,
        overwrite=bool(overwrite),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="sync_plugin.upload",
        target_type="sync_plugin",
        target_id=item.plugin_key,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(item)
    if item.config is not None:
        db.refresh(item.config)
    return _out(item, _descriptor_map())


@router.patch("/{plugin_key}", response_model=PluginOut, dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def patch_sync_plugin(request: Request, plugin_key: str, payload: PluginUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    item = update_sync_plugin(db, plugin_key, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="sync_plugin.update",
        target_type="sync_plugin",
        target_id=plugin_key,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(item)
    if item.config is not None:
        db.refresh(item.config)
    return _out(item, _descriptor_map())


@router.delete("/{plugin_key}", dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def delete_sync_plugin_route(
    request: Request,
    plugin_key: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除自定义同步插件（仅超管，禁止删除内置插件）。"""
    ensure_custom_plugin_upload_allowed(current)
    deleted_key = delete_custom_sync_plugin(db, plugin_key)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="sync_plugin.delete",
        target_type="sync_plugin",
        target_id=deleted_key,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return {"ok": True, "plugin_key": deleted_key}


@router.get("/{plugin_key}/logs", dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_sync_plugin_runtime_logs(plugin_key: str):
    """v2.35.0: 查看自定义同步插件最近 20 条运行/干跑日志与熔断状态。"""
    return get_custom_plugin_runtime_logs(plugin_key)


@router.post("/{plugin_key}/test", dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def post_test_custom_sync_plugin(
    plugin_key: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.35.0 / v2.35.1: 仅超管且受频控保护，在有界线程池内安全干跑自定义同步插件。"""
    ensure_custom_plugin_upload_allowed(current)
    check_dry_run_rate_limit(current.user.id)
    return dry_run_custom_plugin(db, kind="sync", plugin_key=plugin_key)

