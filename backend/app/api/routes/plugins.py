import json

from typing import Literal

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip, mask_dict_secrets
from app.core.permissions import PLUGIN_READ, PLUGIN_WRITE
from app.db.session import get_db
from app.extensions.runtime.plugin_loader import PluginLoader
from app.schemas.plugin import PluginOut, PluginUpdateIn
from app.services import audit
from app.services.custom_plugins import (
    check_dry_run_rate_limit,
    check_upload_rate_limit,
    dry_run_custom_plugin,
    ensure_custom_plugin_upload_allowed,
    get_custom_plugin_runtime_logs,
    get_custom_plugin_security_policy,
    render_custom_plugin_template,
)
from app.services.plugin_hub import (
    fetch_market_catalog,
    generate_plugin_with_ai,
    install_plugin_code,
    list_market_sources,
    preview_market_item_code,
    save_market_sources,
)
from app.services.plugin_triggers import (
    infer_plugin_category,
    resolve_effective_cron,
    run_scheduled_plugin_now,
)
from app.services.plugins import (
    delete_custom_plugin,
    list_plugins,
    refresh_plugins,
    update_plugin,
    upload_custom_plugin,
)

router = APIRouter()

# 早期上游遗留的 OpenList 转存后刷新目录脚本（已由内建扩展「OpenList 海外与边缘网盘 / 跨盘同步连接」替代）
# 默认停用态在插件列表中隐藏避免撞脸，仍保留底层模块符号与内置键保护（禁止被同名自定义插件覆盖/删除）。
_RETIRED_LEGACY_BUILTIN_PLUGINS = frozenset({"openlist"})


def _is_visible_in_plugin_list(item) -> bool:
    if str(getattr(item, "plugin_key", "") or "").strip().lower() in _RETIRED_LEGACY_BUILTIN_PLUGINS:
        cfg = getattr(item, "config", None)
        if not (cfg and getattr(cfg, "enabled", False)):
            return False
        try:
            raw = json.loads(cfg.config_json) if getattr(cfg, "config_json", None) else {}
        except Exception as exc:
            import logging

            logging.getLogger(__name__).debug("legacy openlist config json parse failed: %s", exc)
            return False
        return isinstance(raw, dict) and bool(str(raw.get("url") or "").strip()) and bool(str(raw.get("storage_id") or "").strip())
    return True


def _reload_scheduled_plugins_safely() -> None:
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        task_scheduler_manager.apply_scheduled_plugin_jobs()
    except Exception as exc:
        import logging

        logging.getLogger(__name__).debug("reload scheduled plugin jobs skipped: %s", exc)


def _descriptor_map() -> dict[str, object]:
    loader = PluginLoader()
    return {item.plugin_key: item for item in loader.discover()}


def _secret_keys_from_descriptor(descriptor: object | None) -> set[str]:
    fields = getattr(descriptor, 'config_fields', None) or []
    return {str(f.get('key') or '') for f in fields if isinstance(f, dict) and f.get('secret') and f.get('key')}


def _out(item, descriptors: dict[str, object] | None = None) -> PluginOut:
    config = item.config
    descriptor = (descriptors or {}).get(item.plugin_key)
    raw_cfg = json.loads(config.config_json) if config and config.config_json else {}
    masked_cfg = mask_dict_secrets(raw_cfg, explicit_secret_keys=_secret_keys_from_descriptor(descriptor))
    trigger_type = str(getattr(descriptor, 'trigger_type', 'cas') or 'cas')
    category = str(getattr(descriptor, 'category', None) or infer_plugin_category(item.plugin_key, trigger_type=trigger_type))
    default_cron = getattr(descriptor, 'default_cron', None)
    effective_cron = resolve_effective_cron(raw_cfg, default_cron) if trigger_type == 'schedule' else None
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
        last_error=config.last_error if config else None,
        config=masked_cfg,
        config_fields=getattr(descriptor, 'config_fields', []),
        default_task_config=json.loads(config.default_task_config_json) if config and config.default_task_config_json else {},
        task_config_fields=getattr(descriptor, 'task_config_fields', []),
        category=category,
        trigger_type=trigger_type,
        cron=effective_cron,
    )


@router.get('', response_model=list[PluginOut], dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_plugins(db: Session = Depends(get_db)):
    descriptors = _descriptor_map()
    return [_out(item, descriptors) for item in list_plugins(db) if _is_visible_in_plugin_list(item)]


@router.post('/refresh', response_model=list[PluginOut], dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def post_refresh_plugins(request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    items = refresh_plugins(db)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='plugin.refresh', target_type='plugin', target_id='*', ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    descriptors = _descriptor_map()
    return [_out(item, descriptors) for item in items if _is_visible_in_plugin_list(item)]


@router.get('/upload-policy', dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_plugin_upload_policy():
    """查询自定义插件上传策略与运行时安全防护参数。"""
    return get_custom_plugin_security_policy()


@router.get('/template', dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_plugin_template(kind: Literal["cas", "sync", "organize", "schedule"] = Query(default="cas")):
    """下载标准自定义插件 Python 模板（支持 cas / sync / organize / schedule）。"""
    filename, content = render_custom_plugin_template(kind)
    return Response(
        content=content.encode('utf-8'),
        media_type='text/x-python; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@router.post('/upload', response_model=PluginOut, dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
async def post_upload_plugin(
    request: Request,
    file: UploadFile = File(...),
    overwrite: bool = Query(default=False),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """上传自定义转存插件（仅超管，AST 结构/安全扫描 + 超时加载校验，持久化至 data/custom_plugins/cas，默认禁用）。"""
    ensure_custom_plugin_upload_allowed(current)
    check_upload_rate_limit(current.user.id)
    raw_bytes = await file.read()
    item = upload_custom_plugin(
        db,
        filename=str(file.filename or ''),
        raw_bytes=raw_bytes,
        overwrite=bool(overwrite),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='plugin.upload',
        target_type='plugin',
        target_id=item.plugin_key,
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    _reload_scheduled_plugins_safely()
    db.refresh(item)
    if item.config is not None:
        db.refresh(item.config)
    return _out(item, _descriptor_map())


class MarketSourceItemIn(BaseModel):
    id: str | None = None
    name: str = Field(default="", max_length=80)
    repo_url: str = Field(default="", max_length=500)
    manifest_url: str = Field(default="", max_length=500)
    proxy_prefix: str = Field(default="", max_length=200)
    enabled: bool = True


class MarketSourcesSaveIn(BaseModel):
    sources: list[MarketSourceItemIn] = Field(default_factory=list)


class MarketPreviewIn(BaseModel):
    kind: Literal["cas", "sync", "organize", "schedule"] = "cas"
    recipe_id: str | None = None
    source_url: str | None = None
    filename: str | None = None


class MarketInstallIn(BaseModel):
    kind: Literal["cas", "sync", "organize", "schedule"] = "cas"
    recipe_id: str | None = None
    source_url: str | None = None
    filename: str | None = None
    code: str | None = None
    overwrite: bool = True


class PluginAIGenerateIn(BaseModel):
    kind: Literal["auto", "cas", "sync", "organize", "schedule"] = "auto"
    prompt: str = Field(..., min_length=4, max_length=2000)
    plugin_key: str | None = Field(default=None, max_length=48)


@router.get('/market/sources', dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_plugin_market_sources(db: Session = Depends(get_db)):
    """v2.40.0: 获取扩展中心已配置的 GitHub 插件市场源列表。"""
    return {'sources': list_market_sources(db)}


@router.put('/market/sources', dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def put_plugin_market_sources(
    request: Request,
    payload: MarketSourcesSaveIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.40.0: 保存扩展中心 GitHub 插件市场源（仅超管，SSRF 安全校验）。"""
    ensure_custom_plugin_upload_allowed(current)
    saved = save_market_sources(db, [item.model_dump() for item in payload.sources])
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='plugin.market_sources.update',
        target_type='plugin_market',
        target_id='sources',
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    return {'sources': saved}


@router.get('/market/catalog', dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_plugin_market_catalog(
    kind: Literal["all", "cas", "sync", "organize", "schedule"] = Query(default="all"),
    db: Session = Depends(get_db),
):
    """v2.40.0 / v2.46.0: 获取扩展中心插件市场清单（支持 all/cas/sync/organize/schedule + 6 大业务分类）。"""
    return fetch_market_catalog(db, kind=kind)


@router.post('/market/preview', dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def post_plugin_market_preview(
    payload: MarketPreviewIn,
    current: CurrentUser = Depends(get_current_user),
):
    """v2.40.0 / v2.41.0: 仅超管且受频控保护，安装前安全拉取公网插件源码并返回 AST 权限与安全审计摘要。"""
    ensure_custom_plugin_upload_allowed(current)
    check_upload_rate_limit(current.user.id, limit_per_min=20)
    return preview_market_item_code(
        kind=payload.kind,
        recipe_id=payload.recipe_id,
        source_url=payload.source_url,
        filename=payload.filename,
    )


@router.post('/market/install', dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def post_plugin_market_install(
    request: Request,
    payload: MarketInstallIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.40.0: 从插件市场或 AI 生成源码安全安装/更新自定义插件（5 层 AST 审计 + 回滚 + 默认禁用）。"""
    ensure_custom_plugin_upload_allowed(current)
    check_upload_rate_limit(current.user.id)
    if payload.code:
        fname = str(payload.filename or 'custom_plugin.py').strip()
        code = payload.code
    else:
        preview = preview_market_item_code(
            kind=payload.kind,
            recipe_id=payload.recipe_id,
            source_url=payload.source_url,
            filename=payload.filename,
        )
        fname = preview['filename']
        code = preview['code']
    item = install_plugin_code(
        db,
        kind=payload.kind,
        filename=fname,
        code=code,
        overwrite=bool(payload.overwrite),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='plugin.market.install',
        target_type='plugin',
        target_id=item.plugin_key,
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    _reload_scheduled_plugins_safely()
    db.refresh(item)
    if item.config is not None:
        db.refresh(item.config)
    return {
        'ok': True,
        'kind': payload.kind,
        'plugin_key': item.plugin_key,
        'module_name': item.module_name,
        'version': item.version,
        'enabled': bool(item.config.enabled) if item.config else False,
    }


@router.post('/ai-generate', dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def post_plugin_ai_generate(
    payload: PluginAIGenerateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.40.0: AI 一句话生成合规插件源码，自动 AST 审计 + 沙箱干跑 + 1 轮自动自修复。"""
    ensure_custom_plugin_upload_allowed(current)
    check_dry_run_rate_limit(current.user.id)
    return generate_plugin_with_ai(
        db,
        prompt=payload.prompt,
        kind=payload.kind,
        plugin_key=payload.plugin_key,
    )


@router.patch('/{plugin_key}', response_model=PluginOut, dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def patch_plugin(request: Request, plugin_key: str, payload: PluginUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    item = update_plugin(db, plugin_key, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(db, actor_user_id=current.user.id, action='plugin.update', target_type='plugin', target_id=plugin_key, ip=get_client_ip(request), user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    _reload_scheduled_plugins_safely()
    db.refresh(item)
    if item.config is not None:
        db.refresh(item.config)
    return _out(item, _descriptor_map())


@router.delete('/{plugin_key}', dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def delete_plugin_route(
    request: Request,
    plugin_key: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """删除自定义转存插件（仅超管，禁止删除内置插件）。"""
    ensure_custom_plugin_upload_allowed(current)
    deleted_key = delete_custom_plugin(db, plugin_key)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='plugin.delete',
        target_type='plugin',
        target_id=deleted_key,
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=True,
    )
    db.commit()
    _reload_scheduled_plugins_safely()
    return {'ok': True, 'plugin_key': deleted_key}


@router.get('/{plugin_key}/logs', dependencies=[Depends(require_permissions(PLUGIN_READ))])
def get_plugin_runtime_logs(plugin_key: str):
    """v2.35.0: 查看自定义转存插件最近 20 条运行/干跑日志与熔断状态。"""
    return get_custom_plugin_runtime_logs(plugin_key)


@router.post('/{plugin_key}/test', dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def post_test_custom_plugin(
    plugin_key: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.35.0 / v2.35.1: 仅超管且受频控保护，在有界线程池内安全干跑自定义转存插件。"""
    ensure_custom_plugin_upload_allowed(current)
    check_dry_run_rate_limit(current.user.id)
    return dry_run_custom_plugin(db, kind='cas', plugin_key=plugin_key)


@router.post('/{plugin_key}/run', dependencies=[Depends(require_permissions(PLUGIN_WRITE))])
def post_run_scheduled_plugin(
    request: Request,
    plugin_key: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.46.0: 手动立即执行一次独立定时（schedule）自定义插件（受 AST 复检、超时与熔断护栏保护）。"""
    ensure_custom_plugin_upload_allowed(current)
    check_dry_run_rate_limit(current.user.id)
    result = run_scheduled_plugin_now(plugin_key, triggered_by='manual', db=db)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='plugin.schedule.run',
        target_type='plugin',
        target_id=plugin_key,
        ip=get_client_ip(request),
        user_agent=request.headers.get('user-agent'),
        success=bool(result.get('ok')),
    )
    db.commit()
    return result
