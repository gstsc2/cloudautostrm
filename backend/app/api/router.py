from fastapi import APIRouter

from app.api.routes import (
    ai_agent,
    audit_logs,
    auth,
    backup,
    cache_management,
    coordinate_broker,
    credentials,
    dashboard,
    diagnostics,
    dl302_cas_batch,
    dl302_routing_workbench,
    dl302_settings,
    drive_accounts,
    drive_protocol_overrides,
    errors_catalog,
    execution_logs_v2,
    extended_subscriptions,
    extensions_builtin,
    hdhive,
    health,
    inbound,
    learned_aliases,
    library_admin,
    license as license_routes,
    library_governance,
    library_health,
    pt_qb,
    music_strm,
    library_repair,
    magic_regex,
    media_discovery,
    media_targets,
    metrics,
    monitor_organize,
    notifications,
    offline_tasks,
    openlist_settings,
    operation_logs,
    organize_hub,
    outbound,
    overview,
    permissions,
    playback,
    plugins,
    push,
    quota_scheduler,
    resource_search,
    roles,
    selfcheck,
    setup,
    strm_scrape,
    subreq,
    subscriptions,
    sync_plugins,
    sync_tasks,
    system_settings,
    tasks,
    telegram,
    templates,
    tmdb_cache,
    tmdb_episode_groups,
    tmdb_settings,
    users,
    webdav_settings,
    workflows,
)


api_router = APIRouter()
api_router.include_router(auth.router, prefix="/auth", tags=["auth"])
api_router.include_router(setup.router, prefix="/setup", tags=["setup"])
api_router.include_router(dashboard.router, prefix="/dashboard", tags=["dashboard"])
api_router.include_router(dl302_settings.router, prefix="/dl302", tags=["dl302"])
api_router.include_router(dl302_cas_batch.router, prefix="/dl302", tags=["dl302"])
api_router.include_router(dl302_routing_workbench.router, prefix="/dl302", tags=["dl302"])
api_router.include_router(users.router, prefix="/users", tags=["users"])
api_router.include_router(roles.router, prefix="/roles", tags=["roles"])
api_router.include_router(permissions.router, prefix="/permissions", tags=["permissions"])
api_router.include_router(audit_logs.router, prefix="/audit-logs", tags=["audit-logs"])
api_router.include_router(drive_accounts.router, prefix="/drive-accounts", tags=["drive-accounts"])
api_router.include_router(drive_protocol_overrides.router, prefix="/drive-protocol-overrides", tags=["drive-protocol-overrides"])
api_router.include_router(coordinate_broker.router, prefix="/coordinate-broker", tags=["coordinate-broker"])
api_router.include_router(plugins.router, prefix="/plugins", tags=["plugins"])
api_router.include_router(sync_plugins.router, prefix="/sync-plugins", tags=["sync-plugins"])
api_router.include_router(extensions_builtin.router, prefix="/extensions", tags=["plugins"])
api_router.include_router(tasks.router, prefix="/tasks", tags=["tasks"])
api_router.include_router(workflows.router, prefix="/workflows", tags=["workflows"])
api_router.include_router(offline_tasks.router, prefix="/offline-tasks", tags=["offline-tasks"])
api_router.include_router(sync_tasks.router, prefix="/sync-tasks", tags=["sync-tasks"])
api_router.include_router(magic_regex.router, prefix="/magic-regex", tags=["magic-regex"])
api_router.include_router(resource_search.router, prefix="/resource-search", tags=["resource-search"])
api_router.include_router(notifications.router, prefix="/notifications", tags=["notifications"])
api_router.include_router(cache_management.router, prefix="/cache", tags=["cache"])
api_router.include_router(openlist_settings.router, prefix="/openlist", tags=["openlist"])
api_router.include_router(tmdb_settings.router, prefix="/tmdb", tags=["tmdb"])
api_router.include_router(tmdb_cache.router, prefix="/tmdb", tags=["tmdb"])
api_router.include_router(system_settings.router, prefix="/system-settings", tags=["system-settings"])
api_router.include_router(system_settings.settings_router, prefix="/settings", tags=["system-settings"])
api_router.include_router(overview.router, prefix="/system", tags=["system"])
api_router.include_router(media_discovery.router, prefix="/media", tags=["media"])
api_router.include_router(media_targets.router, prefix="/media-targets", tags=["media-targets"])
api_router.include_router(strm_scrape.router, prefix="/strm-scrape", tags=["strm-scrape"])
api_router.include_router(playback.router, prefix="/playback", tags=["playback"])
api_router.include_router(subscriptions.router, prefix="/subscriptions", tags=["subscriptions"])
api_router.include_router(extended_subscriptions.router, prefix="/subscriptions", tags=["subscriptions"])
api_router.include_router(library_repair.router, prefix="/library-repair", tags=["library-repair"])
api_router.include_router(pt_qb.router, prefix="/pt-qb", tags=["pt-qb"])
api_router.include_router(music_strm.router, prefix="/music-strm", tags=["music-strm"])
api_router.include_router(library_health.router, prefix="/library-health", tags=["library-health"])
api_router.include_router(library_governance.router, prefix="/library-governance", tags=["library-governance"])
api_router.include_router(library_admin.router, prefix="/library-admin", tags=["library-admin"])
api_router.include_router(inbound.router, prefix="/inbound", tags=["inbound"])
api_router.include_router(templates.router, prefix="/templates", tags=["templates"])
api_router.include_router(hdhive.router, prefix="/hdhive", tags=["hdhive"])
api_router.include_router(subreq.router, prefix="/subreq", tags=["subreq"])
api_router.include_router(execution_logs_v2.router, prefix="/infra", tags=["infra"])
api_router.include_router(monitor_organize.router, prefix="/monitor-organize", tags=["monitor-organize"])
api_router.include_router(learned_aliases.router, prefix="/monitor-organize", tags=["monitor-organize"])
api_router.include_router(tmdb_episode_groups.router, prefix="/media-organize", tags=["monitor-organize"])
api_router.include_router(organize_hub.router, prefix="/organize-hub", tags=["organize-hub"])
api_router.include_router(operation_logs.router, prefix="/operation-logs", tags=["operation-logs"])
api_router.include_router(outbound.router, prefix="/outbound", tags=["outbound"])
api_router.include_router(quota_scheduler.router, prefix="/scheduler-quota", tags=["scheduler-quota"])
api_router.include_router(backup.router, prefix="/backup", tags=["backup"])
api_router.include_router(diagnostics.router, prefix="/diagnostics", tags=["diagnostics"])
api_router.include_router(health.router, tags=["health"])
api_router.include_router(metrics.router, tags=["metrics"])
api_router.include_router(errors_catalog.router, prefix="/errors", tags=["errors"])
api_router.include_router(selfcheck.router, prefix="/selfcheck", tags=["selfcheck"])
api_router.include_router(credentials.router, prefix="/credentials", tags=["credentials"])
api_router.include_router(license_routes.router, prefix="/license", tags=["license"])
api_router.include_router(push.router, prefix="/push", tags=["push"])
api_router.include_router(webdav_settings.router, prefix="/webdav", tags=["webdav"])
api_router.include_router(ai_agent.router, prefix="/ai-agent", tags=["ai-agent"])
api_router.include_router(telegram.router, prefix="/telegram", tags=["telegram"])

from app.services.selfcheck.checks import register_smoke_router_provider as _register_smoke_router_provider  # noqa: E402

_register_smoke_router_provider(lambda: api_router)
