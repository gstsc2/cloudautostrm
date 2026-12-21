"""监控整理任务、识别及人工校对。"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, noload

from app.core.deps import CurrentUser, get_current_user, require_permissions, get_current_user_scoped, require_permissions_scoped
from app.core.errors import ApiError, bad_request, not_found
from app.core.net_safety import (
    get_client_ip,
    is_same_origin,
    validate_local_organize_path,
    validate_safe_regex,
)
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db, session_scope
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.services.drive_account_roles import ensure_account_allows_ingest
from app.models.category_rule import CategoryRule
from app.models.drive_account import DriveAccount
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_override import MonitorOrganizeOverride
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.schemas.monitor_organize import (
    AIConfigOut, AIConfigTestIn, AIConfigTestOut, AIConfigUpdateIn, AIModelsFetchIn, AIModelsFetchOut,
    BatchOverrideIn as BaseBatchOverrideIn,
    BatchOverrideOut,
    BoardPrecheckOut, BoardSeasonOut, BoardWorkOut,
    CategoryRuleItem, CategoryRulesIn, CategoryRulesOut,
    GlobalIdentifyWordItem, GlobalIdentifyWordsOut, GlobalIdentifyWordsUpdateIn,
    IdentifyCacheMetaOut, IdentifyCachePurgeIn, IdentifyCachePurgeOut, IdentifyCacheStatsOut,
    IdentifyTestIn,
    IdentifyTestOut as BaseIdentifyTestOut,
    MediaHeaderProbeOut,
    MonitorOverrideOut as BaseMonitorOverrideOut,
    MonitorSourceCreateIn, MonitorSourceOut, MonitorSourceUpdateIn,
    NamingCenterAdvancedIn,
    NamingCenterAdvancedOut,
    OrganizeTaskCreateIn as BaseOrganizeTaskCreateIn,
    OrganizeTaskOut as BaseOrganizeTaskOut,
    OrganizeTaskUpdateIn as BaseOrganizeTaskUpdateIn,
    PlanItemIdentifyOverrideIn as BasePlanItemIdentifyOverrideIn,
    PlanItemOut,
    PlanItemOverrideIn as BasePlanItemOverrideIn,
    RunBoardOut, RunDetailOut, RunOut,
    ScanPreviewFile, ScanPreviewOut, StopTaskOut, TaskRuntimeStatusOut, VisionIdentifyOut,
)
from app.services import audit, operation_logs, system_settings
from app.services.monitor_organize import ai_provider, applier, classify, episode_groups, episode_seq, identify, identify_cache, identify_words, media_probe, redundant as redundant_service, route_queries, runner, scanner
from app.services.monitor_organize.execution_boundary import check_scan_scope, update_source_config
from app.services.monitor_organize.strategies import delete_source_strategy_state

from app.api.routes.tmdb_episode_groups import MonitorEpisodeFields, OverrideFields

class OrganizeTaskCreateIn(MonitorEpisodeFields, BaseOrganizeTaskCreateIn):
    pass

class OrganizeTaskUpdateIn(MonitorEpisodeFields, BaseOrganizeTaskUpdateIn):
    pass

class OrganizeTaskOut(MonitorEpisodeFields, BaseOrganizeTaskOut):
    pass

class PlanItemOverrideIn(OverrideFields, BasePlanItemOverrideIn):
    pass

class PlanItemIdentifyOverrideIn(OverrideFields, BasePlanItemIdentifyOverrideIn):
    pass

class BatchOverrideIn(OverrideFields, BaseBatchOverrideIn):
    pass

class MonitorOverrideOut(OverrideFields, BaseMonitorOverrideOut):
    pass

class IdentifyTestOut(BaseIdentifyTestOut):
    date_period: int | None = None

logger = logging.getLogger(__name__)
router = APIRouter()


def _validate_words(data):
    if data.get("words_replace"):
        from app.services.monitor_organize import naming

        for rule in naming.normalize_identify_rules(data.get("words_replace")):
            if rule.get("rule_type") != "replace":
                try:
                    validate_safe_regex(rule.get("pattern") or "")
                except ValueError as exc:
                    raise bad_request("MONITOR_WORDS_REPLACE_INVALID", str(exc)) from exc


def _audit(
    db: Session,
    current: CurrentUser,
    request: Request,
    *,
    action: str,
    target_type: str,
    target_id: str,
    detail: str | None = None,
) -> None:
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=detail,
    )


def _decode_post_actions(raw: str | None) -> list[str] | None:
    """post_actions_json（JSON 数组字符串）→ 列表；空值/坏数据按「不做后处理」处理。"""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("post_actions_json 不是合法 JSON，已忽略：%r", text[:120])
        return None
    if isinstance(payload, str):
        payload = [payload]
    if not isinstance(payload, list):
        return None
    actions = [str(item).strip() for item in payload if str(item).strip()]
    return actions or None


def _encode_post_actions(actions: list[str] | None) -> str | None:
    """列表 → JSON 数组字符串；空列表存 NULL（等价于不做任何后处理）。"""
    cleaned = [str(item).strip() for item in (actions or []) if str(item).strip()]
    if not cleaned:
        return None
    return json.dumps(cleaned, ensure_ascii=False)


def _decode_redundant_config(raw: str | None) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception as exc:
        logger.debug("monitor_organize: 忽略非法 JSON 字段: %s", exc)
        return None


def _encode_redundant_config(cfg: dict[str, Any] | None) -> str | None:
    if not isinstance(cfg, dict) or not cfg:
        return None
    return json.dumps(cfg, ensure_ascii=False)


def _split_redundant_and_wash(raw: str | dict[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """拆分 ORM redundant_config 中的冗余区配置与零迁移 `_wash_rules` 自定义洗版规则。"""
    from app.services.monitor_organize.wash_rules import normalize_wash_rules

    parsed = _decode_redundant_config(raw) if isinstance(raw, str) else (dict(raw) if isinstance(raw, dict) else None)
    if not parsed:
        return None, None
    rc_clean = {k: v for k, v in parsed.items() if k != "_wash_rules"}
    raw_wr = parsed.get("_wash_rules")
    wr_clean = normalize_wash_rules(raw_wr) if isinstance(raw_wr, dict) and raw_wr else None
    return (rc_clean or None), wr_clean


def _task_out(task: MonitorOrganizeTask, db: Session | None = None) -> OrganizeTaskOut:
    """ORM → 响应模型：把 post_actions_json / redundant_config / wash_rules 及零迁移综艺加更版覆盖还原成结构化字段。"""
    # Avoid Pydantic failing validation when ORM redundant_config is a raw JSON str
    raw_rc = getattr(task, "redundant_config", None)
    data = {
        col.name: getattr(task, col.name)
        for col in task.__table__.columns
        if col.name not in ("post_actions_json", "redundant_config")
    }
    data["post_actions"] = _decode_post_actions(getattr(task, "post_actions_json", None))
    rc_clean, wr_clean = _split_redundant_and_wash(raw_rc)
    data["redundant_config"] = rc_clean
    data["wash_rules"] = wr_clean
    if db is not None and getattr(task, "id", None) is not None:
        t_ov = system_settings.get_task_filter_overrides(db, int(task.id))
        data["variety_extra_policy"] = t_ov["variety_extra_policy"]
        data["variety_extra_keywords"] = t_ov["variety_extra_keywords"]
        data["exclude_keywords"] = t_ov["exclude_keywords"]
        data["tmdb_season_skip_unmatched"] = bool(t_ov["tmdb_season_skip_unmatched"])
    else:
        data["variety_extra_policy"] = None
        data["variety_extra_keywords"] = []
        data["exclude_keywords"] = []
        data["tmdb_season_skip_unmatched"] = False
    return OrganizeTaskOut.model_validate(data)


_source_out = route_queries.source_out


def _sync_monitor_watchers_after_change(source_id: int) -> None:
    try:
        from app.services.monitor_organize.internal_hook import invalidate_monitor_source_index
        from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

        invalidate_monitor_source_index(source_id)
        local_monitor_watch_manager.sync_watches()
    except Exception as exc:
        logger.debug("monitor watcher hot sync skipped: %s", exc)
    # v2.50.0 (M-15): 监控源增删改后自动热重载定时调度器，poll_seconds/enabled/source 变更立即生效
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        task_scheduler_manager.reload()
    except Exception as exc:
        logger.debug("monitor scheduler hot reload skipped: %s", exc)


@router.get("/sources", response_model=list[MonitorSourceOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_sources(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    rows = route_queries.list_monitor_sources(db)
    acc_map = route_queries.list_drive_type_map(db)
    watched_ids: set[int] = set()
    try:
        from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

        lw_st = local_monitor_watch_manager.status()
        watched_ids = {int(x) for x in (lw_st.get("watched_source_ids") or [])}
    except Exception as exc:
        logger.debug("list_sources read local_watcher status skipped: %s", exc)
    return [_source_out(row, db, drive_type_map=acc_map, local_watched_ids=watched_ids) for row in rows]


def _require_cloud_subdir(path):
    parts = str(path or "").strip().replace("\\", "/").split("/")
    if not any(p.strip() for p in parts) or any(p.strip() in (".", "..") for p in parts):
        raise bad_request("MONITOR_SOURCE_PATH", "请选择账号下的具体目录，不能使用网盘根目录或相对路径")


@router.post("/sources", response_model=MonitorSourceOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def create_source(
    request: Request,
    payload: MonitorSourceCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if (payload.source_type or "account") != "local": ensure_account_allows_ingest(db, account_name=payload.account_name, scene="监控整理源")
    if payload.source_type != "local":
        _require_cloud_subdir(payload.dir_path)
    source = MonitorSource(**payload.model_dump())
    db.add(source)
    db.flush()
    _audit(db, current, request, action="monitor_organize.source.create", target_type="monitor_source", target_id=str(source.id))
    db.commit()
    db.refresh(source)
    _sync_monitor_watchers_after_change(source.id)
    return _source_out(source, db)


@router.get("/sources/{source_id:int}", response_model=MonitorSourceOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_source(
    source_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查询单条监控源（BUG-R2-11）。"""
    source = db.get(MonitorSource, source_id)
    if source is None:
        raise not_found("MONITOR_SOURCE_NOT_FOUND", "监控源不存在")
    return _source_out(source, db)


@router.patch("/sources/{source_id:int}", response_model=MonitorSourceOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_source(
    request: Request,
    source_id: int,
    payload: MonitorSourceUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    source = db.get(MonitorSource, source_id)
    if source is None:
        raise not_found("MONITOR_SOURCE_NOT_FOUND", "监控源不存在")
    data = payload.model_dump(exclude_unset=True)
    source_type = data.get("source_type") or source.source_type or "account"
    if source_type != "local":
        _require_cloud_subdir(data.get("dir_path", source.dir_path))
    else:
        dir_path = str(data.get("dir_path") or source.dir_path or "")
        if not dir_path.startswith("/"):
            raise bad_request("MONITOR_SOURCE_PATH", "本地源的 dir_path 必须是容器内绝对路径（以 / 开头）")
        try:
            validate_local_organize_path(dir_path, field_name="dir_path")
        except ValueError as exc:
            raise bad_request("MONITOR_SOURCE_PATH_FORBIDDEN", str(exc)) from exc
        data["account_name"] = ""  # 本地源与网盘账号无关
    if source_type in ("account", "offline"):
        account = str(data.get("account_name", source.account_name) or "").strip()
        if not account:
            raise bad_request("MONITOR_SOURCE_ACCOUNT", "网盘/离线源必须填写 account_name")
        ensure_account_allows_ingest(db, account_name=account, scene="监控整理源")
    changed_scope = update_source_config(db, source, data)
    _audit(db, current, request, action="monitor_organize.source.update", target_type="monitor_source", target_id=str(source_id))
    db.commit()
    if changed_scope:
        delete_source_strategy_state(source_id)
    _sync_monitor_watchers_after_change(source_id)
    db.refresh(source)
    return _source_out(source, db)


@router.delete("/sources/{source_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_source(
    request: Request,
    source_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    source = db.get(MonitorSource, source_id)
    if source is None:
        raise not_found("MONITOR_SOURCE_NOT_FOUND", "监控源不存在")
    db.delete(source)
    _audit(db, current, request, action="monitor_organize.source.delete", target_type="monitor_source", target_id=str(source_id))
    db.commit()
    delete_source_strategy_state(source_id)
    _sync_monitor_watchers_after_change(source_id)
    return {"ok": True}


@router.post(
    "/sources/{source_id:int}/scan",
    response_model=ScanPreviewOut,
    dependencies=[Depends(require_permissions_scoped(TASK_RUN))],
)
def scan_source_endpoint(
    source_id: int,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """扫描监控目录，返回新增/变化文件预览（只读网盘，只写本地指纹表）。"""
    with session_scope(auto_commit=False) as db:
        db.expire_on_commit = False
        db.info["short_worker_reads"] = True
        source = db.get(MonitorSource, source_id)
        if source is None:
            raise not_found("MONITOR_SOURCE_NOT_FOUND", "监控源不存在")

        try:
            adapter = runner.get_source_adapter(db, source)
        except runner.MonitorOrganizeError as exc:
            msg = str(exc)
            code = getattr(exc, "code", None) or ("DRIVE_ACCOUNT_COOKIE_MISSING" if "Cookie" in msg else "MONITOR_ADAPTER_ERROR")
            raise bad_request(code, msg)
        except Exception as exc:  # 账号配置问题当成参数错误返回，避免 500
            raise bad_request("MONITOR_ADAPTER_ERROR", f"取网盘适配器失败：{exc}")
        if adapter is None:
            raise bad_request("MONITOR_ADAPTER_ERROR", f"取不到网盘账号：{source.account_name}")

        if scanner.is_local_source(source):
            # 本地源：fid 就是绝对路径，不需要解析目录 fid
            root_fid = str(source.dir_path or "").strip()
            if not root_fid:
                raise bad_request("MONITOR_DIR_NOT_FOUND", "本地监控目录为空")
        else:
            db.commit()
            root_fid = scanner.extract_dir_fid(adapter, source.dir_path)
            if not root_fid:
                raise bad_request("MONITOR_DIR_NOT_FOUND", f"监控目录不存在或无权访问：{source.dir_path}")

        from app.services.account_write_coordinator import acquire_plan_lease, normalize_account_key
        key = normalize_account_key(source.account_name, is_local=scanner.is_local_source(source))
        with acquire_plan_lease(key, paths=[source.dir_path], owner="monitor:scan", wait_seconds=30):
            outcome = scanner.scan_source(db, source, adapter, root_fid=root_fid, trigger="manual")
            check_scan_scope(db, source)
            db.commit()
        return ScanPreviewOut(
            source_id=source.id,
            scanned_files=outcome.scanned_files,
            dirs_scanned=outcome.dirs_scanned,
            strategy_used=outcome.strategy_used,
            strategy_detail=outcome.strategy_detail,
            pruned_dirs=outcome.pruned_dirs,
            fast_skipped=bool(outcome.fast_skipped),
            truncated=bool(outcome.truncated),
            max_walk_dirs=int(outcome.max_walk_dirs),
            new_files=[
                ScanPreviewFile(fid=r.fid, name=r.name, rel_path=r.rel_path, size=r.size or 0, status=r.status)
                for r in outcome.new_files
            ],
            changed_files=[
                ScanPreviewFile(fid=r.fid, name=r.name, rel_path=r.rel_path, size=r.size or 0, status=r.status)
                for r in outcome.changed_files
            ],
            unchanged=outcome.unchanged,
            errors=outcome.errors,
        )


# ---------------------------------------------------------------- 整理任务


@router.get("/tasks", response_model=list[OrganizeTaskOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_tasks(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    tasks = route_queries.list_monitor_organize_tasks(db)
    return [_task_out(task, db=db) for task in tasks]


def _assert_source_supports_move(db: Session, source: MonitorSource, action_type: str | None) -> None:
    """R2-128: 若任务需要移动文件（action_type != 'rename'），校验对应网盘驱动是否支持 move_files。"""
    if str(action_type or "move").strip().lower() == "rename":
        return
    if scanner.is_local_source(source):
        return
    acc_name = str(getattr(source, "account_name", "") or "").strip()
    if not acc_name:
        return
    acc = route_queries.get_drive_account_by_name(db, acc_name)
    if acc is None:
        return
    if not AdapterFactory.supports_move(acc.drive_type):
        raise bad_request(
            "DRIVE_MOVE_UNSUPPORTED",
            f"该网盘（{acc.drive_type}）不支持移动，请改用转存直落或将动作设为原地改名（rename）",
        )


@router.post("/tasks", response_model=OrganizeTaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def create_task(
    request: Request,
    payload: OrganizeTaskCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    source = db.get(MonitorSource, payload.source_id)
    if source is None:
        raise bad_request("MONITOR_SOURCE_NOT_FOUND", "监控源不存在")

    # refresh_config 允许直接传 JSON 字符串；传对象也帮忙序列化一次
    data = payload.model_dump()
    _assert_source_supports_move(db, source, data.get("action_type"))
    target_root = (data.get("target_root") or "").strip() or source.dir_path
    if scanner.is_local_source(source):
        try:
            validate_local_organize_path(target_root, field_name="target_root")
        except ValueError as exc:
            raise bad_request("MONITOR_TARGET_PATH_FORBIDDEN", str(exc)) from exc
    _validate_words(data)
    if not scanner.is_local_source(source):
        _require_cloud_subdir(source.dir_path)
        _require_cloud_subdir(target_root)
    data["target_root"] = target_root
    # F-059 安全红线 1：冗余根不得与源扫描根或目标根重叠/嵌套；v2.51.0 同步持久化 _wash_rules
    from app.services.monitor_organize.wash_rules import normalize_wash_rules

    rc_in = data.pop("redundant_config", None)
    wr_in = data.pop("wash_rules", None)
    merged_rc: dict[str, Any] = {}
    if (data.get("conflict_policy") or "skip") in ("redundant", "upgrade") or rc_in:
        red_root = str((rc_in or {}).get("root") or applier.default_redundant_root(target_root)).strip()
        try:
            validated_root = applier.validate_redundant_root(
                red_root,
                source_root=str(source.dir_path or ""),
                target_root=target_root,
                local=scanner.is_local_source(source),
            )
        except ValueError as exc:
            raise bad_request("MONITOR_REDUNDANT_PATH_INVALID", str(exc)) from exc
        merged_rc = {k: v for k, v in dict(rc_in or {}).items() if k != "_wash_rules"}
        merged_rc["root"] = validated_root
    if isinstance(wr_in, dict) and wr_in:
        merged_rc["_wash_rules"] = normalize_wash_rules(wr_in)
    data["redundant_config"] = _encode_redundant_config(merged_rc)
    # post_actions 是列表形态，落库进 post_actions_json 列
    data["post_actions_json"] = _encode_post_actions(data.pop("post_actions", None))
    v_extra_pol = data.pop("variety_extra_policy", None)
    v_extra_kws = data.pop("variety_extra_keywords", None)
    ex_kws = data.pop("exclude_keywords", None)
    skip_unmatched = data.pop("tmdb_season_skip_unmatched", False)

    task = MonitorOrganizeTask(**data)
    db.add(task)
    db.flush()
    if v_extra_pol is not None or v_extra_kws is not None or ex_kws is not None or skip_unmatched:
        try:
            system_settings.set_task_variety_extra_override(
                db,
                int(task.id),
                policy=v_extra_pol,
                keywords=v_extra_kws,
                policy_set=(v_extra_pol is not None),
                keywords_set=(v_extra_kws is not None),
                exclude_keywords=ex_kws,
                exclude_keywords_set=(ex_kws is not None),
                tmdb_season_skip_unmatched=skip_unmatched,
                tmdb_season_skip_unmatched_set=bool(skip_unmatched),
            )
        except ValueError as exc:
            raise bad_request("MONITOR_EPISODE_MODE_INVALID", str(exc)) from exc
    _audit(db, current, request, action="monitor_organize.task.create", target_type="monitor_organize_task", target_id=str(task.id))
    db.commit()
    db.refresh(task)
    return _task_out(task, db=db)


@router.post("/tasks/{task_id:int}/clone", response_model=OrganizeTaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def clone_task(
    request: Request,
    task_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.9.0: 一键克隆监控整理任务（默认停用并带「- 副本」后缀）。"""
    orig = db.get(MonitorOrganizeTask, task_id)
    if orig is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    cloned = MonitorOrganizeTask(
        name=f"{orig.name} - 副本",
        source_id=orig.source_id,
        episode_order_mode=orig.episode_order_mode, tmdb_episode_group_id=orig.tmdb_episode_group_id,
        work_episode_groups_json=orig.work_episode_groups_json,
        target_root=orig.target_root,
        mode=orig.mode,
        conflict_policy=orig.conflict_policy,
        action_type=orig.action_type,
        media_type=orig.media_type,
        dir_layout=orig.dir_layout,
        no_new_dirs=bool(orig.no_new_dirs),
        use_tmdb=bool(orig.use_tmdb),
        max_works_per_run=int(orig.max_works_per_run or 0),
        movie_dir_template=orig.movie_dir_template,
        tv_dir_template=orig.tv_dir_template,
        season_folder_template=orig.season_folder_template,
        tv_rename_template=orig.tv_rename_template,
        movie_rename_template=orig.movie_rename_template,
        ai_enabled=bool(orig.ai_enabled),
        period_tag=bool(orig.period_tag),
        variety_episode_mode=orig.variety_episode_mode,
        clean_empty_dirs=bool(orig.clean_empty_dirs),
        dedupe_policy=orig.dedupe_policy,
        move_sidecars=bool(orig.move_sidecars),
        sidecar_exts=orig.sidecar_exts,
        words_replace=orig.words_replace,
        refresh_config=orig.refresh_config,
        post_actions_json=orig.post_actions_json,
        redundant_config=orig.redundant_config,
        enabled=False,
    )
    db.add(cloned)
    db.flush()
    orig_ov = system_settings.get_task_filter_overrides(db, int(orig.id))
    if (
        orig_ov["variety_extra_policy"] is not None
        or orig_ov["variety_extra_keywords"]
        or orig_ov["exclude_keywords"]
        or orig_ov["tmdb_season_skip_unmatched"]
    ):
        system_settings.set_task_variety_extra_override(
            db,
            int(cloned.id),
            policy=orig_ov["variety_extra_policy"],
            keywords=orig_ov["variety_extra_keywords"],
            policy_set=(orig_ov["variety_extra_policy"] is not None),
            keywords_set=bool(orig_ov["variety_extra_keywords"]),
            exclude_keywords=orig_ov["exclude_keywords"],
            exclude_keywords_set=bool(orig_ov["exclude_keywords"]),
            tmdb_season_skip_unmatched=bool(orig_ov["tmdb_season_skip_unmatched"]),
            tmdb_season_skip_unmatched_set=bool(orig_ov["tmdb_season_skip_unmatched"]),
        )
    _audit(db, current, request, action="monitor_organize.task.clone", target_type="monitor_organize_task", target_id=str(cloned.id))
    db.commit()
    db.refresh(cloned)
    return _task_out(cloned, db=db)


@router.patch("/tasks/{task_id:int}", response_model=OrganizeTaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_task(
    request: Request,
    task_id: int,
    payload: OrganizeTaskUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = db.get(MonitorOrganizeTask, task_id)
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    data = payload.model_dump(exclude_unset=True)
    if "episode_order_mode" in data and data["episode_order_mode"] != "episode_group":
        data["tmdb_episode_group_id"] = None
    # F-149：任务级集号策略只接受 per_period / per_file / 空（空=继承全局）
    if "variety_episode_mode" in data:
        raw_mode = data.get("variety_episode_mode")
        if raw_mode in (None, ""):
            data["variety_episode_mode"] = None
        elif str(raw_mode) not in episode_seq.VARIETY_EPISODE_MODES:
            raise bad_request(
                "MONITOR_EPISODE_MODE_INVALID",
                f"不支持的集号策略：{raw_mode}（可选 {'/'.join(episode_seq.VARIETY_EPISODE_MODES)}，留空=继承全局）",
            )
        else:
            data["variety_episode_mode"] = str(raw_mode)
    if "source_id" in data and data["source_id"] is not None and db.get(MonitorSource, data["source_id"]) is None:
        raise bad_request("MONITOR_SOURCE_NOT_FOUND", "监控源不存在")
    effective_source = db.get(MonitorSource, data.get("source_id") or task.source_id)
    if effective_source is not None:
        effective_action = data.get("action_type") if "action_type" in data else task.action_type
        _assert_source_supports_move(db, effective_source, effective_action)
    if effective_source is not None and scanner.is_local_source(effective_source) and "target_root" in data:
        tr = str(data.get("target_root") or "").strip() or effective_source.dir_path
        try:
            validate_local_organize_path(tr, field_name="target_root")
        except ValueError as exc:
            raise bad_request("MONITOR_TARGET_PATH_FORBIDDEN", str(exc)) from exc
    _validate_words(data)
    if "post_actions" in data:
        # 显式传 null 或空列表都表示清空后处理；列表则序列化进 post_actions_json
        data["post_actions_json"] = _encode_post_actions(data.pop("post_actions"))
    from app.services.monitor_organize.wash_rules import normalize_wash_rules

    eff_policy = str(data.get("conflict_policy") or task.conflict_policy or "skip")
    eff_target_root = str(data.get("target_root", task.target_root) or (effective_source.dir_path if effective_source else ""))
    if effective_source is not None and not scanner.is_local_source(effective_source):
        _require_cloud_subdir(effective_source.dir_path)
        _require_cloud_subdir(eff_target_root)
    has_rc_in = "redundant_config" in data
    has_wr_in = "wash_rules" in data
    rc_in = data.pop("redundant_config", None)
    wr_in = data.pop("wash_rules", None)
    if has_rc_in or has_wr_in or eff_policy in ("redundant", "upgrade"):
        existing_rc, existing_wr = _split_redundant_and_wash(getattr(task, "redundant_config", None))
        next_rc_base = (
            {k: v for k, v in dict(rc_in or {}).items() if k != "_wash_rules"}
            if has_rc_in
            else dict(existing_rc or {})
        )
        merged_rc: dict[str, Any] = {}
        if eff_policy in ("redundant", "upgrade") or next_rc_base:
            red_root = str(next_rc_base.get("root") or applier.default_redundant_root(eff_target_root)).strip()
            try:
                validated_root = applier.validate_redundant_root(
                    red_root,
                    source_root=str(effective_source.dir_path if effective_source else ""),
                    target_root=eff_target_root,
                    local=scanner.is_local_source(effective_source) if effective_source else False,
                )
            except ValueError as exc:
                raise bad_request("MONITOR_REDUNDANT_PATH_INVALID", str(exc)) from exc
            merged_rc = dict(next_rc_base)
            merged_rc["root"] = validated_root
        next_wr = (
            (normalize_wash_rules(wr_in) if isinstance(wr_in, dict) and wr_in else None)
            if has_wr_in
            else existing_wr
        )
        if next_wr:
            merged_rc["_wash_rules"] = next_wr
        data["redundant_config"] = _encode_redundant_config(merged_rc)
    has_extra_pol = "variety_extra_policy" in data
    has_extra_kws = "variety_extra_keywords" in data
    has_ex_kws = "exclude_keywords" in data
    has_skip_unmatched = "tmdb_season_skip_unmatched" in data
    v_extra_pol = data.pop("variety_extra_policy", None)
    v_extra_kws = data.pop("variety_extra_keywords", None)
    ex_kws = data.pop("exclude_keywords", None)
    skip_unmatched = data.pop("tmdb_season_skip_unmatched", None)
    for key, value in data.items():
        setattr(task, key, value)
    if has_extra_pol or has_extra_kws or has_ex_kws or has_skip_unmatched:
        try:
            system_settings.set_task_variety_extra_override(
                db,
                int(task.id),
                policy=v_extra_pol,
                keywords=v_extra_kws,
                policy_set=has_extra_pol,
                keywords_set=has_extra_kws,
                exclude_keywords=ex_kws,
                exclude_keywords_set=has_ex_kws,
                tmdb_season_skip_unmatched=skip_unmatched,
                tmdb_season_skip_unmatched_set=has_skip_unmatched,
            )
        except ValueError as exc:
            raise bad_request("MONITOR_EPISODE_MODE_INVALID", str(exc)) from exc
    _audit(db, current, request, action="monitor_organize.task.update", target_type="monitor_organize_task", target_id=str(task_id))
    db.commit()
    db.refresh(task)
    return _task_out(task, db=db)


@router.delete("/tasks/{task_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_task(
    request: Request,
    task_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = db.get(MonitorOrganizeTask, task_id)
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    db.delete(task)
    system_settings.delete_task_variety_extra_override(db, int(task_id))
    _audit(db, current, request, action="monitor_organize.task.delete", target_type="monitor_organize_task", target_id=str(task_id))
    db.commit()
    return {"ok": True}


def _run_out(run: MonitorOrganizeRun) -> RunOut:
    return RunOut(
        id=run.id,
        task_id=run.task_id,
        source_id=run.source_id,
        mode=run.mode,
        status=run.status,
        trigger=run.trigger,
        message=run.message,
        stats_json=run.stats_json,
        started_at=run.started_at,
        finished_at=run.finished_at,
    )


def _run_detail(
    run: MonitorOrganizeRun,
    *,
    include_items: bool = True,
    log_tail: int | None = None,
) -> RunDetailOut:
    items = (
        [PlanItemOut.model_validate(item) for item in sorted(run.items, key=lambda x: x.id or 0)]
        if include_items
        else []
    )
    raw_log = run.log_text
    if log_tail is not None and raw_log:
        raw_log = "\n".join(raw_log.splitlines()[-log_tail:])
    return RunDetailOut(
        **_run_out(run).model_dump(),
        log_text=raw_log,
        items=items,
    )


def _execute_task(db: Session, task: MonitorOrganizeTask, *, mode: str, trigger: str) -> MonitorOrganizeRun:
    """统一执行入口：先判同任务互斥锁，再落 running 记录并交给后台线程。"""
    active_run_id = runner.get_active_run_id(task.id, db=db)
    if active_run_id is not None:
        raise bad_request(
            "MONITOR_TASK_ALREADY_RUNNING",
            f"整理任务正在运行中（run #{active_run_id}），请等待完成或先点击停止",
        )
    run = runner.create_run(db, task, mode=mode, trigger=trigger)
    db.commit()
    db.refresh(run)
    try:
        runner.start_run_async(run.id, task.id)
    except runner.MonitorOrganizeError as exc:
        run.status = "failed"
        run.message = str(exc)
        db.commit()
        raise bad_request("MONITOR_TASK_ALREADY_RUNNING", str(exc))
    return run


def _latest_successful_dry_run(db: Session, task_id: int) -> MonitorOrganizeRun | None:
    """最近一次成功的 dry-run。"""
    return route_queries.latest_successful_dry_run(db, task_id)


class MonitorApplyIn(BaseModel):
    preview_run_id: int | None = None
    rules_generation: int | None = None
    rules_fingerprint: str | None = Field(default=None, max_length=128)


@router.post("/tasks/{task_id:int}/plan", response_model=RunDetailOut, dependencies=[Depends(require_permissions(TASK_RUN))])
def plan_task(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.rules_bundle_tuf import stamp_monitor_run_rules_generation
    task = db.get(MonitorOrganizeTask, task_id)
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    run = _execute_task(db, task, mode="dry_run", trigger="manual")
    stamp_monitor_run_rules_generation(run)
    _audit(db, current, request, action="monitor_organize.task.plan", target_type="monitor_organize_task", target_id=str(task_id))
    db.commit()
    return _run_detail(run)


@router.post("/tasks/{task_id:int}/apply", response_model=RunDetailOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def apply_task(request: Request, task_id: int, payload: MonitorApplyIn | None = Body(default=None), current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.services.rules_bundle_tuf import verify_monitor_apply_rules_generation
    task = db.get(MonitorOrganizeTask, task_id)
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    if isinstance(payload, MonitorApplyIn):
        verify_monitor_apply_rules_generation(db, task_id, preview_run_id=payload.preview_run_id, rules_generation=payload.rules_generation, rules_fingerprint=payload.rules_fingerprint)
    run = _execute_task(db, task, mode="apply", trigger="manual")
    _audit(db, current, request, action="monitor_organize.task.apply", target_type="monitor_organize_task", target_id=str(task_id))
    db.commit()
    return _run_detail(run)


@router.get("/tasks/{task_id:int}/runs", response_model=list[RunOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_task_runs(
    task_id: int,
    limit: int = Query(default=20, ge=1, le=200),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    task = db.get(MonitorOrganizeTask, task_id, options=[noload(MonitorOrganizeTask.runs), noload(MonitorOrganizeTask.overrides)])
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    runs = route_queries.list_task_runs(db, task_id, limit=limit)
    return [_run_out(run) for run in runs]


@router.get(
    "/tasks/{task_id:int}/runs/{run_id:int}",
    response_model=RunDetailOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_run_detail(
    task_id: int,
    run_id: int,
    include_items: bool = Query(default=True),
    log_tail: int | None = Query(default=None, ge=1, le=5000),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    run = (
        db.get(MonitorOrganizeRun, run_id, options=[noload(MonitorOrganizeRun.items)])
        if not include_items
        else db.get(MonitorOrganizeRun, run_id)
    )
    if run is None or run.task_id != task_id:
        raise not_found("MONITOR_RUN_NOT_FOUND", "运行记录不存在")
    return _run_detail(run, include_items=include_items, log_tail=log_tail)


@router.post(
    "/tasks/{task_id:int}/stop",
    response_model=StopTaskOut,
    dependencies=[Depends(require_permissions(TASK_RUN))],
)
def stop_task(
    request: Request,
    task_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """请求停止正在执行的整理任务（协同取消，当前文件完成后安全停止）。"""
    task = db.get(MonitorOrganizeTask, task_id, options=[noload(MonitorOrganizeTask.runs), noload(MonitorOrganizeTask.overrides)])
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    run_id = runner.request_stop(task_id, db=db)
    if run_id is None:
        return StopTaskOut(task_id=task_id, stopped=False, run_id=None, message="该任务当前没有运行中的实例")
    _audit(db, current, request, action="monitor_organize.task.stop", target_type="monitor_organize_task", target_id=str(task_id))
    db.commit()
    return StopTaskOut(task_id=task_id, stopped=True, run_id=run_id, message=f"已向运行 #{run_id} 发送停止信号")


@router.get(
    "/tasks/{task_id:int}/status",
    response_model=TaskRuntimeStatusOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_task_status(
    task_id: int,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    task = db.get(MonitorOrganizeTask, task_id, options=[noload(MonitorOrganizeTask.runs), noload(MonitorOrganizeTask.overrides)])
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    active_run_id = runner.get_active_run_id(task_id, db=db)
    return TaskRuntimeStatusOut(task_id=task_id, running=active_run_id is not None, active_run_id=active_run_id)


@router.get(
    "/tasks/{task_id:int}/runs/{run_id:int}/board",
    response_model=RunBoardOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_run_board(
    task_id: int,
    run_id: int,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """看板视图：按「作品 → 季 → 分集」分组，并附带质量预检查汇总。"""
    run = db.get(MonitorOrganizeRun, run_id)
    if run is None or run.task_id != task_id:
        raise not_found("MONITOR_RUN_NOT_FOUND", "运行记录不存在")
    raw = runner.build_run_board(run)
    works = [
        BoardWorkOut(
            work_key=w["work_key"],
            media_type=w["media_type"],
            title=w["title"],
            year=w["year"],
            tmdb_id=w["tmdb_id"],
            category=w["category"],
            file_count=w["file_count"],
            needs_confirm=w["needs_confirm"],
            override_count=w["override_count"],
            quality_flags=w["quality_flags"],
            seasons=[
                BoardSeasonOut(
                    season=s["season"],
                    items=[PlanItemOut.model_validate(it) for it in s["items"]],
                )
                for s in w["seasons"]
            ],
        )
        for w in raw["works"]
    ]
    return RunBoardOut(
        run_id=raw["run_id"],
        task_id=raw["task_id"],
        status=raw["status"],
        mode=raw["mode"],
        works=works,
        precheck=BoardPrecheckOut(**raw["precheck"]),
    )


@router.patch(
    "/tasks/{task_id:int}/runs/{run_id:int}/items/{item_id:int}",
    response_model=PlanItemOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def override_plan_item(
    request: Request,
    task_id: int,
    run_id: int,
    item_id: int,
    payload: PlanItemOverrideIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """看板单条目人工修正并锁定（换绑 TMDB / 改标题季集 / 改分类 / 跳过），立即重算目标路径。"""
    task = db.get(MonitorOrganizeTask, task_id, options=[noload(MonitorOrganizeTask.runs), noload(MonitorOrganizeTask.overrides)])
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    run = db.get(MonitorOrganizeRun, run_id)
    if run is None or run.task_id != task_id:
        raise not_found("MONITOR_RUN_NOT_FOUND", "运行记录不存在")
    item = db.get(MonitorOrganizePlanItem, item_id)
    if item is None or item.run_id != run_id:
        raise not_found("MONITOR_PLAN_ITEM_NOT_FOUND", "计划项不存在")

    data = payload.model_dump(exclude_unset=True)
    updated = runner.apply_item_override(
        db,
        task,
        run,
        item,
        media_type=data.get("media_type"),
        title=data.get("title"),
        year=data.get("year"),
        season=data.get("season"),
        episode=data.get("episode"),
        tmdb_id=data.get("tmdb_id"),
        category=data.get("category"),
        skip=data.get("skip"),
        locked=bool(data.get("locked", True)),
        note=data.get("note"),
        episode_order_mode=data.get("episode_order_mode"), episode_group_id=data.get("episode_group_id"),
        provided_fields=set(data.keys()),
    )
    _audit(db, current, request, action="monitor_organize.item.override", target_type="monitor_organize_plan_item", target_id=str(item_id))
    db.commit()
    db.refresh(updated)
    return PlanItemOut.model_validate(updated)


@router.post(
    "/items/{item_id:int}/identify-override",
    response_model=PlanItemOut,
    dependencies=[Depends(require_permissions_scoped(TASK_WRITE))],
)
def identify_override_plan_item(
    request: Request,
    item_id: int,
    payload: PlanItemIdentifyOverrideIn,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """F-046: 待确认项人工识别纠正（写 identify_stage='manual'、重算目标路径、清 needs_confirm、记运行日志）。"""
    with session_scope(auto_commit=False) as db:
        db.expire_on_commit = False
        db.info["short_worker_reads"] = True
        item = db.get(MonitorOrganizePlanItem, item_id)
        if item is None:
            raise not_found("MONITOR_PLAN_ITEM_NOT_FOUND", "计划项不存在")
        run = db.get(MonitorOrganizeRun, item.run_id)
        if run is None:
            raise not_found("MONITOR_RUN_NOT_FOUND", "运行记录不存在")
        task = db.get(MonitorOrganizeTask, run.task_id)
        if task is None:
            raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")

        data = payload.model_dump(exclude_unset=True)
        title_val = str(payload.title or "").strip()
        if not title_val:
            raise bad_request("VALIDATION_ERROR", "标题不能为空")

        eff_media_type = data.get("media_type")
        if eff_media_type not in ("movie", "tv"):
            if item.media_type in ("movie", "tv"):
                eff_media_type = item.media_type
            elif (
                data.get("season") is not None
                or data.get("episode") is not None
                or item.season is not None
                or item.episode is not None
            ):
                eff_media_type = "tv"
            else:
                eff_media_type = "movie"

        eff_season = data.get("season") if "season" in data else item.season
        eff_episode = data.get("episode") if "episode" in data else item.episode
        if eff_media_type == "tv" and eff_season is None:
            eff_season = 1

        provided = set(data.keys()) | {"title", "media_type", "skip"}
        if not provided.intersection({"episode_order_mode", "episode_group_id"}):
            provided.update(k for k, v in (("season", eff_season), ("episode", eff_episode)) if v is not None)

        note_text = "TMDB 未收录原名规范归档" if payload.archive_unindexed_as_is else "人工识别纠正"
        db.commit()
        prefetched = {}
        if data.get("tmdb_id") and not payload.archive_unindexed_as_is:
            key = (str(eff_media_type), int(data["tmdb_id"]))
            prefetched[key] = runner._fetch_override_tmdb_details(db, media_type=eff_media_type, tmdb_id=key[1])
        updated = runner.apply_item_override(
            db,
            task,
            run,
            item,
            prefetched_details=prefetched,
            media_type=eff_media_type,
            title=title_val,
            year=data.get("year"),
            season=eff_season,
            episode=eff_episode,
            tmdb_id=None if payload.archive_unindexed_as_is else data.get("tmdb_id"),
            skip=False,
            locked=True,
            note=note_text,
            episode_order_mode=data.get("episode_order_mode"), episode_group_id=data.get("episode_group_id"),
            provided_fields=provided,
        )
        updated.identify_stage = "manual"

        # v2.39.11 + v3.5.0 (F-08): 统一安全沉淀全局片名纠正规则（纯 ASCII 包单词边界、留空禁盲取泛化父目录、同 pattern 异 tmdb_id 原地更新）
        if payload.save_as_identify_word and data.get("tmdb_id") and not payload.archive_unindexed_as_is:
            from app.services.monitor_organize.learned_aliases import (
                derive_safe_identify_word_pattern,
                upsert_global_tmdb_bind_word,
            )

            raw_pat = derive_safe_identify_word_pattern(
                payload.identify_word_pattern,
                file_name=str(item.origin_name or ""),
                origin_path=str(item.origin_path or ""),
            )
            if raw_pat:
                upsert_global_tmdb_bind_word(
                    db,
                    raw_pat=raw_pat,
                    tmdb_id=int(data["tmdb_id"]),
                    media_type=eff_media_type if eff_media_type in ("movie", "tv") else "auto",
                    season=eff_season if eff_media_type == "tv" else None,
                    episode_group_id=data.get("episode_group_id"),
                    note=f"待确认抽屉一键沉淀→{title_val}",
                )

        operation_logs.write_operation_log(
            db,
            module="monitor_organize",
            action="identify_override",
            status="success",
            trigger="manual",
            target_type="monitor_organize_plan_item",
            target_id=str(updated.id),
            target_name=updated.origin_name,
            summary=f"人工纠正识别：{updated.origin_name} -> {updated.title} ({updated.target_dir or ''}/{updated.target_name or ''})",
            detail={
                "item_id": updated.id,
                "run_id": run.id,
                "task_id": task.id,
                "origin_name": updated.origin_name,
                "title": updated.title,
                "year": updated.year,
                "tmdb_id": updated.tmdb_id,
                "media_type": updated.media_type,
                "season": updated.season,
                "episode": updated.episode,
                "target_dir": updated.target_dir,
                "target_name": updated.target_name,
                "status": updated.status,
                "identify_stage": updated.identify_stage,
            },
        )
        _audit(
            db,
            current,
            request,
            action="monitor_organize.item.identify_override",
            target_type="monitor_organize_plan_item",
            target_id=str(item_id),
            detail=f"title={updated.title} tmdb_id={updated.tmdb_id}",
        )
        db.commit()
        db.refresh(updated)
        return PlanItemOut.model_validate(updated)


@router.post(
    "/tasks/{task_id:int}/runs/{run_id:int}/items/batch-override",
    response_model=BatchOverrideOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def batch_override_plan_items(
    request: Request,
    task_id: int,
    run_id: int,
    payload: BatchOverrideIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """看板批量人工修正（批量换绑 TMDB / 批量改季含 Season 0 / 批量跳过或恢复）。"""
    task = db.get(MonitorOrganizeTask, task_id, options=[noload(MonitorOrganizeTask.runs), noload(MonitorOrganizeTask.overrides)])
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    run = db.get(MonitorOrganizeRun, run_id)
    if run is None or run.task_id != task_id:
        raise not_found("MONITOR_RUN_NOT_FOUND", "运行记录不存在")

    data = payload.model_dump(exclude_unset=True)
    provided = set(data.keys()) - {"item_ids"}
    from app.services.magic_regex import get_enabled_magic_regex_map
    from app.services.monitor_organize import classify, naming

    mutable = {item.id: item for item in runner.mutable_plan_items(db, run)}
    items = [mutable[key] for key in dict.fromkeys(payload.item_ids) if key in mutable]
    if not items:
        return BatchOverrideOut(updated=0, items=[])
    orders = episode_groups.prepare_override_orders(db, task, items, data)
    classify.upgrade_legacy_defaults(db)
    shared_rules_by_type = classify.load_rules(db)
    shared_templates = naming.resolve_templates(
        db,
        movie_dir_template=task.movie_dir_template,
        tv_dir_template=task.tv_dir_template,
        season_folder_template=task.season_folder_template,
        movie_file_template=task.movie_rename_template,
        tv_file_template=task.tv_rename_template,
    )
    shared_magic_regex_map = get_enabled_magic_regex_map(db)
    prefetched_details: dict[tuple[str, int], dict[str, Any] | None] = {}

    updated_orm_items: list[MonitorOrganizePlanItem] = []
    for item in items:
        try:
            updated = runner.apply_item_override(
                db,
                task,
                run,
                item,
                media_type=data.get("media_type"),
                title=data.get("title"),
                year=data.get("year"),
                season=data.get("season"),
                tmdb_id=data.get("tmdb_id"),
                category=data.get("category"),
                skip=data.get("skip"),
                locked=bool(data.get("locked", True)),
                note=data.get("note"),
                episode_order_mode=data.get("episode_order_mode"), episode_group_id=data.get("episode_group_id"),
                provided_fields=provided,
                recalculate_run=False, prepared_order=orders.get(item.id),
                prefetched_details=prefetched_details,
                shared_rules_by_type=shared_rules_by_type,
                shared_templates=shared_templates,
                shared_magic_regex_map=shared_magic_regex_map,
            )
        except ApiError as exc:
            if exc.code == "MONITOR_ITEM_ALREADY_APPLIED":
                continue
            raise
        updated_orm_items.append(updated)

    if updated_orm_items:
        runner._compute_quality_flags(runner.mutable_plan_items(db, run), use_tmdb=bool(task.use_tmdb), source_dir_path=task.source.dir_path if task.source else None)
        runner._recalculate_stats(run)
        db.flush()

    updated_items = [PlanItemOut.model_validate(it) for it in updated_orm_items]
    _audit(db, current, request, action="monitor_organize.item.batch_override", target_type="monitor_organize_run", target_id=str(run_id))
    db.commit()
    return BatchOverrideOut(updated=len(updated_items), items=updated_items)


@router.get(
    "/tasks/{task_id:int}/overrides",
    response_model=list[MonitorOverrideOut],
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def list_task_overrides(
    task_id: int,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    task = db.get(MonitorOrganizeTask, task_id, options=[noload(MonitorOrganizeTask.runs), noload(MonitorOrganizeTask.overrides)])
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    rows = route_queries.list_task_overrides(db, task_id)
    return [MonitorOverrideOut.model_validate(row) for row in rows]


@router.delete(
    "/tasks/{task_id:int}/overrides/{override_id:int}",
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def delete_task_override(
    request: Request,
    task_id: int,
    override_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """解除单文件人工锁定（下次 plan 恢复自动识别）。"""
    row = db.get(MonitorOrganizeOverride, override_id)
    if row is None or row.task_id != task_id:
        raise not_found("MONITOR_OVERRIDE_NOT_FOUND", "覆盖记录不存在")
    db.delete(row)
    _audit(db, current, request, action="monitor_organize.override.delete", target_type="monitor_organize_override", target_id=str(override_id))
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- 分类规则


def _rule_item(rule: CategoryRule) -> CategoryRuleItem:
    match: dict[str, Any] | None = None
    if rule.match_json:
        try:
            parsed = json.loads(rule.match_json)
            if isinstance(parsed, dict):
                match = parsed
        except json.JSONDecodeError:
            match = None
    return CategoryRuleItem(name=rule.name, target=rule.target or "", match=match)


@router.get("/category-rules", response_model=CategoryRulesOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_category_rules(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    # 旧版单段默认规则先升级成多段（用户改过的不动），再按需补种默认值
    classify.upgrade_legacy_defaults(db)
    for media_type in classify.MEDIA_TYPES:
        classify.load_rules(db, media_type=media_type, create_defaults=True)
    db.commit()

    payload = CategoryRulesOut()
    for rule in route_queries.list_all_category_rules(db):
        item = _rule_item(rule)
        if rule.media_type == "movie":
            payload.movie.append(item)
        elif rule.media_type == "tv":
            payload.tv.append(item)
    return payload


@router.put("/category-rules", response_model=CategoryRulesOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_category_rules(
    request: Request,
    payload: CategoryRulesIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.movie is None and payload.tv is None:
        raise bad_request("MONITOR_RULES_EMPTY", "movie / tv 至少要传一组规则")
    for media_type, rules in (("movie", payload.movie), ("tv", payload.tv)):
        if rules is None:
            continue
        if not rules:
            raise bad_request("MONITOR_RULES_EMPTY", f"{media_type} 规则不能为空（至少留一条兜底规则）")
        classify.replace_rules(db, media_type, [rule.model_dump() for rule in rules])
    _audit(db, current, request, action="monitor_organize.rules.update", target_type="category_rules", target_id="all")
    db.commit()
    return get_category_rules(db=db, current=current)


# ---------------------------------------------------------------- 识别测试


@router.post("/identify/test", response_model=IdentifyTestOut, dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def identify_test(payload: IdentifyTestIn, current: CurrentUser = Depends(get_current_user_scoped)):
    """给一个文件名看识别结果（对齐现网 POST /api/media-organize/rules/test 的字段）。"""
    with session_scope(auto_commit=False) as db:
        db.expire_on_commit = False
        db.info["short_worker_reads"] = True
        import os as _os

        hint = payload.media_type if payload.media_type in ("movie", "tv") else "auto"
        raw_parent = str(payload.parent_dir or "").strip()
        result = identify.identify_with_cache(
            db,
            file_name=payload.filename,
            parent_dir=raw_parent,
            # 传了父目录时按「作品目录优先」识别，保留完整路径以支持防和谐多段谐音目录（如 厚毁/油期-）
            directory_title=identify.work_title_from_parent(raw_parent),
            path_hint=raw_parent,
            media_type_hint=hint,
            use_tmdb=bool(payload.use_tmdb),
            ai_enabled=bool(payload.ai_enabled),
            period_tag=bool(payload.period_tag),
        )
        # F-145: 持久化识别缓存写入与命中计数（原只读路由未 commit 导致 flush 在请求结束被回滚）
        db.commit()
        data = identify.enrich_payload(result, db=db, file_name=payload.filename)
        cache_meta = data.get("cache") if isinstance(data.get("cache"), dict) else {}
        return IdentifyTestOut(
            filename=payload.filename,
            cleaned_name=data.get("cleaned_name") or "",
            title=data.get("title"),
            title_alt=data.get("alt_title"),
            type=data.get("type") or "",
            year=data.get("year"),
            season=data.get("season"),
            episode=data.get("episode"),
            episode_range=data.get("episode_range"),
            screen_size=data.get("screen_size"),
            media_type=data.get("media_type"),
            tmdb_id=data.get("tmdb_id"),
            stage=data.get("stage"),
            confidence=float(data.get("confidence") or 0.0),
            needs_confirm=bool(data.get("needs_confirm")),
            is_pack=bool(data.get("is_pack")),
            is_variety=bool(data.get("is_variety")),
            period_no=data.get("period_no"),
            date_period=data.get("date_period"),
            version_tag=data.get("version_tag") or "",
            part=data.get("part") or "",
            reason=data.get("reason") or "",
            folder_name=data.get("folder_name") or "",
            file_name=data.get("file_name") or "",
            candidates=data.get("candidates") or [], learned_alias_hit=bool(data.get("learned_alias_hit")),
            cache=IdentifyCacheMetaOut(
                hit=bool(cache_meta.get("hit", result.cache_hit)),
                source=cache_meta.get("source", result.cache_source),
            ),
        )


# ---------------------------------------------------------------- AI 兜底识别配置


def _save_ai_config_impl(
    request: Request,
    payload: AIConfigUpdateIn,
    current: CurrentUser,
    db: Session,
) -> AIConfigOut:
    data = payload.model_dump(exclude_unset=True)
    try:
        cfg = ai_provider.save_ai_config(db, data, updated_by=current.user.username)
    except ValueError as exc:
        raise bad_request("AI_CONFIG_INVALID", str(exc))
    changed_fields = sorted(k for k in data.keys() if k != "api_key")
    if "api_key" in data and str(data.get("api_key") or "").strip() not in ("", "***", "****"):
        changed_fields.append("api_key(masked)")
    detail_str = json.dumps({"fields": changed_fields, "enabled": cfg.enabled, "model": cfg.model}, ensure_ascii=False)
    _audit(
        db,
        current,
        request,
        action="monitor_organize.ai_config.update",
        target_type="system_config",
        target_id="ai_provider",
        detail=detail_str,
    )
    db.commit()
    return AIConfigOut(**cfg.describe())


@router.get("/ai-config", response_model=AIConfigOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_ai_config(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    """获取当前 AI 兜底识别配置摘要（脱敏，绝不回显明文 API Key）。"""
    cfg = ai_provider.load_ai_config(db)
    return AIConfigOut(**cfg.describe())


@router.put("/ai-config", response_model=AIConfigOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_ai_config(
    request: Request,
    payload: AIConfigUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """手动保存 AI 兜底识别配置（PUT 语义，API Key 经 Fernet 透明加密落库并立即生效）。"""
    return _save_ai_config_impl(request, payload, current, db)


@router.patch("/ai-config", response_model=AIConfigOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_ai_config(
    request: Request,
    payload: AIConfigUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """手动保存 AI 兜底识别配置（PATCH 兼容别名）。"""
    return _save_ai_config_impl(request, payload, current, db)


@router.post("/ai-config/test", response_model=AIConfigTestOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def test_ai_config_endpoint(
    payload: AIConfigTestIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """测试 AI 接口连通性与 JSON 识别输出（更换 host 时必须重填 API Key，绝不把已存密钥发往外部新地址）。"""
    base_cfg = ai_provider.load_ai_config(db)
    body = payload or AIConfigTestIn()
    target_base_url = ai_provider.normalize_base_url(body.base_url) if body.base_url else base_cfg.base_url
    raw_key = (body.api_key or "").strip()
    using_stored_key = not raw_key or raw_key in ("***", "****") or "****" in raw_key
    if using_stored_key and body.base_url and not is_same_origin(target_base_url, base_cfg.base_url):
        msg = "更换接口地址测试时必须重新填写 API Key（安全策略禁止将已保存密钥发往其它主机）"
        return AIConfigTestOut(
            ok=False,
            latency_ms=0,
            model=(body.model or "").strip() or base_cfg.model,
            sample="",
            error=msg,
            message=msg,
            raw_reply="",
            parsed=None,
        )
    effective_key = base_cfg.api_key if using_stored_key else raw_key
    effective = ai_provider.AIConfig(
        enabled=True,
        base_url=target_base_url,
        model=(body.model or "").strip() or base_cfg.model,
        vision_model=(body.vision_model if body.vision_model is not None else base_cfg.vision_model),
        api_key=effective_key,
        timeout=float(body.timeout) if body.timeout is not None else min(base_cfg.timeout, 20.0),
        min_confidence=base_cfg.min_confidence,
        max_candidates=base_cfg.max_candidates,
        extra_prompt=body.extra_prompt if body.extra_prompt is not None else base_cfg.extra_prompt,
    )
    res = ai_provider.test_ai_connection(effective, probe_vision=bool(body.probe_vision))
    if res.get("ok") and res.get("vision_capable") in ("supported", "unsupported") and is_same_origin(target_base_url, base_cfg.base_url):
        try:
            ai_provider.save_ai_config(db, {"vision_capable": res["vision_capable"]})
            db.commit()
        except Exception as exc:
            logger.debug("persist vision_capable after test skipped: %s", exc)
    return AIConfigTestOut(**res)


@router.get("/ai-models", response_model=AIModelsFetchOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_ai_models_endpoint(
    base_url: str | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """代理请求已保存配置的 `{base_url}/models` 拉取可用模型列表（禁止通过 query 覆盖目标地址以防 SSRF/密钥外送）。"""
    base_cfg = ai_provider.load_ai_config(db)
    if base_url and not is_same_origin(ai_provider.normalize_base_url(base_url), base_cfg.base_url):
        raise bad_request(
            "AI_MODELS_BASE_URL_OVERRIDE_FORBIDDEN",
            "安全限制：GET /ai-models 仅允许请求已保存的接口地址，未保存的新地址请通过 POST /ai-config/models 并显式提供 API Key",
        )
    effective = ai_provider.AIConfig(
        enabled=True,
        base_url=base_cfg.base_url,
        model=base_cfg.model,
        api_key=base_cfg.api_key,
        timeout=min(base_cfg.timeout, 15.0),
    )
    res = ai_provider.fetch_ai_models(effective)
    return AIModelsFetchOut(**res)


@router.post("/ai-config/models", response_model=AIModelsFetchOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def fetch_ai_models_endpoint(
    payload: AIModelsFetchIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """从 OpenAI 兼容网关拉取模型列表（更换 host 时必须显式传入新 api_key，不外送已保存密钥）。"""
    base_cfg = ai_provider.load_ai_config(db)
    body = payload or AIModelsFetchIn()
    target_base_url = ai_provider.normalize_base_url(body.base_url) if body.base_url else base_cfg.base_url
    raw_key = (body.api_key or "").strip()
    using_stored_key = not raw_key or raw_key in ("***", "****") or "****" in raw_key
    if using_stored_key and body.base_url and not is_same_origin(target_base_url, base_cfg.base_url):
        msg = "更换接口地址拉取模型时必须重新填写 API Key（安全策略禁止将已保存密钥发往其它主机）"
        return AIModelsFetchOut(ok=False, models=[], error=msg, message=msg)
    effective_key = base_cfg.api_key if using_stored_key else raw_key
    effective = ai_provider.AIConfig(
        enabled=True,
        base_url=target_base_url,
        model=base_cfg.model,
        api_key=effective_key,
        timeout=float(body.timeout) if body.timeout is not None else min(base_cfg.timeout, 15.0),
    )
    res = ai_provider.fetch_ai_models(effective)
    return AIModelsFetchOut(**res)


# ---------------------------------------------------------------- F-059 冗余区台账、还原与清理


class RedundantPurgeIn(BaseModel):
    keep_days: int = Field(default=30, ge=0, le=3650)
    dry_run: bool = True
    item_ids: list[int] | None = None
    allow_permanent_delete: bool = False
    cleanup_missing_ghosts: bool = False


class RedundantAccountSettingsIn(BaseModel):
    custom_enabled: bool = False
    accounts: dict[str, str] = Field(default_factory=dict)


@router.get("/redundant/settings", dependencies=[Depends(require_permissions(TASK_READ))])
def get_redundant_settings_endpoint(db: Session = Depends(get_db)):
    return redundant_service.get_account_redundant_settings(db)


@router.put("/redundant/settings", dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_redundant_settings_endpoint(
    request: Request,
    payload: RedundantAccountSettingsIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        res = redundant_service.save_account_redundant_settings(
            db,
            custom_enabled=bool(payload.custom_enabled),
            accounts=dict(payload.accounts or {}),
        )
    except ValueError as exc:
        raise bad_request("MONITOR_REDUNDANT_PATH_INVALID", str(exc)) from exc
    _audit(
        db,
        current,
        request,
        action="monitor_organize.redundant.settings.update",
        target_type="system_config",
        target_id=redundant_service.REDUNDANT_ACCOUNT_DIRS_CONFIG_KEY,
        detail=f"custom_enabled={res.get('custom_enabled')} accounts={len(res.get('accounts') or {})}",
    )
    db.commit()
    return res


@router.get("/redundant/stats", dependencies=[Depends(require_permissions(TASK_READ))])
def get_redundant_stats_endpoint(db: Session = Depends(get_db)):
    return redundant_service.get_redundant_stats(db)


@router.get("/redundant/items", dependencies=[Depends(require_permissions(TASK_READ))])
def list_redundant_items_endpoint(
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=20, ge=1, le=200),
    db: Session = Depends(get_db),
):
    return redundant_service.list_redundant_items(db, page=page, page_size=page_size)


@router.post("/redundant/{log_id:int}/restore", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def restore_redundant_item_endpoint(
    request: Request,
    log_id: int,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    with session_scope(auto_commit=False) as db:
        db.expire_on_commit = False
        db.info["short_worker_reads"] = True
        res = redundant_service.restore_redundant_item(db, log_id)
        if not res.get("ok"):
            status_code = int(res.get("status_code") or 400)
            if status_code == 404:
                raise not_found("REDUNDANT_ITEM_NOT_FOUND", str(res.get("error") or "记录不存在"))
            raise bad_request("REDUNDANT_RESTORE_FAILED", str(res.get("error") or "还原失败"))
        _audit(db, current, request, action="monitor_organize.redundant.restore", target_type="operation_log", target_id=str(log_id))
        db.commit()
        return res


@router.post("/redundant/purge", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def purge_redundant_items_endpoint(
    request: Request,
    payload: RedundantPurgeIn | None = None,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    with session_scope(auto_commit=False) as db:
        db.expire_on_commit = False
        db.info["short_worker_reads"] = True
        body = payload or RedundantPurgeIn()
        res = redundant_service.purge_redundant_items(db, keep_days=body.keep_days, dry_run=bool(body.dry_run), item_ids=body.item_ids, allow_permanent_delete=bool(body.allow_permanent_delete), cleanup_missing_ghosts=bool(body.cleanup_missing_ghosts))
        if not body.dry_run:
            _audit(
                db,
                current,
                request,
                action="monitor_organize.redundant.purge",
                target_type="redundant",
                target_id="all",
                detail=f"keep_days={body.keep_days} purged={res.get('purged', 0)}",
            )
            db.commit()
        return res


# ---------------------------------------------------------------- F-046 识别缓存统计与清理


@router.get(
    "/identify/cache/stats",
    response_model=IdentifyCacheStatsOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_identify_cache_stats_endpoint(db: Session = Depends(get_db)):
    """F-046: 查询 TMDB 识别缓存统计（总数 / 命中数 / 命中率 / 最早记录时间）。"""
    return IdentifyCacheStatsOut(**identify_cache.get_identify_cache_stats(db))


@router.post(
    "/identify/cache/purge",
    response_model=IdentifyCachePurgeOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def purge_identify_cache_endpoint(
    request: Request,
    payload: IdentifyCachePurgeIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-046: 按天数清理识别缓存（older_than_days=0 清空全部），幂等。"""
    body = payload or IdentifyCachePurgeIn()
    res = identify_cache.purge_identify_cache(db, older_than_days=body.older_than_days)
    _audit(
        db,
        current,
        request,
        action="monitor_organize.identify_cache.purge",
        target_type="identify_cache",
        target_id="all",
        detail=f"older_than_days={body.older_than_days} deleted={res['deleted']}",
    )
    db.commit()
    return IdentifyCachePurgeOut(**res)


# ---------------------------------------------------------------------------
# F-149：综艺/多版本资源的「集号分配策略」
# ---------------------------------------------------------------------------
class EpisodeModeIn(BaseModel):
    mode: str | None = Field(default=None, max_length=32)
    extra_policy: str | None = Field(default=None, max_length=32)
    extra_keywords: list[str] | str | None = None


class EpisodeModeOut(BaseModel):
    mode: str
    source: str
    supported: list[str]
    description: str
    extra_policy: str = "same_season"
    extra_keywords: list[str] = Field(default_factory=list)
    supported_extra_policies: list[str] = Field(default_factory=list)
    default_extra_keywords: list[str] = Field(default_factory=list)
    extra_policy_description: str = ""


_EPISODE_MODE_DESC = {
    "per_period": "同一期的多个版本（上/下、沉浸版、抢先/抢鲜版、加更版）共用同一个集号（历史默认行为）",
    "per_file": "每个文件各占一个顺延集号（避免 Emby 把同 SxxEyy 合并成一集多版本）",
    "slot": "Emby 槽位编号（推荐综艺：按 期号×100+档位 固定为 S01E0301/0310/0330/0340，乱序补全零漂移，NFO 自动按真实期号查 TMDB 并锁定防覆盖）",
    "tmdb_season": "TMDB 全季与特别篇精准对齐（拉取 TMDB 全季分集含 Season 0 特别篇，按播出日期+标题+上下部精准归入 Season 00 / Season XX 绝对集号，低置信度转待确认防误改）",
}

_EXTRA_POLICY_DESC = {
    "same_season": "加更/花絮/衍生版与正片同季存放（按当前集号策略分配集号或固定槽位）",
    "season00": "自动把加更版/先导片/纯享版/未播版等衍生内容独立归入 Season 00 (Specials) 并编号 S00E...",
    "exclude": "匹配到加更版/花絮等衍生关键词的文件直接跳过不入库（保留原位置不动）",
}


def _build_episode_mode_out(db: Session, *, mode: str, source: str) -> EpisodeModeOut:
    extra_policy, extra_keywords = system_settings.get_variety_extra_config(db)
    return EpisodeModeOut(
        mode=mode,
        source=source,
        supported=list(episode_seq.VARIETY_EPISODE_MODES),
        description=_EPISODE_MODE_DESC.get(mode, ""),
        extra_policy=extra_policy,
        extra_keywords=extra_keywords,
        supported_extra_policies=list(episode_seq.VARIETY_EXTRA_POLICIES),
        default_extra_keywords=list(episode_seq.DEFAULT_VARIETY_EXTRA_KEYWORDS),
        extra_policy_description=_EXTRA_POLICY_DESC.get(extra_policy, ""),
    )


@router.get("/episode-mode", response_model=EpisodeModeOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_episode_mode(db: Session = Depends(get_db)) -> EpisodeModeOut:
    mode, source = system_settings.get_variety_episode_mode_with_source(db)
    return _build_episode_mode_out(db, mode=mode, source=source)


@router.put("/episode-mode", response_model=EpisodeModeOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_episode_mode(payload: EpisodeModeIn, db: Session = Depends(get_db)) -> EpisodeModeOut:
    mode, source = system_settings.get_variety_episode_mode_with_source(db)
    try:
        if payload.mode is not None:
            mode = system_settings.update_variety_episode_mode(db, mode=payload.mode)
            source = "db"
        if payload.extra_policy is not None or payload.extra_keywords is not None:
            system_settings.update_variety_extra_config(
                db,
                policy=payload.extra_policy,
                keywords=payload.extra_keywords,
            )
    except ValueError as exc:
        raise bad_request("MONITOR_EPISODE_MODE_INVALID", str(exc)) from exc
    db.commit()
    return _build_episode_mode_out(db, mode=mode, source=source)

# ---------------------------------------------------------------- 存量库重编号（F-149 / R2-156）


class RenumberIn(BaseModel):
    root: str = Field(min_length=1, max_length=2000)
    account_name: str | None = Field(default=None, max_length=128)
    dry_run: bool = True
    strategy: Literal["sequential", "slot", "date_seq"] = "sequential"
    extra_policy: Literal["same_season", "season00", "exclude"] = "same_season"
    extra_keywords: list[str] | None = None
    title_override: str | None = Field(default=None, max_length=128)
    season_override: int | None = Field(default=None, ge=0, le=99)
    max_depth: int = Field(default=5, ge=1, le=8)
    max_dirs: int = Field(default=200, ge=1, le=2000)
    # 只处理前 N 个改动就停（0=不限），便于小步试跑
    stop_after: int = Field(default=0, ge=0, le=5000)
    async_mode: bool = False


@router.get("/renumber/state", response_model=dict, dependencies=[Depends(require_permissions(TASK_READ))])
def get_renumber_state() -> dict:
    """查询存量综艺重编号运行态（用于切页/刷新自动恢复进度条）。"""
    from app.services.monitor_organize import renumber as renumber_service

    return renumber_service.get_renumber_state()


@router.get("/renumber/jobs/{job_id}", response_model=dict, dependencies=[Depends(require_permissions(TASK_READ))])
def get_renumber_job(job_id: str) -> dict:
    """轮询存量综艺重编号异步任务进度（阶段/done/total/当前文件名/结果）。"""
    from app.services.monitor_organize import renumber as renumber_service

    return renumber_service.get_renumber_job(job_id)


@router.post("/renumber/jobs/{job_id}/cancel", response_model=dict, dependencies=[Depends(require_permissions(TASK_WRITE))])
def cancel_renumber_job(job_id: str) -> dict:
    """安全停止正在执行中的存量综艺重编号任务（当前文件改完后中止）。"""
    from app.services.monitor_organize import renumber as renumber_service

    return renumber_service.cancel_renumber_job(job_id)


@router.post("/renumber", response_model=dict, dependencies=[Depends(require_permissions(TASK_WRITE))])
def renumber_library(
    payload: RenumberIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """把存量库里「同一期多版本共用集号」的综艺按 (期号, 上/下, 版本) 重新编号（支持 sequential 连续重编 与 slot Emby 槽位重编）。

    默认 dry_run=True 只预览；apply 时逐条 `rename`，失败不影响其它文件，整批幂等。
    传 async_mode=True 时提交到后台线程池并返回 job_id，前端可实时轮询进度与安全停止。
    """
    from app.services.monitor_organize import renumber as renumber_service

    if payload.async_mode:
        job = renumber_service.submit_renumber_job(
            root=payload.root,
            account_name=(payload.account_name or "").strip(),
            dry_run=bool(payload.dry_run),
            strategy=str(payload.strategy or "sequential"),
            extra_policy=str(payload.extra_policy or "same_season"),
            extra_keywords=payload.extra_keywords,
            title_override=str(payload.title_override or "").strip(),
            season_override=payload.season_override,
            max_depth=int(payload.max_depth),
            max_dirs=int(payload.max_dirs),
            stop_after=int(payload.stop_after),
        )
        _audit(
            db,
            current,
            request,
            action="monitor_organize.renumber",
            target_type="monitor_organize",
            target_id=str(payload.root)[:64],
            detail=json.dumps(
                {
                    "async": True,
                    "job_id": job.get("job_id"),
                    "dry_run": bool(payload.dry_run),
                    "strategy": job.get("strategy"),
                    "extra_policy": job.get("extra_policy"),
                    "account_name": job.get("account_name"),
                },
                ensure_ascii=False,
            ),
        )
        db.commit()
        return job

    try:
        result = renumber_service.renumber_variety(
            db,
            root=payload.root,
            account_name=(payload.account_name or "").strip(),
            dry_run=bool(payload.dry_run),
            strategy=str(payload.strategy or "sequential"),
            extra_policy=str(payload.extra_policy or "same_season"),
            extra_keywords=payload.extra_keywords,
            title_override=str(payload.title_override or "").strip(),
            season_override=payload.season_override,
            max_depth=int(payload.max_depth),
            max_dirs=int(payload.max_dirs),
            stop_after=int(payload.stop_after),
        )
    except ValueError as exc:
        raise bad_request("MONITOR_RENUMBER_INVALID", str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 网盘侧异常统一成 400 带原因
        raise bad_request("MONITOR_RENUMBER_FAILED", f"重编号失败：{exc}") from exc
    _audit(
        db,
        current,
        request,
        action="monitor_organize.renumber",
        target_type="monitor_organize",
        target_id=str(payload.root)[:64],
        detail=json.dumps(
            {
                "dry_run": bool(payload.dry_run),
                "strategy": result.get("strategy"),
                "extra_policy": result.get("extra_policy"),
                "account_name": result.get("account_name"),
                "dirs_scanned": result.get("dirs_scanned"),
                "changed": result.get("changed"),
                "moved_to_specials": result.get("moved_to_specials"),
                "excluded": result.get("excluded"),
                "failed": result.get("failed"),
            },
            ensure_ascii=False,
        ),
    )
    db.commit()
    return result


@router.get(
    "/identify-words",
    response_model=GlobalIdentifyWordsOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_global_identify_words_api(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> GlobalIdentifyWordsOut:
    """获取全站共享的自定义识别词（屏蔽 / 替换 / 直绑 TMDB+季号 / 集号偏移）。"""
    _ = current
    rules = identify_words.get_global_identify_words(db)
    return GlobalIdentifyWordsOut(rules=[GlobalIdentifyWordItem(**r) for r in rules])


@router.put(
    "/identify-words",
    response_model=GlobalIdentifyWordsOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def update_global_identify_words_api(
    payload: GlobalIdentifyWordsUpdateIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GlobalIdentifyWordsOut:
    """保存全站共享的自定义识别词（校验安全正则防 ReDoS）。"""
    raw_rules: list[dict[str, Any]] = []
    for idx, item in enumerate(payload.rules, start=1):
        data = item.model_dump()
        if data["rule_type"] in ("ignore", "regex_replace", "tmdb_bind", "ep_offset"):
            try:
                identify_words.validate_identify_word_regex(data["rule_type"], data["pattern"])
            except ValueError as exc:
                raise bad_request("INVALID_REGEX", f"第 {idx} 条识别词正则不安全或无效：{exc}") from exc
        if data["rule_type"] == "tmdb_bind" and not data.get("tmdb_id"):
            raise bad_request("VALIDATION_ERROR", f"第 {idx} 条「直绑 TMDB」规则必须填写有效的 TMDB ID")
        if data["rule_type"] == "ep_offset" and int(data.get("episode_offset") or 0) == 0 and ">>" not in data["pattern"]:
            raise bad_request("VALIDATION_ERROR", f"第 {idx} 条「集号偏移」规则偏移量不能为 0")
        raw_rules.append(data)

    saved = identify_words.save_global_identify_words(db, raw_rules)
    _audit(db, current, request, action="monitor_organize.identify_words.update", target_type="monitor_organize", target_id="global_identify_words", detail=f"count={len(saved)}")
    db.commit()
    return GlobalIdentifyWordsOut(rules=[GlobalIdentifyWordItem(**r) for r in saved])


class IdentifyWordsImportIn(BaseModel):
    text: str = Field(default="")
    mode: Literal["merge", "replace"] = "merge"


@router.get("/identify-words/export", dependencies=[Depends(require_permissions(TASK_READ))])
def export_global_identify_words_api(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)) -> dict[str, Any]:
    _ = current
    items = identify_words.get_global_identify_words(db)
    return {"text": identify_words.export_identify_words_text(items), "items": items, "count": len(items)}


@router.post("/identify-words/import", dependencies=[Depends(require_permissions(TASK_WRITE))])
def import_global_identify_words_api(payload: IdentifyWordsImportIn, request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        res = identify_words.import_global_identify_words(db, text=payload.text, mode=payload.mode)
    except identify_words.ConfigCorruptedError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), 409) from exc
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    _audit(db, current, request, action="monitor_organize.identify_words.import", target_type="monitor_organize", target_id="global_identify_words", detail=f"mode={payload.mode} added={res['added']} total={res['total']}")
    db.commit()
    return res


@router.get(
    "/naming-center/advanced",
    response_model=NamingCenterAdvancedOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_naming_center_advanced(db: Session = Depends(get_db)) -> NamingCenterAdvancedOut:
    """v2.39.11: 读取识别与命名中心扩展策略（风格预设、剧集/动漫特别篇、DV/HDR 共存、伪装 ISO 还原）。"""
    return NamingCenterAdvancedOut(**system_settings.get_naming_center_advanced_config(db))


@router.put(
    "/naming-center/advanced",
    response_model=NamingCenterAdvancedOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def update_naming_center_advanced(
    payload: NamingCenterAdvancedIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> NamingCenterAdvancedOut:
    """v2.39.11: 保存识别与命名中心扩展策略。"""
    try:
        fields_set = getattr(payload, "model_fields_set", set())
        saved = system_settings.update_naming_center_advanced_config(
            db,
            naming_style_preset=payload.naming_style_preset,
            tv_special_policy=payload.tv_special_policy,
            allow_hdr_variants_coexist=payload.allow_hdr_variants_coexist,
            restore_disguised_iso=payload.restore_disguised_iso,
            custom_naming_templates=(
                [item.model_dump() for item in payload.custom_naming_templates]
                if payload.custom_naming_templates is not None
                else None
            ),
            active_custom_template_id=payload.active_custom_template_id,
            clear_active_custom_template_id=(
                "active_custom_template_id" in fields_set and payload.active_custom_template_id is None
            ),
        )
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    _audit(
        db,
        current,
        request,
        action="monitor_organize.naming_center.update",
        target_type="monitor_organize",
        target_id="naming_center_advanced",
        detail=json.dumps(saved, ensure_ascii=False),
    )
    db.commit()
    return NamingCenterAdvancedOut(**saved)


def _resolve_plan_item_media_location(
    db: Session, item_id: int
) -> tuple[MonitorOrganizePlanItem, MonitorSource, str, str]:
    """定位计划项对应的物理/云盘媒体位置（返回 item, source, local_path, cloud_rel_path）。"""
    item = db.get(MonitorOrganizePlanItem, item_id)
    if item is None:
        raise not_found("MONITOR_PLAN_ITEM_NOT_FOUND", "计划项不存在")
    run = db.get(MonitorOrganizeRun, item.run_id)
    if run is None:
        raise not_found("MONITOR_RUN_NOT_FOUND", "运行记录不存在")
    task = db.get(MonitorOrganizeTask, run.task_id)
    if task is None:
        raise not_found("MONITOR_TASK_NOT_FOUND", "整理任务不存在")
    source = db.get(MonitorSource, task.source_id) if task.source_id else None
    if source is None:
        raise not_found("MONITOR_SOURCE_NOT_FOUND", "关联监控源不存在")

    origin_path = str(item.origin_path or "").strip()
    is_local = str(getattr(source, "source_type", "account") or "account").strip().lower() in ("local", "offline")
    if is_local:
        if origin_path:
            try:
                validate_local_organize_path(origin_path, field_name="origin_path")
            except ValueError as exc:
                raise bad_request("VALIDATION_ERROR", f"本地视频路径不合法或超出白名单：{exc}") from exc
        return item, source, None, None, origin_path, ""
    acc_name = str(getattr(source, "account_name", "") or "").strip()
    acc = route_queries.get_drive_account_by_name(db, acc_name) if acc_name else None
    acc_id = int(acc.id) if acc is not None else None
    drive_type = str(acc.drive_type or "").strip().lower() if acc is not None else None
    return item, source, acc_id, drive_type, "", origin_path


@router.post(
    "/items/{item_id:int}/probe-header",
    response_model=MediaHeaderProbeOut,
    dependencies=[Depends(require_permissions_scoped(TASK_WRITE))],
)
def probe_plan_item_header(
    item_id: int,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> MediaHeaderProbeOut:
    """v2.39.11 / v2.41.0: 极速探测视频前 512KB 内嵌标题与伪装 .iso 真实格式（不消耗 AI Token、支持本地与全 8 网盘）。"""
    with session_scope(auto_commit=False) as db:
        db.expire_on_commit = False
        db.info["short_worker_reads"] = True
        _ = current
        item, _source, acc_id, drive_type, local_path, cloud_rel_path = _resolve_plan_item_media_location(db, item_id)
        db.commit()
        res = media_probe.probe_video_header_metadata(
            db,
            local_path=local_path,
            account_id=acc_id,
            drive_type=drive_type,
            rel_path=cloud_rel_path,
            file_name=str(item.origin_name or ""),
        )
        return MediaHeaderProbeOut(**res.to_dict())


@router.post(
    "/items/{item_id:int}/vision-identify",
    response_model=VisionIdentifyOut,
    dependencies=[Depends(require_permissions_scoped(TASK_WRITE))],
)
def vision_identify_plan_item(
    item_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> VisionIdentifyOut:
    """v2.39.11 / v2.41.0: 按需 AI 看图识片（五重防护，仅用户手动点击触发，不自动批跑；支持本地与全 8 网盘）。"""
    with session_scope(auto_commit=False) as db:
        db.expire_on_commit = False
        db.info["short_worker_reads"] = True
        item, _source, acc_id, drive_type, local_path, cloud_rel_path = _resolve_plan_item_media_location(db, item_id)
        origin_p = str(item.origin_path or "").replace("\\", "/")
        parent_dir = origin_p.rsplit("/", 1)[0] if "/" in origin_p else ""
        db.commit()
        res = media_probe.vision_identify_media(
            db,
            local_path=local_path,
            account_id=acc_id,
            drive_type=drive_type,
            rel_path=cloud_rel_path,
            file_name=str(item.origin_name or ""),
            parent_dir=parent_dir,
        )
        _audit(
            db,
            current,
            request,
            action="monitor_organize.item.vision_identify",
            target_type="monitor_organize_plan_item",
            target_id=str(item_id),
            detail=f"model={res.model_used} title={res.title} frames={res.frames_used}",
        )
        db.commit()
        return VisionIdentifyOut(**res.to_dict())
