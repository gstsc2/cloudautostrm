"""追剧多链接状态记录、待补队列持久化、漏集槽位锁守卫与单集队列消费辅助函数。"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy.orm.attributes import set_committed_value
from treelib import Tree

from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drama_executor import SkipTask
from app.extensions.runtime.execution_log import ExecutionLog
from app.models.task import Task
from app.services import drama_autosource_ephemeral as ephemeral
from app.services.drama_cross_drive import json_object
from app.services.drama_link_stability import (
    record_link_bound, record_link_confirmed_invalid, record_link_preview_success,
)
from app.services.drama_share_expiry import is_invalid_share
from app.services.invalid_share_links import upsert_invalid_share_link
from app.services.task_share_links import (
    STATUS_INVALID, STATUS_OK, STATUS_UNKNOWN,
    mark_link_status,
)

SHARE_LINK_STAGES = {"share_parse", "get_stoken", "fetch_share_items"}
logger = logging.getLogger(__name__)

_URL_EXPLICIT_SE_RE = re.compile(r"(?<![A-Za-z0-9])S0*(\d{1,2})E0*(\d{1,4})(?![A-Za-z0-9])", re.I)
_URL_EXPLICIT_EP_RE = re.compile(r"(?:^|[/_\-.])e0*(\d{1,4})(?:$|[/_\-.?#])", re.I)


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
