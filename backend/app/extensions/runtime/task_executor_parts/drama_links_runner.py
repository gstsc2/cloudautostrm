"""v2.66.0: 追剧多链接/零链接自动搜源、115 单集多链补存队列消费与结果树合并。"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm.attributes import set_committed_value
from treelib import Tree

from app.core.errors import bad_request
from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drama_executor import SkipTask
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.drama_orchestrator.multi_version import drama_destination_options
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services import drama_autosource_ephemeral as ephemeral
from app.services.drama_cross_drive import json_object
from app.services.drama_share_autoupdate import is_115_auto_update_task, resolve_drama_shareurl_update
from app.services.drama_share_expiry import is_invalid_share
from app.services.drama_link_stability import (
    record_link_bound, record_link_confirmed_invalid, record_link_preview_success,
)
from app.services.invalid_share_links import upsert_invalid_share_link
from app.services.task_share_links import (
    STATUS_UNKNOWN, STATUS_INVALID, STATUS_OK,
    load_share_links,
    mark_link_status,
    pick_run_link_candidates,
)

SHARE_LINK_STAGES = {"share_parse", "get_stoken", "fetch_share_items"}
logger = logging.getLogger(__name__)


def _te_mod():
    from app.extensions.runtime import task_executor

    return task_executor


def _record_link_failure(db, task_id: int, url: str, reason: str, invalid: bool) -> None:
    if ephemeral.is_linkless_autosource(db.get(Task, task_id)):
        if invalid:
            ephemeral.mark_dead(db, url)
        return
    mark_link_status(db, task_id, url, status=STATUS_INVALID if invalid else STATUS_UNKNOWN, reason=reason)
    if invalid:
        record_link_confirmed_invalid(db, url=url, reason=reason)
        upsert_invalid_share_link(db, shareurl=url, drive_type=AdapterRegistry.detect_drive_type(url), message=reason)


def _record_link_success(db, task_id, url, anchor=None):
    if anchor:
        from app.services.task_share_links import save_verified_anchor
        save_verified_anchor(db, task_id, url, anchor)
    mark_link_status(db, task_id, url, status=STATUS_OK)
    record_link_preview_success(db, url=url)


def _save_pending_queue(executor, task, task_id, queue, active_url):
    key = "pending_episode_share_queue"
    original = json_object(task.extra_json)

    def encode(extra):
        if queue:
            extra[key] = list(queue)
        else:
            extra.pop(key, None)
        return json.dumps(extra, ensure_ascii=False)

    def persist(db):
        row = db.get(Task, task_id, with_for_update=True)
        if row is None:
            return None
        current = json_object(row.extra_json)
        if current.get(key) != original.get(key):
            return None
        saved_json = encode(current)
        row.extra_json = saved_json
        if active_url:
            from app.services.task_share_links import replace_active_link

            replace_active_link(db, row, active_url, source="auto_search")
            record_link_preview_success(db, url=active_url)
            record_link_bound(db, url=active_url)
        return saved_json

    saved_json = executor._write_with_session(persist)
    if isinstance(saved_json, str):
        set_committed_value(task, "extra_json", saved_json)


_URL_EXPLICIT_SE_RE = re.compile(r"(?<![A-Za-z0-9])S0*(\d{1,2})E0*(\d{1,4})(?![A-Za-z0-9])", re.I)
_URL_EXPLICIT_EP_RE = re.compile(r"(?:^|[/_\-.])e0*(\d{1,4})(?:$|[/_\-.?#])", re.I)


def _guard_gap_fill_slot(executor, *, persist_links: bool, task_id: int, season: int, episode: int, url: str, title: str, file_size: int | None = None) -> dict[str, Any]:
    if not persist_links or task_id <= 0 or season <= 0 or episode <= 0:
        return {"allow_dispatch": True, "acquired": False, "dispatch_id": "", "reason": ""}
    from app.services.drama_gap_fill import guard_regular_episode_dispatch

    try:
        res = executor._write_with_session(
            lambda db: guard_regular_episode_dispatch(
                db, task_id=task_id, season=season, episode=episode, shareurl=url, filename=title, file_size=file_size,
            )
        )
    except Exception as exc:
        logger.warning("槽位锁校验异常，保守阻断派发 task_id=%s S%02dE%02d err=%s", task_id, season, episode, scrub_sensitive_text(str(exc)))
        return {"allow_dispatch": False, "acquired": False, "dispatch_id": "", "reason": "槽位锁查询异常，保守跳过本次派发"}
    if not isinstance(res, dict):
        return {"allow_dispatch": False, "acquired": False, "dispatch_id": "", "reason": "槽位锁返回异常，保守跳过本次派发"}
    return res


def _finish_gap_fill_slot(
    executor,
    *,
    persist_links: bool,
    task_id: int,
    season: int,
    episode: int,
    dispatch_id: str,
    outcome: str,
    cloud_fid: str = "",
    cloud_file_name: str = "",
    error: str = "",
) -> None:
    if not persist_links or not dispatch_id or task_id <= 0 or season <= 0 or episode <= 0:
        return
    from app.services.drama_gap_fill import finish_regular_episode_dispatch

    try:
        executor._write_with_session(
            lambda db: finish_regular_episode_dispatch(
                db, task_id=task_id, season=season, episode=episode, dispatch_id=dispatch_id,
                outcome=outcome, cloud_fid=cloud_fid, cloud_file_name=cloud_file_name, error=error,
            )
        )
    except Exception as exc:
        logger.warning("单集补存回写漏集槽位失败 task_id=%s S%02dE%02d err=%s", task_id, season, episode, scrub_sensitive_text(str(exc)))


def _mark_wash_handoff_done(executor, *, persist_links: bool, task_id: int, season: int, episode: int, handoff_id: str, status: str, detail: str = "") -> None:
    if not persist_links or not handoff_id or task_id <= 0 or season <= 0 or episode <= 0:
        return
    from app.services.drama_gap_fill import mark_wash_handoff_consumed

    try:
        executor._write_with_session(
            lambda db: mark_wash_handoff_consumed(
                db, task_id=task_id, season=season, episode=episode, handoff_id=handoff_id, status=status, detail=detail,
            )
        )
    except Exception as exc:
        logger.warning("洗版移交回写失败 task_id=%s S%02dE%02d err=%s", task_id, season, episode, scrub_sensitive_text(str(exc)))


def _resolve_main_link_single_episode(executor, task: Task, task_data: dict[str, Any], url: str, *, persist_links: bool, task_id: int) -> tuple[int, int] | None:
    """识别主链/备链是否指向单集分享（覆盖 active_link_episode_hint、last_switch_diff 与显式单集 URL 提示）。"""
    clean_url = str(url or "").strip()
    if not clean_url:
        return None
    extra = json_object(getattr(task, "extra_json", None))
    if persist_links and task_id > 0:
        try:
            fresh_raw = executor._write_with_session(lambda db: getattr(db.get(Task, task_id), "extra_json", None))
            if fresh_raw:
                extra = json_object(fresh_raw)
        except Exception as exc:
            logger.debug("read fresh extra_json for main link episode hint skipped: %s", scrub_sensitive_text(str(exc)))
    td_extra = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
    hint = task_data.get("_main_link_episode_hint") or extra.get("active_link_episode_hint") or td_extra.get("active_link_episode_hint")
    if isinstance(hint, dict) and str(hint.get("url") or "").strip() == clean_url and int(hint.get("files") or 1) == 1:
        sn, ep = int(hint.get("season") or 0), int(hint.get("episode") or 0)
        if sn > 0 and ep > 0:
            return sn, ep
    as_diff = ((extra.get("auto_search") or {}).get("last_switch_diff") or {}) if isinstance(extra.get("auto_search"), dict) else {}
    new_info = as_diff.get("new") if isinstance(as_diff.get("new"), dict) else {}
    if str(new_info.get("shareurl") or "").strip() == clean_url and int(new_info.get("files") or 0) == 1:
        sn, ep = int(new_info.get("season") or 0), int(new_info.get("episode") or 0)
        if sn > 0 and ep > 0:
            return sn, ep
    slots = ((extra.get("gap_fill_v1") or {}).get("slots") or {}) if isinstance(extra.get("gap_fill_v1"), dict) else {}
    if not slots and not ((extra.get("gap_fill") or {}).get("enabled") if isinstance(extra.get("gap_fill"), dict) else False):
        return None
    for slot in slots.values():
        if not isinstance(slot, dict):
            continue
        if str(slot.get("dispatched_shareurl") or "").strip() == clean_url:
            sn, ep = int(slot.get("season") or 0), int(slot.get("episode") or 0)
            if sn > 0 and ep > 0:
                return sn, ep
    m_se = _URL_EXPLICIT_SE_RE.search(clean_url)
    if m_se:
        return int(m_se.group(1)), int(m_se.group(2))
    m_ep = _URL_EXPLICIT_EP_RE.search(clean_url)
    if m_ep:
        sn = int(extra.get("target_season") or extra.get("season") or td_extra.get("target_season") or 1)
        ep = int(m_ep.group(1))
        if sn > 0 and ep > 0 and f"S{sn:02d}E{ep:02d}" in slots:
            return sn, ep
    return None


def _execute_main_link_guarded(executor, *, task: Task, task_data: dict[str, Any], adapter: Any, log: ExecutionLog, persist_links: bool, task_id: int, url: str) -> tuple[bool, Tree | None]:
    """统一接入常规追更主链持久槽位锁（单集主链前置拦截 + 合集主链逐集透传守卫）。"""
    main_se = _resolve_main_link_single_episode(executor, task, task_data, url, persist_links=persist_links, task_id=task_id)
    main_dispatch_id = ""
    if main_se is not None:
        g = _guard_gap_fill_slot(
            executor, persist_links=persist_links, task_id=task_id, season=main_se[0], episode=main_se[1],
            url=url, title=str(task_data.get("taskname") or ""),
        )
        if not g.get("allow_dispatch", True):
            log.line(f"SKIP: 常规追更主链 S{main_se[0]:02d}E{main_se[1]:02d} {g.get('reason') or '已由漏集补全占用，跳过并发二次转存'}")
            return False, None
        main_dispatch_id = str(g.get("dispatch_id") or "")
        task_data.pop("_gap_fill_file_guard", None)
        task_data.pop("_gap_fill_file_finish", None)
    elif persist_links and task_id > 0:
        task_data["_gap_fill_file_guard"] = lambda sn, ep, fname, fsize: _guard_gap_fill_slot(
            executor, persist_links=True, task_id=task_id, season=sn, episode=ep, url=url, title=fname, file_size=fsize,
        )
        task_data["_gap_fill_file_finish"] = lambda sn, ep, did, out, cfid="", cname="", err="": _finish_gap_fill_slot(
            executor, persist_links=True, task_id=task_id, season=sn, episode=ep,
            dispatch_id=did, outcome=out, cloud_fid=cfid, cloud_file_name=cname, error=err,
        )

    finalized = False
    try:
        tree = executor._execute_drama_task(adapter, task_data, log)
        if main_se is not None and main_dispatch_id:
            cnt = int(getattr(tree, "_transfer_count", 0) or 0)
            _finish_gap_fill_slot(
                executor, persist_links=persist_links, task_id=task_id, season=main_se[0], episode=main_se[1],
                dispatch_id=main_dispatch_id, outcome="transferred" if cnt > 0 else "skipped",
            )
            finalized = True
        return True, tree
    except SkipTask as skip_exc:
        if main_se is not None and main_dispatch_id:
            _finish_gap_fill_slot(
                executor, persist_links=persist_links, task_id=task_id, season=main_se[0], episode=main_se[1],
                dispatch_id=main_dispatch_id, outcome="skipped", error=str(skip_exc),
            )
            finalized = True
        raise
    except Exception as exc:
        if main_se is not None and main_dispatch_id:
            st = log.stage or "unknown"
            outcome = "failed_confirmed" if st in SHARE_LINK_STAGES else "unknown"
            _finish_gap_fill_slot(
                executor, persist_links=persist_links, task_id=task_id, season=main_se[0], episode=main_se[1],
                dispatch_id=main_dispatch_id, outcome=outcome, error=str(exc),
            )
            finalized = True
        raise
    finally:
        task_data.pop("_gap_fill_file_guard", None)
        task_data.pop("_gap_fill_file_finish", None)
        if main_se is not None and main_dispatch_id and not finalized:
            st = log.stage or "unknown"
            outcome = "skipped" if st in SHARE_LINK_STAGES or st in ("validate_schedule", "ensure_dest_dir", "plan_transfer") else "unknown"
            _finish_gap_fill_slot(
                executor, persist_links=persist_links, task_id=task_id, season=main_se[0], episode=main_se[1],
                dispatch_id=main_dispatch_id, outcome=outcome, error="主链执行中断",
            )


def _run_pending_queue_item(
    executor, *, task_id: int, task_data: dict[str, Any], adapter: Any, log: ExecutionLog,
    persist_links: bool, q_item: dict[str, Any], q_sn: int, q_ep: int, q_url: str,
    consumed_q: int, total_q: int, round_saved_ep_keys: set[str],
    persist_fn: Any, remaining_queue: list[dict[str, Any]],
) -> tuple[bool, Tree | None, bool, str]:
    is_wash_handoff = bool(q_item.get("wash_handoff"))
    wash_handoff_id = str(q_item.get("wash_handoff_id") or "").strip()
    gap_dispatch_id = ""
    if not is_wash_handoff:
        gap_guard = _guard_gap_fill_slot(
            executor, persist_links=persist_links, task_id=task_id, season=q_sn, episode=q_ep,
            url=q_url, title=str(q_item.get("title") or ""),
        )
        if not gap_guard.get("allow_dispatch", True):
            log.line(f"SKIP: 单集补存队列 S{q_sn:02d}E{q_ep:02d} {gap_guard.get('reason') or '已由漏集补全占用，跳过重复转存'}")
            persist_fn(remaining_queue)
            return False, None, False, "__slot_locked__"
        gap_dispatch_id = str(gap_guard.get("dispatch_id") or "")
    log.set_stage("execute_drama")
    log.section(f"单集队列{'洗版' if is_wash_handoff else '补存'} S{q_sn:02d}E{q_ep:02d} ({consumed_q}/{total_q})")
    task_data["shareurl"] = q_url
    task_data["startfid"] = ""
    task_data["quality_saved_ep_keys"] = set(round_saved_ep_keys)
    task_succeeded = False
    slot_finalized = False
    try:
        q_tree = executor._execute_drama_task(adapter, task_data, log)
        ephemeral.annotate(task_data, q_tree, q_url)
        task_succeeded = True
    except SkipTask as q_skip:
        if is_wash_handoff:
            _mark_wash_handoff_done(executor, persist_links=persist_links, task_id=task_id, season=q_sn, episode=q_ep, handoff_id=wash_handoff_id, status="skipped", detail=str(q_skip))
        else:
            _finish_gap_fill_slot(executor, persist_links=persist_links, task_id=task_id, season=q_sn, episode=q_ep, dispatch_id=gap_dispatch_id, outcome="skipped", error=str(q_skip))
        slot_finalized = True
        log.line(f"SKIP: 单集队列 S{q_sn:02d}E{q_ep:02d} 跳过：{q_skip}")
        persist_fn(remaining_queue)
        return False, None, is_wash_handoff, wash_handoff_id
    except Exception as q_exc:
        clean_err = scrub_sensitive_text(str(q_exc))
        if is_wash_handoff:
            _mark_wash_handoff_done(executor, persist_links=persist_links, task_id=task_id, season=q_sn, episode=q_ep, handoff_id=wash_handoff_id, status="failed", detail=clean_err)
        else:
            err_outcome = "failed_confirmed" if (log.stage or "") in SHARE_LINK_STAGES else "unknown"
            _finish_gap_fill_slot(executor, persist_links=persist_links, task_id=task_id, season=q_sn, episode=q_ep, dispatch_id=gap_dispatch_id, outcome=err_outcome, error=clean_err)
        slot_finalized = True
        if persist_links and log.stage in SHARE_LINK_STAGES and is_invalid_share(str(q_exc)):
            try:
                executor._write_with_session(lambda db: _record_link_failure(db, task_id, q_url, clean_err, True))
            except Exception as write_exc:
                logger.warning("补存链接失效写回失败 task_id=%s err=%s", task_id, scrub_sensitive_text(str(write_exc)))
        log.line(f"WARN: 单集队列 S{q_sn:02d}E{q_ep:02d} 失败，继续下一条：{clean_err}")
        logger.warning("单集补存队列消费失败 task_id=%s S%02dE%02d err=%s", task_id, q_sn, q_ep, clean_err)
        persist_fn(remaining_queue)
        return False, None, is_wash_handoff, wash_handoff_id
    finally:
        if not task_succeeded and not slot_finalized and gap_dispatch_id and not is_wash_handoff:
            st_now = log.stage or "unknown"
            fin_out = "skipped" if st_now in SHARE_LINK_STAGES or st_now in ("validate_schedule", "ensure_dest_dir", "plan_transfer") else "unknown"
            _finish_gap_fill_slot(executor, persist_links=persist_links, task_id=task_id, season=q_sn, episode=q_ep, dispatch_id=gap_dispatch_id, outcome=fin_out, error="单集队列执行中断")
    return True, q_tree, is_wash_handoff, gap_dispatch_id or wash_handoff_id


def record_link_counts(task, total, ok_count):
    setattr(task, "_runtime_link_total", total)
    setattr(task, "_runtime_link_ok_count", ok_count)


class TaskDramaLinksMixin:
    def _prepare_zero_link_drama_backfill(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        log: ExecutionLog,
        persist_execution: bool,
    ) -> tuple[bool, TaskExecution | None]:
        """INV-07: 零链接追剧任务必须在选账号适配器前先完成自动搜源回填，避免无链接时误报「没有可用的驱动账号」。"""
        is_drama_task = str(task_data.get("task_type") or "drama").strip().lower() in ("drama", "generic", "")
        if not is_drama_task:
            return False, None

        task_id = int(getattr(task, "id", 0) or 0)
        payload_urls = task_data.get("shareurls")
        if ephemeral.is_linkless_autosource(task, task_data.get("extra")):
            return False, None
        if task_id <= 0 and isinstance(payload_urls, list) and payload_urls:
            candidates = list(dict.fromkeys(str(x or "").strip() for x in payload_urls if str(x or "").strip()))
        else:
            candidates = pick_run_link_candidates(task)
        active_url = str(task_data.get("shareurl") or "").strip()
        if not candidates and active_url:
            candidates = [active_url]
        if candidates:
            return False, None

        task_data["_zero_link_backfill_attempted"] = True
        log.set_stage("auto_search_backfill")
        log.section("零链接自动搜源")

        backfill: dict[str, Any] = {}
        if task_id > 0:
            def _run_backfill_tx(db: Session) -> dict[str, Any]:
                db_task = db.get(Task, task_id)
                if db_task is None:
                    return {"updated": False, "reason": "task_not_found"}
                res = _te_mod().resolve_drama_shareurl_update(
                    db,
                    db_task,
                    respect_toggle=False,
                    trigger="task_run",
                )
                return {
                    **(res or {}),
                    "db_shareurl": str(getattr(db_task, "shareurl", "") or "").strip(),
                    "db_account_name": getattr(db_task, "account_name", None),
                    "db_savepath": str(getattr(db_task, "savepath", "") or "").strip(),
                    "db_extra_json": getattr(db_task, "extra_json", None),
                }

            try:
                backfill = self._write_with_session(_run_backfill_tx) or {}
            except Exception as exc:
                log.line(f"WARN: 自动搜源异常 err={exc}")
                backfill = {"updated": False, "reason": f"error:{type(exc).__name__}"}

            new_url = str(backfill.get("new_shareurl") or backfill.get("db_shareurl") or "").strip()
            if new_url:
                task_data["shareurl"] = new_url
                task_data["shareurls"] = [new_url]
                try:
                    task.shareurl = new_url
                except Exception as exc:
                    logger.debug("sync task.shareurl skipped: %s", exc)
                db_acc = str(backfill.get("db_account_name") or "").strip() or None
                if db_acc:
                    task_data["account_name"] = db_acc
                    try:
                        task.account_name = db_acc
                    except Exception as exc:
                        logger.debug("sync task.account_name skipped: %s", exc)
                db_sp = str(backfill.get("db_savepath") or "").strip()
                old_sp = str(task_data.get("savepath") or "").strip()
                if db_sp and db_sp != old_sp:
                    task_data["savepath"] = db_sp
                    try:
                        task.savepath = db_sp
                    except Exception as exc:
                        logger.debug("sync task.savepath skipped: %s", exc)
                    log.line(f"OK: 跨盘自动重锚保存路径 {old_sp} -> {db_sp}")
                db_extra_json = backfill.get("db_extra_json")
                if isinstance(db_extra_json, str) and db_extra_json.strip():
                    try:
                        task.extra_json = db_extra_json
                        parsed_ex = json.loads(db_extra_json)
                        if isinstance(parsed_ex, dict):
                            merged_extra = dict(task_data.get("extra") or {})
                            merged_extra.update(parsed_ex)
                            task_data["extra"] = merged_extra
                            task_data.update(drama_destination_options(task_data["extra"]))
                    except Exception as exc:
                        logger.debug("sync task.extra_json skipped: %s", exc)
                log.line("OK: 自动搜源命中并回填分享链接")
                return True, None

            reason = str(backfill.get("reason") or "no_candidates").strip()
            log.line(f"提示: 暂未搜到可用分享链接（{reason}）")
        else:
            reason = "unsaved_zero_link"
            log.line("提示: 临时运行未填写分享链接")

        auto_search_enabled = bool(((task_data.get("extra") or {}).get("auto_search") or {}).get("enabled"))
        if auto_search_enabled:
            status = "skipped"
            if task_id > 0:
                message = f"暂未搜到可用分享链接（{reason}），等待下轮自动搜源"
            else:
                message = "暂未填写分享链接，请先保存任务后由后台自动搜源"
        else:
            status = "failed"
            message = "没有可用的分享链接"

        log.set_stage("end")
        log.section("程序结束")
        finished_at_local = datetime.now(timezone.utc).replace(tzinfo=None)
        duration_s = (finished_at_local - log.started_at).total_seconds()
        log.line(f"状态: {status}")
        log.line(f"运行时长: {duration_s:.2f}s")
        execution = TaskExecution(
            task_id=task_id,
            status=status,
            started_at=log.started_at,
            finished_at=finished_at_local,
            message=message,
            stage="auto_search_backfill",
            run_log=log.render(),
            adapter_snapshot=json.dumps({}, ensure_ascii=False),
            plugins_snapshot=json.dumps([], ensure_ascii=False),
        )
        if not persist_execution:
            execution.id = 0
            return False, execution
        self._persist_execution_detached(execution)
        return False, execution

    def _execute_drama_all_links(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        adapter: Any,
        log: ExecutionLog,
        persist_execution: bool,
    ) -> Tree:
        task_id = int(getattr(task, "id", 0) or 0)
        if "selected_fids" in (task_data.get("extra") or {}):
            from app.schemas.task import validate_selection
            validate_selection(task_data["extra"])
            # 单次请求不参与备链轮询、链接健康写回或待补队列。
            return self._execute_drama_task(adapter, task_data, log)
        persist_links = bool(persist_execution and task_id > 0)
        linkless = ephemeral.is_linkless_autosource(task, task_data.get("extra"))
        payload_urls = task_data.get("shareurls")
        if linkless:
            candidates = []
        elif task_id <= 0 and isinstance(payload_urls, list) and payload_urls:
            candidates = list(dict.fromkeys(str(x or "").strip() for x in payload_urls if str(x or "").strip()))
        else:
            candidates = pick_run_link_candidates(task)
        active_url = str(task_data.get("shareurl") or "").strip()
        if not candidates:
            candidates = [active_url] if active_url else []
        if not linkless and not candidates and task_id > 0 and not task_data.get("_zero_link_backfill_attempted"):
            # F-073: 零链接任务执行时先尝试即时自动搜源回填链接（兜底直调路径）
            log.set_stage("auto_search_backfill")
            log.section("零链接自动搜源")
            try:
                backfill = self._write_with_session(
                    lambda db: resolve_drama_shareurl_update(db, db.get(Task, task_id), respect_toggle=False)
                    if db.get(Task, task_id) is not None
                    else {"updated": False}
                )
                new_url = str((backfill or {}).get("new_shareurl") or "").strip()
                if new_url:
                    candidates = [new_url]
                    active_url = new_url
                    task_data["shareurl"] = new_url
                    log.line("OK: 自动搜源命中并回填分享链接")
                else:
                    log.line(f"提示: 暂未搜到可用分享链接（{backfill.get('reason') or 'no_candidates'}）")
            except Exception as exc:
                log.line(f"WARN: 自动搜源异常 err={exc}")
        if not candidates:
            if bool((task_data.get("extra") or {}).get("auto_search", {}).get("enabled")):
                raise SkipTask("暂未搜到可用分享链接，等待下轮自动搜源")
            raise bad_request("TASK_SHAREURL_INVALID", "没有可用的分享链接")

        # 跨盘备链由外层释放原账号写锁后单独试存，不能送给本盘适配器。
        drive = AdapterRegistry.detect_drive_type(active_url) if active_url else None
        if drive:
            candidates = [u for u in candidates if AdapterRegistry.detect_drive_type(u) == drive] or [active_url]
        banned = not linkless and bool(getattr(task, "shareurl_ban", None))
        if banned and len(candidates) > 1:
            candidates = [url for url in candidates if url != active_url]
        if linkless and task_data.get("_queue_only"):
            candidates = []
        total = len(candidates)
        original_startfid = str(task_data.get("startfid") or "").strip()
        if original_startfid:
            task_data["_anchor_primary"] = active_url
        task_data["_primary_landed"], task_data["_backup_landed"] = [], {}

        previously_invalid = {link["url"] for link in load_share_links(task)
                              if link["status"] == STATUS_INVALID} if task_id > 0 and not linkless else set()

        trees, summaries = [], []
        transfer_total = 0
        changed_dirs: list[str] = []
        history_entries: list[Any] = []
        ok_count = 0
        last_exc: Exception | None = None
        last_stage = ""
        last_message = ""
        newly_invalid_links: list[dict[str, str]] = []
        round_saved_ep_keys: set[str] = set()
        skipped_by_slot_lock = False

        task_data["_retryable_link_failure"] = False
        for index, url in enumerate(candidates, start=1):
            task_data["shareurl"] = url
            task_data["_failover_attempted"] = index
            task_data["quality_saved_ep_keys"] = set(round_saved_ep_keys)
            is_active_link = bool(active_url) and url == active_url
            task_data["startfid"] = original_startfid if is_active_link else ""
            if total > 1:
                log.set_stage("execute_drama")
                log.section(f"候选链接 #{index}（共 {total} 条）")
            try:
                ran, tree = _execute_main_link_guarded(self, task=task, task_data=task_data, adapter=adapter, log=log, persist_links=persist_links, task_id=task_id, url=url)
                if not ran or tree is None:
                    skipped_by_slot_lock = True
                    continue
                if banned and not is_active_link and not getattr(tree, "_transfer_count", 0):
                    raise RuntimeError("备用分享没有新增转存，无法确认落地")
            except SkipTask:
                raise
            except Exception as exc:
                stage = log.stage or "unknown"
                message = str(exc).strip() or type(exc).__name__
                if linkless:
                    message = ephemeral.safe_log(message)
                last_exc, last_stage, last_message = exc, stage, message
                invalid = stage in SHARE_LINK_STAGES and is_invalid_share(message)
                if not invalid:
                    task_data["_retryable_link_failure"] = True
                if stage in SHARE_LINK_STAGES and persist_links and not linkless:
                    reason = f"阶段={stage}：{message}"
                    try:
                        self._write_with_session(lambda db: _record_link_failure(db, task_id, url, reason, invalid))
                    except Exception:
                        logger.warning("记录分享链接状态失败 task_id=%s link=%s", task_id, index)
                    if invalid and url not in previously_invalid:
                        newly_invalid_links.append({"url": url, "reason": reason})
                log.line(f"FAIL: 阶段={stage} {message}")
                if index < total:
                    log.line("继续处理下一条链接")
                continue

            ok_count += 1
            ephemeral.annotate(task_data, tree, url)
            trees.append(tree)
            if isinstance(getattr(tree, "_quality_state", None), dict):
                task_data["quality_state"] = getattr(tree, "_quality_state")
            for epk in (getattr(tree, "_quality_saved_ep_keys", None) or ()):
                epk_str = str(epk or "").strip()
                if epk_str:
                    round_saved_ep_keys.add(epk_str)
            count = int(getattr(tree, "_transfer_count", 0) or 0)
            transfer_total += count
            for item in (getattr(tree, "_changed_relative_dirs", None) or []):
                if item not in changed_dirs:
                    changed_dirs.append(item)
            raw_entries = getattr(tree, "_transferred_history_entries", None)
            if isinstance(raw_entries, list):
                history_entries.extend(raw_entries)
                if is_active_link and count > 0:
                    task_data["_primary_landed"].extend(raw_entries)
                elif count > 0:
                    task_data["_backup_landed"][url] = raw_entries
            if total > 1:
                log.line(f"OK: 本链接新增 {count} 个文件")
                summaries.append(f"【链接 {index}/{total}】\n{tree}")
            if persist_links and not linkless and (is_active_link or not banned):
                try:
                    anchor = task_data.get("_prior_anchor") if is_active_link else None
                    self._write_with_session(lambda db: _record_link_success(db, task_id, url, anchor))
                except Exception:
                    logger.warning("标记可用链接状态失败 task_id=%s link=%s", task_id, index)

        ctx = dict(trees=trees, summaries=summaries, transfer_total=transfer_total, changed_dirs=changed_dirs,
                   history_entries=history_entries, ok_count=ok_count, last_exc=last_exc, last_stage=last_stage,
                   last_message=last_message, newly_invalid_links=newly_invalid_links,
                   round_saved_ep_keys=round_saved_ep_keys, skipped_by_slot_lock=skipped_by_slot_lock)
        self._consume_pending_episode_share_queue(task=task, task_id=task_id, task_data=task_data,
                                                 adapter=adapter, log=log, persist_links=persist_links, ctx=ctx)
        return self._merge_drama_link_trees(
            task=task, task_id=task_id, task_data=task_data, total=total, log=log, ctx=ctx,
        )

    def _consume_pending_episode_share_queue(
        self,
        *,
        task: Task,
        task_id: int,
        task_data: dict[str, Any],
        adapter: Any,
        log: ExecutionLog,
        persist_links: bool,
        ctx: dict[str, Any],
    ) -> None:
        trees = ctx["trees"]
        summaries = ctx["summaries"]
        changed_dirs = ctx["changed_dirs"]
        history_entries = ctx["history_entries"]
        round_saved_ep_keys = ctx["round_saved_ep_keys"]
        transfer_total = int(ctx["transfer_total"])
        ok_count = int(ctx["ok_count"])
        # v2.61.3 (WP-2.2): 消费 115 单集多链补存队列（升序有界 <=6 条/次，跳过已入库与 >7 天过期项，单条异常不死锁队列）
        extra_for_q = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
        from app.services.drama_share_repair_gates import manual_search_locked
        raw_ep_queue = None if manual_search_locked(task) else extra_for_q.get("pending_episode_share_queue")
        if isinstance(raw_ep_queue, list) and raw_ep_queue:
            linkless = ephemeral.is_linkless_autosource(task, extra_for_q)
            drive = AdapterRegistry.detect_drive_type(task_data.get("shareurl") if linkless else task.shareurl)
            deferred = []
            if linkless:
                raw_ep_queue, deferred = ephemeral.queue_partition(raw_ep_queue, drive or task_data.get("drive_type"))
            expire_cutoff = datetime.now(timezone.utc) - timedelta(days=7)
            valid_queue_items: list[dict[str, Any]] = []
            for q_it in raw_ep_queue:
                if not isinstance(q_it, dict):
                    continue
                q_url = str(q_it.get("url") or "").strip()
                if not q_url or (not linkless and AdapterRegistry.detect_drive_type(q_url) != drive):
                    continue
                if ephemeral.queue_expired(q_it, expire_cutoff):
                    continue
                try:
                    q_sn = max(1, int(q_it.get("season") or 1))
                    q_ep = max(0, int(q_it.get("episode") or 0))
                except (TypeError, ValueError):
                    q_sn, q_ep = 1, 0
                valid_queue_items.append({**q_it, "url": q_url, "season": q_sn, "episode": q_ep})

            valid_queue_items.sort(key=lambda item: (int(item["season"]), int(item["episode"])))
            remaining_queue = list(valid_queue_items)

            def _extract_known_se_pairs() -> set[tuple[int, int]]:
                pairs: set[tuple[int, int]] = set()
                for key_item in (task_data.get("library_existing_episodes") or ()):
                    if isinstance(key_item, (list, tuple)):
                        if len(key_item) >= 3 and str(key_item[0]) == "se":
                            s1, s2 = str(key_item[1]).strip(), str(key_item[2]).strip()
                            if s1.isdigit() and s2.isdigit():
                                pairs.add((int(s1), int(s2)))
                        elif len(key_item) == 2:
                            s1, s2 = str(key_item[0]).strip(), str(key_item[1]).strip()
                            if s1.isdigit() and s2.isdigit():
                                pairs.add((int(s1), int(s2)))
                for epk_s in round_saved_ep_keys:
                    m_se = re.search(r"S(\d+)E(\d+)", str(epk_s or ""), re.I)
                    if m_se:
                        pairs.add((int(m_se.group(1)), int(m_se.group(2))))
                return pairs

            def _persist_pending_queue(new_q: list[dict[str, Any]], *, new_active_url: str = "") -> None:
                new_q = [*new_q, *deferred]
                extra_for_q["pending_episode_share_queue"] = list(new_q)
                if not new_q:
                    extra_for_q.pop("pending_episode_share_queue", None)
                if not persist_links or task_id <= 0:
                    return
                try:
                    _save_pending_queue(self, task, task_id, new_q, new_active_url)
                except Exception as pq_exc:
                    logger.warning("持久化单集补存队列失败 task_id=%s err=%s", task_id, pq_exc)

            # 若过期项已被过滤，先落一次清理态
            if len(remaining_queue) != len(raw_ep_queue):
                _persist_pending_queue(remaining_queue)

            max_queue_consume = 6
            consumed_q = 0
            last_succeeded_queue_url = ""
            while remaining_queue and consumed_q < max_queue_consume:
                q_item = remaining_queue.pop(0)
                consumed_q += 1
                q_sn = int(q_item["season"])
                q_ep = int(q_item["episode"])
                q_url = str(q_item["url"])
                known_se = _extract_known_se_pairs()
                is_wash_handoff = bool(q_item.get("wash_handoff"))
                if not is_wash_handoff and q_ep <= 0:
                    log.line("SKIP: 单集补存队列条目缺少有效集号，跳过防绕过槽位锁")
                    _persist_pending_queue(remaining_queue)
                    continue
                if not is_wash_handoff and not task_data.get("allow_multi_version_coexist") and q_ep > 0 and (q_sn, q_ep) in known_se:
                    log.line(f"SKIP: 单集补存队列 S{q_sn:02d}E{q_ep:02d} 已在媒体库或本轮已存，跳过")
                    _persist_pending_queue(remaining_queue)
                    continue
                ran_q, q_tree, is_wash_handoff, ref_id = _run_pending_queue_item(
                    self, task_id=task_id, task_data=task_data, adapter=adapter, log=log,
                    persist_links=persist_links, q_item=q_item, q_sn=q_sn, q_ep=q_ep, q_url=q_url,
                    consumed_q=consumed_q, total_q=min(len(valid_queue_items), max_queue_consume),
                    round_saved_ep_keys=round_saved_ep_keys, persist_fn=_persist_pending_queue, remaining_queue=remaining_queue,
                )
                if not ran_q or q_tree is None:
                    if ref_id == "__slot_locked__":
                        ctx["skipped_by_slot_lock"] = True
                    continue

                ok_count += 1
                trees.append(q_tree)
                promote = False if is_wash_handoff or linkless else q_item.get("promote", False)
                if promote:
                    last_succeeded_queue_url = q_url
                if isinstance(getattr(q_tree, "_quality_state", None), dict):
                    task_data["quality_state"] = getattr(q_tree, "_quality_state")
                for epk in (getattr(q_tree, "_quality_saved_ep_keys", None) or ()):
                    epk_str = str(epk or "").strip()
                    if epk_str:
                        round_saved_ep_keys.add(epk_str)
                q_cnt = int(getattr(q_tree, "_transfer_count", 0) or 0)
                if q_ep > 0 and q_cnt > 0:
                    round_saved_ep_keys.add(f"S{q_sn:02d}E{q_ep:02d}")
                if is_wash_handoff:
                    _mark_wash_handoff_done(self, persist_links=persist_links, task_id=task_id, season=q_sn, episode=q_ep, handoff_id=ref_id, status="completed" if q_cnt > 0 else "skipped", detail=f"独立洗版队列执行完成（新增 {q_cnt} 个文件）")
                else:
                    _finish_gap_fill_slot(self, persist_links=persist_links, task_id=task_id, season=q_sn, episode=q_ep, dispatch_id=ref_id, outcome="transferred" if q_cnt > 0 else "skipped")
                transfer_total += q_cnt
                for item_dir in (getattr(q_tree, "_changed_relative_dirs", None) or []):
                    if item_dir not in changed_dirs:
                        changed_dirs.append(item_dir)
                q_hist = getattr(q_tree, "_transferred_history_entries", None)
                if isinstance(q_hist, list):
                    history_entries.extend(q_hist)
                summaries.append(f"【队列 S{q_sn:02d}E{q_ep:02d}】\n{q_tree}")
                log.line(f"OK: 单集队列 S{q_sn:02d}E{q_ep:02d} 完成（新增 {q_cnt} 个文件）")
                _persist_pending_queue(remaining_queue, new_active_url=q_url if promote else "")

            if last_succeeded_queue_url:
                task_data["shareurl"] = last_succeeded_queue_url
                try:
                    task.shareurl = last_succeeded_queue_url
                except Exception as set_exc:
                    logger.debug("sync in-memory task.shareurl skipped: %s", set_exc)

        ctx["transfer_total"] = transfer_total
        ctx["ok_count"] = ok_count

    def _merge_drama_link_trees(
        self,
        *,
        task: Task,
        task_id: int,
        task_data: dict[str, Any],
        total: int,
        log: ExecutionLog,
        ctx: dict[str, Any],
    ) -> Tree:
        trees = ctx["trees"]
        summaries = ctx["summaries"]
        transfer_total = int(ctx["transfer_total"])
        changed_dirs = ctx["changed_dirs"]
        history_entries = ctx["history_entries"]
        ok_count = int(ctx["ok_count"])
        last_exc = ctx["last_exc"]
        last_stage = str(ctx["last_stage"] or "")
        last_message = str(ctx["last_message"] or "")
        newly_invalid_links = ctx["newly_invalid_links"]
        round_saved_ep_keys = ctx["round_saved_ep_keys"]
        setattr(task, "_runtime_invalid_links", newly_invalid_links)
        record_link_counts(task, total, ok_count)

        if not trees:
            if task_data.get("_queue_only"):
                raise SkipTask("本次没有需要补存的单集")
            if last_exc is None and bool(ctx.get("skipped_by_slot_lock")):
                log.set_stage("execute_drama")
                raise SkipTask("当前单集正在由漏集补全处理，跳过并发重复转存")
            log.set_stage(last_stage or "execute_drama")
            raise last_exc if last_exc is not None else RuntimeError("没有可用的分享链接")

        if total > 1:
            log.set_stage("execute_drama")
            log.section("多链接汇总")
            log.line(f"链接数: {total}  成功: {ok_count}  失败: {total - ok_count}")
            log.line(f"本次新增文件合计: {transfer_total}")
            if last_message and ok_count < total:
                log.line(f"最后一条失败原因: 阶段={last_stage} {last_message}")

        # 以首个成功的 tree 为载体，合并全部链接的结果，
        # 使下游（插件触发、通知、lsdir 定向刷新、联动同步、转存历史）拿到的是汇总结果
        merged = trees[0]
        deferred = (not transfer_total and last_exc is None
                    and all(getattr(t, "_dest_dir_deferred", None) is True for t in trees))
        task_data["_savepath_deferred_missing"] = deferred
        setattr(merged, "_dest_dir_deferred", deferred)
        setattr(merged, "_transfer_count", transfer_total)
        setattr(merged, "_changed_relative_dirs", changed_dirs)
        if history_entries:
            setattr(merged, "_transferred_history_entries", history_entries)
        if len(summaries) > 1:
            setattr(merged, "_combined_summary", "\n\n".join(summaries))
        merged_partial_reason = next((getattr(t, "_partial_reason", None) for t in trees if getattr(t, "_partial_reason", None)), None)
        merged_partial_message = next((getattr(t, "_partial_message", None) for t in trees if getattr(t, "_partial_message", None)), None)
        merged_missing_episodes: list[str] = []
        merged_risk_count = 0
        merged_risk_names: list[str] = []
        merged_waiting_ep_keys: set[str] = set()
        merged_saved_ep_keys: set[str] = set(round_saved_ep_keys)
        merged_quality_dirty = False
        merged_quality_state = None
        merged_upgrade_count = 0
        merged_upgraded_details: list[dict[str, Any]] = []
        for t in trees:
            for ep in (getattr(t, "_missing_episodes", None) or []):
                if ep not in merged_missing_episodes:
                    merged_missing_episodes.append(ep)
            merged_risk_count += int(getattr(t, "_risk_file_count", 0) or 0)
            for rn in (getattr(t, "_risk_file_names", None) or []):
                if rn not in merged_risk_names:
                    merged_risk_names.append(rn)
            for wk in (getattr(t, "_quality_waiting_ep_keys", None) or ()):
                wk_str = str(wk or "").strip()
                if wk_str:
                    merged_waiting_ep_keys.add(wk_str)
            for sk in (getattr(t, "_quality_saved_ep_keys", None) or ()):
                sk_str = str(sk or "").strip()
                if sk_str:
                    merged_saved_ep_keys.add(sk_str)
            if bool(getattr(t, "_quality_state_dirty", False)):
                merged_quality_dirty = True
            if isinstance(getattr(t, "_quality_state", None), dict):
                merged_quality_state = getattr(t, "_quality_state")
            merged_upgrade_count += int(getattr(t, "_quality_upgrade_count", 0) or 0)
            raw_up = getattr(t, "_quality_upgraded_details", None)
            if isinstance(raw_up, list):
                merged_upgraded_details.extend(raw_up)
        effective_merged_waiting = merged_waiting_ep_keys - merged_saved_ep_keys
        merged_quality_waiting = len(effective_merged_waiting)
        if isinstance(merged_quality_state, dict) and merged_saved_ep_keys:
            from app.services.drama_quality_policy import prune_quality_state

            merged_quality_state = prune_quality_state(
                merged_quality_state,
                saved_ep_keys=merged_saved_ep_keys,
                now_utc=task_data.get("quality_now_utc"),
            )
        setattr(merged, "_partial_reason", merged_partial_reason)
        setattr(merged, "_partial_message", merged_partial_message)
        setattr(merged, "_missing_episodes", merged_missing_episodes)
        setattr(merged, "_risk_file_count", merged_risk_count)
        setattr(merged, "_risk_file_names", merged_risk_names)
        setattr(merged, "_quality_waiting_count", merged_quality_waiting)
        setattr(merged, "_quality_waiting_ep_keys", sorted(effective_merged_waiting))
        setattr(merged, "_quality_saved_ep_keys", sorted(merged_saved_ep_keys))
        setattr(merged, "_quality_state_dirty", merged_quality_dirty)
        setattr(merged, "_quality_upgrade_count", merged_upgrade_count)
        setattr(merged, "_quality_upgraded_details", merged_upgraded_details)
        if merged_quality_state is not None:
            setattr(merged, "_quality_state", merged_quality_state)
        return merged

    def _attach_link_runtime_meta(self, execution: Any, task: Any) -> None:
        """把多链接与画质等待/洗版运行明细搬到 execution，供通知层（build_task_section）读取。"""
        raw = getattr(task, "_runtime_invalid_links", None)
        setattr(execution, "_invalid_links", list(raw) if isinstance(raw, list) else [])
        setattr(execution, "_link_total", int(getattr(task, "_runtime_link_total", 0) or 0))
        setattr(execution, "_link_ok_count", int(getattr(task, "_runtime_link_ok_count", 0) or 0))
        rt_tree = getattr(task, "_runtime_tree", None)
        waiting_count = int(getattr(rt_tree, "_quality_waiting_count", 0) or 0) if rt_tree is not None else 0
        waiting_eps = list(getattr(rt_tree, "_quality_waiting_ep_keys", None) or []) if rt_tree is not None else []
        upgrade_count = int(getattr(rt_tree, "_quality_upgrade_count", 0) or 0) if rt_tree is not None else 0
        raw_upgrades = getattr(rt_tree, "_quality_upgraded_details", None) if rt_tree is not None else None
        upgraded_details = [dict(x) for x in raw_upgrades if isinstance(x, dict)] if isinstance(raw_upgrades, list) else []
        deadlines: dict[str, str] = {}
        q_state = getattr(rt_tree, "_quality_state", None) if rt_tree is not None else None
        if isinstance(q_state, dict):
            pending_map = q_state.get("pending_episodes")
            if isinstance(pending_map, dict):
                for ep_k, entry in pending_map.items():
                    if isinstance(entry, dict) and entry.get("wait_deadline"):
                        deadlines[str(ep_k)] = str(entry.get("wait_deadline"))
        setattr(execution, "_quality_waiting_count", waiting_count)
        setattr(execution, "_quality_waiting_ep_keys", waiting_eps)
        setattr(execution, "_quality_upgrade_count", upgrade_count)
        setattr(execution, "_quality_upgraded_details", upgraded_details)
        setattr(execution, "_quality_pending_deadlines", deadlines)
