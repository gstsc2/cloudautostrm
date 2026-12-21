"""v3.3.1 WP-D (INV-55): 追剧 115 磁力/RSS 离线兜底引擎（在途上限=1、画质门控、受监控目录解析与 BTIH 归一化）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services import offline_downloads, operation_logs
from app.services.drama_gap_delivery import (
    GapDeliveryDispatcher, GapDeliveryRequest, blocked_slots, delivery_eligibility, excluded_delivery_text,
)
from app.services.drama_quality_policy import (
    QUALITY_LABEL_TO_RANK,
    normalize_quality_state,
    parse_media_quality,
    prune_quality_state,
    resolve_effective_quality_policy,
)
from app.services.media_parser import parse_media_path
from app.services.resource_share_identity import extract_explicit_seasons_from_texts
from app.services.system_settings import get_drama_quality_policy

logger = logging.getLogger(__name__)

MAX_INFLIGHT_OFFLINE_PER_DRAMA = 1
_INFLIGHT_STATUSES = frozenset({"pending", "downloading", "submitted", "running", "pending_verify"})
_EP_SEASON_RE = re.compile(r"S(\d{1,2})E(\d{1,4})", re.I)


def _load_extra(task: Any) -> dict[str, Any]:
    raw = getattr(task, "extra_json", None)
    if not raw:
        return {}
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
        return dict(obj) if isinstance(obj, dict) else {}
    except (TypeError, ValueError) as exc:
        logger.debug("drama_magnet_fallback parse extra_json skipped: %s", exc)
        return {}


def _save_extra(task: Any, extra: dict[str, Any]) -> None:
    task.extra_json = json.dumps(extra, ensure_ascii=False)


def _resolve_115_offline_account(db: Session, task: Any, extra: dict[str, Any]) -> DriveAccount | None:
    """解析用于磁力离线兜底的已启用 115 账号（排除 sub_player 只读子号，优先任务绑定/偏好账号，否则按全局 priority 取首位 115）。"""
    from app.services.drama_source_reputation import is_sub_player_account

    raw_accounts = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == "115")
            .order_by(
                DriveAccount.priority.asc(),
                DriveAccount.is_default.desc(),
                DriveAccount.id.asc(),
            )
        )
        .scalars()
        .all()
    )
    accounts = [a for a in raw_accounts if not is_sub_player_account(a)]
    if not accounts:
        return None
    by_name = {str(a.name or "").strip(): a for a in accounts}
    task_acc = str(getattr(task, "account_name", "") or "").strip()
    if task_acc and task_acc in by_name:
        return by_name[task_acc]
    pref_accs = extra.get("preferred_accounts") if isinstance(extra.get("preferred_accounts"), list) else []
    for pname in pref_accs:
        clean = str(pname or "").strip()
        if clean in by_name:
            return by_name[clean]
    return accounts[0]


def resolve_monitored_offline_save_dir(db: Session, account: DriveAccount) -> str | None:
    """v3.5.0 止血：彻底删除 life_event 兜底、default_transfer_dir 绕过与硬猜 /云下载。

    仅接受：① 启用中的 `recent_poll` 监控源目录；② 账号显式配置的专用离线目录（offline_dir / default_offline_dir）。
    两者均不存在时返回 None，由调用方明确失败停止。
    """
    acc_name = str(getattr(account, "name", "") or "").strip()
    sources = (
        db.execute(
            select(MonitorSource)
            .where(
                MonitorSource.enabled.is_(True),
                MonitorSource.source_type == "account",
                MonitorSource.account_name == acc_name,
            )
            .order_by(MonitorSource.id.asc())
        )
        .scalars()
        .all()
    )
    for src in sources:
        mode = str(getattr(src, "monitor_mode", "") or "").strip().lower()
        dpath = str(getattr(src, "dir_path", "") or "").strip()
        if mode == "recent_poll" and dpath and dpath != "/":
            return dpath

    raw_cfg = getattr(account, "config_json", None)
    if raw_cfg:
        try:
            cfg = json.loads(raw_cfg) if isinstance(raw_cfg, str) else raw_cfg
            if isinstance(cfg, dict):
                for key in ("offline_dir", "default_offline_dir"):
                    val = str(cfg.get(key) or "").strip()
                    if val and val != "/":
                        return val
        except (TypeError, ValueError):
            logger.debug("parse account config_json for offline_dir skipped acc=%s", acc_name)
    return None


def _collect_linked_offline_tasks(db: Session, drama_task_id: int) -> tuple[int, set[str], set[str]]:
    """统计归属该追剧任务的在途未完成离线数、有效（非 failed）BTIH 与已失败 BTIH 集合。"""
    target_id = int(drama_task_id)
    # SQL 层先做安全宽预筛（兼容多空格/换行/字符串值），再在 Python 侧精确 JSON 复核，消除大库全表逐行解 JSON
    rows = (
        db.execute(
            select(Task)
            .where(
                Task.task_type == "offline",
                Task.extra_json.is_not(None),
                Task.extra_json.like(f'%"parent_drama_task_id"%{target_id}%', escape="\\"),
            )
            .order_by(Task.id.desc())
        )
        .scalars()
        .all()
    )
    inflight_count = 0
    active_hashes: set[str] = set()
    failed_hashes: set[str] = set()
    for row in rows:
        ex = _load_extra(row)
        parent_id = ex.get("parent_drama_task_id")
        try:
            if parent_id is None or int(parent_id) != int(drama_task_id):
                continue
        except (TypeError, ValueError) as exc:
            logger.debug("drama_magnet_fallback invalid parent_drama_task_id=%r: %s", parent_id, exc)
            continue
        st = offline_downloads.get_offline_state(row)
        status = str(st.get("status") or "pending").strip().lower()
        if status in _INFLIGHT_STATUSES:
            inflight_count += 1
        ih = offline_downloads.extract_info_hash(str(getattr(row, "shareurl", "") or ""))
        if not ih:
            ih = str(st.get("info_hash") or "").strip().lower()
        if not ih:
            continue
        if status == "failed":
            failed_hashes.add(ih)
        else:
            active_hashes.add(ih)
    return inflight_count, active_hashes, failed_hashes


def _extract_candidate_progress(title: str) -> tuple[int | None, int | None, int | None]:
    parsed = parse_media_path(str(title or ""), treat_as_path=False)
    sn = int(parsed.season) if parsed.season is not None else None
    ep = int(parsed.ep_end or parsed.ep_start) if (parsed.ep_end or parsed.ep_start) is not None else None
    if sn is None or ep is None:
        m = _EP_SEASON_RE.search(str(title or ""))
        if m:
            sn = sn if sn is not None else int(m.group(1))
            ep = ep if ep is not None else int(m.group(2))
    return sn, int(parsed.ep_start) if parsed.ep_start else ep, ep


def _resolve_target_quality_rank(raw_target_quality: Any) -> int:
    norm_q = str(raw_target_quality or "4k").strip().lower() or "4k"
    if norm_q not in QUALITY_LABEL_TO_RANK:
        logger.warning(
            "drama_magnet_fallback unknown target_quality=%r, falling back to 4k rank",
            raw_target_quality,
        )
    return QUALITY_LABEL_TO_RANK.get(norm_q, 4)


def _passes_magnet_quality_and_progress(
    *,
    title: str,
    size_bytes: int | None,
    eff_qp: Any,
    q_state: dict[str, Any],
    current_season: int | None,
    current_episode: int | None,
    missing_se: set[tuple[int, int]] | None = None,
    media_type: str,
    quality_recheck: bool,
) -> tuple[bool, str]:
    info = parse_media_quality(title, file_size=size_bytes)
    if eff_qp.enabled:
        if eff_qp.block_cam_ts and info.is_cam_ts:
            return False, "cam_blocked"
        if str(getattr(eff_qp, "hdr_preference", "") or "").lower() in ("sdr_only", "no_dv", "exclude_dv") and info.is_dv_only:
            return False, "dv_excluded"
        max_gb = float(getattr(eff_qp, "max_file_size_gb", 0) or 0)
        if max_gb > 0 and size_bytes and size_bytes > int(max_gb * (1024**3)):
            return False, "oversize"
        pending_eps = q_state.get("pending_episodes") or {}
        if pending_eps:
            target_rank = _resolve_target_quality_rank(eff_qp.target_quality)
            if info.rank < target_rank:
                return False, "waiting_quality_not_met"

    if media_type != "movie":
        cand_sn, start, cand_ep = _extract_candidate_progress(title)
        if excluded_delivery_text(title) or cand_sn == 0 or not cand_ep:
            return False, "reject_variety_or_non_main"
        if current_episode is not None and cand_ep is not None:
            cur_sn = int(current_season) if current_season is not None else 1
            eff_sn = int(cand_sn) if cand_sn is not None else cur_sn
            if missing_se and start and any(sn == eff_sn and start <= ep <= cand_ep for sn, ep in missing_se):
                return True, "ok"
            if (eff_sn, cand_ep) <= (cur_sn, int(current_episode)):
                if not quality_recheck:
                    return False, "episode_not_higher"
                target_rank = _resolve_target_quality_rank(eff_qp.target_quality)
                if not eff_qp.enabled or info.rank < target_rank:
                    return False, "upgrade_quality_not_higher"
    return True, "ok"


def _is_submit_timeout(exc: Exception | None = None, res: dict[str, Any] | None = None) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc or (res or {}).get("error") or (res or {}).get("message") or "").lower()
    return any(tok in msg for tok in ("timeout", "timed out", "超时", "readtimeout", "deadline"))


def _reconcile_pending_magnet_receipts(
    db: Session,
    task: Task,
    extra: dict[str, Any],
    *,
    reconcile_fn: Any = None,
) -> dict[str, Any] | None:
    """提交超时挂起待核对时先查回执，严禁重复下单。"""
    pending = extra.get("pending_magnet_receipts")
    if not isinstance(pending, dict) or not pending:
        return None
    for info_hash, entry in list(pending.items()):
        if not isinstance(entry, dict):
            continue
        if callable(reconcile_fn):
            rec = reconcile_fn(info_hash, entry) or {}
            state = str(rec.get("state") or "").strip().lower()
            if state == "received":
                pending.pop(info_hash, None)
                recorded = list(dict.fromkeys([*(extra.get("submitted_magnet_hashes") or []), info_hash]))[-100:]
                extra["submitted_magnet_hashes"] = recorded
                if not pending:
                    extra.pop("pending_magnet_receipts", None)
                _save_extra(task, extra)
                off_id = entry.get("offline_task_id")
                off_row = db.get(Task, int(off_id)) if off_id else None
                if off_row is not None:
                    off_ex = _load_extra(off_row)
                    off_st = dict(off_ex.get("offline_state") or {})
                    off_st["status"] = "submitted"
                    off_ex["offline_state"] = off_st
                    _save_extra(off_row, off_ex)
                db.flush()
                return {
                    "submitted": True,
                    "reconciled": True,
                    "reason": "magnet_offline_reconciled",
                    "offline_task_id": int(off_id or 0),
                    "info_hash": info_hash,
                }
            if state == "confirmed_absent":
                pending.pop(info_hash, None)
                if not pending:
                    extra.pop("pending_magnet_receipts", None)
                _save_extra(task, extra)
                db.flush()
                continue
        return {
            "submitted": False,
            "pending_verify": True,
            "reason": "offline_receipt_pending_verify",
            "info_hash": info_hash,
            "offline_task_id": int(entry.get("offline_task_id") or 0),
            "message": "上次磁力离线提交回执超时，正等待网盘回执核对，已阻止重复下单",
        }
    return None


def _candidate_rejection(cand, title, url, media_type, target_season) -> str:
    from app.services import drama_gap_fill_policy as policy

    # 不能仅看展示标题。磁力 dn、文件和附带说明可能揭示分段、衍生内容或混季。
    names = [title, *(cand.get(k) for k in ("content", "title", "name", "share_title", "file_name", "parent_dir"))]
    names.extend(value for key, value in parse_qsl(urlsplit(url).query) if key.lower() == "dn")
    for field in ("root_dir_names", "files"):
        items = cand.get(field)
        if isinstance(items, (tuple, list)):
            names.extend((f.get("file_name") or f.get("name")) if isinstance(f, dict) else f for f in items)
        elif isinstance(items, str):
            names.append(items)
    names = [str(n) for n in names if n]
    details = {"genres": cand.get("genres") or cand.get("tmdb_genres"), "type": cand.get("tmdb_type")}
    if (policy._is_variety_tmdb_or_name(None, cand, details) or any(map(excluded_delivery_text, names))
            or cand.get("period") or cand.get("part") or cand.get("content_variant") not in (None, "", "main")):
        return "reject_variety_or_non_main"
    if media_type == "movie":
        return ""
    seasons = extract_explicit_seasons_from_texts(names)
    if cand.get("season") is not None:
        reported = policy._positive_int(cand["season"])
        if reported is None:
            return "reject_ambiguous_season"
        seasons.add(reported)
    sn, _, ep = _extract_candidate_progress(title)
    if sn is not None:
        seasons.add(sn)
    if not ep or len(seasons) != 1 or 0 in seasons:
        return "reject_ambiguous_season"
    if target_season is not None and target_season not in seasons:
        return "reject_season_mismatch"
    return ""


def _select_qualified_magnet_candidate(
    magnet_candidates: list[dict[str, Any]],
    *,
    known_hashes: set[str],
    target_season: int | None,
    eff_qp: Any,
    q_state: dict[str, Any],
    current_season: int | None,
    current_episode: int | None,
    missing_se: set[tuple[int, int]] | None,
    media_type: str,
    quality_recheck: bool,
) -> tuple[dict[str, Any] | None, str, list[str]]:
    rejected_reasons: list[str] = []
    for cand in magnet_candidates:
        url = str(cand.get("shareurl") or "").strip()
        if not url.lower().startswith("magnet:?"):
            continue
        btih = offline_downloads.extract_info_hash(url)
        if not btih:
            rejected_reasons.append("missing_btih")
            continue
        if btih in known_hashes:
            rejected_reasons.append("duplicate_btih")
            continue
        title = str(cand.get("taskname") or cand.get("title") or cand.get("content") or "").strip()
        rejection = _candidate_rejection(cand, title, url, media_type, target_season)
        if rejection:
            rejected_reasons.append(rejection)
            continue
        size_raw = cand.get("size")
        size_bytes = int(size_raw) if isinstance(size_raw, (int, float)) and not isinstance(size_raw, bool) and size_raw > 0 else None
        passed, rej_reason = _passes_magnet_quality_and_progress(
            title=title, size_bytes=size_bytes, eff_qp=eff_qp, q_state=q_state,
            current_season=current_season, current_episode=current_episode,
            missing_se=missing_se, media_type=media_type, quality_recheck=quality_recheck,
        )
        if not passed:
            rejected_reasons.append(rej_reason)
            continue
        return cand, btih, rejected_reasons
    return None, "", rejected_reasons


def _persist_timeout_pending_receipt(
    db: Session,
    task: Task,
    off_task: Task,
    extra: dict[str, Any],
    *,
    selected_hash: str,
    save_dir: str,
    eff_now: datetime,
    reconcile_fn: Any,
) -> dict[str, Any]:
    off_ex = _load_extra(off_task)
    off_ex["offline_state"] = {"status": "pending_verify", "info_hash": selected_hash, "percent": 0.0}
    _save_extra(off_task, off_ex)
    pending_map = dict(extra.get("pending_magnet_receipts") or {}) if isinstance(extra.get("pending_magnet_receipts"), dict) else {}
    pending_map[selected_hash] = {
        "offline_task_id": int(off_task.id),
        "savepath": save_dir,
        "status": "receipt_timeout",
        "at": eff_now.isoformat().replace("+00:00", "Z"),
    }
    extra["pending_magnet_receipts"] = pending_map
    _save_extra(task, extra)
    db.flush()
    rec_now = _reconcile_pending_magnet_receipts(db, task, extra, reconcile_fn=reconcile_fn)
    return rec_now or {
        "submitted": False,
        "pending_verify": True,
        "reason": "offline_receipt_pending_verify",
        "offline_task_id": int(off_task.id),
        "info_hash": selected_hash,
    }


def _build_default_115_reconcile_fn(account: DriveAccount | None):
    """构建真实 115 离线任务列表只读对账器，彻底消除 reconcile_fn=None 导致的永久死锁。"""
    if account is None:
        return None

    def _reconcile(info_hash: str, _entry: dict[str, Any]) -> dict[str, Any]:
        target_hash = str(info_hash or "").strip().lower()
        if not target_hash:
            return {"state": "unknown"}
        try:
            adapter = offline_downloads.build_offline_adapter(account)
            if not hasattr(adapter, "list_offline"):
                return {"state": "unknown"}
            items = adapter.list_offline()
            if not isinstance(items, list):
                return {"state": "unknown"}
            for item in items:
                if not isinstance(item, dict):
                    continue
                tid = str(item.get("task_id") or item.get("info_hash") or "").strip().lower()
                item_url_hash = offline_downloads.extract_info_hash(str(item.get("url") or ""))
                if tid == target_hash or (item_url_hash and item_url_hash == target_hash):
                    return {"state": "received", "remote_state": str(item.get("state") or "")}
            return {"state": "confirmed_absent"}
        except Exception as exc:
            logger.debug("drama_magnet_fallback 115 reconcile skipped acc=%s err=%s", getattr(account, "name", ""), exc)
            return {"state": "unknown"}

    return _reconcile


def try_submit_drama_magnet_fallback(
    db: Session,
    task: Task,
    *,
    magnet_candidates: list[dict[str, Any]],
    current_season: int | None = None,
    current_episode: int | None = None,
    missing_se: set[tuple[int, int]] | None = None,
    quality_recheck: bool = False,
    tmdb_genres: Any = None,
    tmdb_details: dict | None = None,
    target_season: int | None = None,
    trigger: str = "drama_auto_search",
    now_utc: datetime | None = None,
    reconcile_fn: Any = None,
) -> dict[str, Any]:
    """当分享链搜源未命中可用候选且任务启用 magnet_fallback_enabled 时，走 115 磁力离线兜底闭环。"""
    extra = _load_extra(task)
    if extra.get("magnet_fallback_enabled") is not True:
        return {"submitted": False, "reason": "magnet_fallback_disabled"}
    if blocked_slots(extra, missing_se or ()):
        return {"submitted": False, "reason": "blocked_slots"}
    if not magnet_candidates:
        return {"submitted": False, "reason": "no_magnet_candidates"}
    if not tmdb_details and db is not None:
        from app.services.drama_gap_fill_policy import _load_tmdb_details_for_task
        tmdb_details = _load_tmdb_details_for_task(db, task)
    details = dict(tmdb_details or {})
    if tmdb_genres and not details.get("genres"):
        details["genres"] = tmdb_genres
    target_season, reason = delivery_eligibility(task, tmdb_details=details, target_season=target_season, missing_slots=missing_se)
    if reason:
        return {"submitted": False, "reason": reason}
    if target_season is None:
        target_season = current_season
    acc_115 = _resolve_115_offline_account(db, task, extra)
    eff_reconcile_fn = reconcile_fn if callable(reconcile_fn) else _build_default_115_reconcile_fn(acc_115)

    # v3.5.0 止血：存在上次提交超时待核对单据时先查回执，严禁重复下单
    reconciled_res = _reconcile_pending_magnet_receipts(db, task, extra, reconcile_fn=eff_reconcile_fn)
    if reconciled_res is not None:
        return reconciled_res

    if acc_115 is None:
        return {"submitted": False, "reason": "no_enabled_115_account"}

    save_dir = resolve_monitored_offline_save_dir(db, acc_115)
    if not save_dir:
        return {
            "submitted": False,
            "reason": "no_verifiable_offline_dir",
            "message": "未配置 recent_poll 监控目录或可验证离线保存目录，已停止磁力兜底",
        }

    drama_task_id = int(getattr(task, "id", 0) or 0)
    inflight_count, active_hashes, failed_hashes = _collect_linked_offline_tasks(db, drama_task_id)
    if inflight_count >= MAX_INFLIGHT_OFFLINE_PER_DRAMA:
        return {"submitted": False, "reason": "inflight_limit_reached", "inflight_count": inflight_count}

    eff_now = now_utc or datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    eff_qp = resolve_effective_quality_policy(get_drama_quality_policy(db), task_or_data=task, tmdb_genres=details.get("genres"))
    q_state = prune_quality_state(normalize_quality_state(extra.get("quality_state")), now_utc=eff_now)
    media_type = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower() or "tv"

    prior_hashes = {
        str(h or "").strip().lower()
        for h in (extra.get("submitted_magnet_hashes") if isinstance(extra.get("submitted_magnet_hashes"), list) else [])
        if str(h or "").strip()
    }
    known_hashes = (prior_hashes - failed_hashes) | active_hashes
    selected, selected_hash, rejected_reasons = _select_qualified_magnet_candidate(
        magnet_candidates,
        known_hashes=known_hashes,
        target_season=target_season,
        eff_qp=eff_qp,
        q_state=q_state,
        current_season=current_season,
        current_episode=current_episode,
        missing_se=missing_se,
        media_type=media_type,
        quality_recheck=quality_recheck,
    )
    if selected is None:
        return {
            "submitted": False,
            "reason": rejected_reasons[0] if rejected_reasons else "no_qualified_magnet",
            "rejected_reasons": rejected_reasons[:10],
        }

    magnet_url = str(selected.get("shareurl") or "").strip()
    cand_title = str(selected.get("taskname") or getattr(task, "taskname", "") or "磁力离线任务").strip()[:160]
    offline_extra = {
        "parent_drama_task_id": drama_task_id,
        "parent_drama_task_uid": str(getattr(task, "task_uid", "") or ""),
        "source": str(selected.get("source") or ""),
        "ad_filter_enabled": True,
        "offline_state": {"status": "pending", "info_hash": selected_hash, "percent": 0.0},
    }
    off_task = Task(
        task_uid=uuid.uuid4().hex,
        task_type="offline",
        taskname=f"[磁力兜底] {cand_title}"[:200],
        shareurl=magnet_url,
        savepath=save_dir,
        account_name=acc_115.name,
        enabled=True,
        tmdb_id=getattr(task, "tmdb_id", None),
        tmdb_media_type=getattr(task, "tmdb_media_type", None),
        extra_json=json.dumps(offline_extra, ensure_ascii=False),
    )
    db.add(off_task)
    db.flush()

    submit_exc: Exception | None = None
    submit_res: dict[str, Any] = {}
    try:
        submit_res = offline_downloads.submit_offline_task(db, off_task, trigger=trigger) or {}
    except Exception as exc:
        submit_exc = exc

    if _is_submit_timeout(submit_exc, submit_res):
        return _persist_timeout_pending_receipt(
            db, task, off_task, extra,
            selected_hash=selected_hash, save_dir=save_dir, eff_now=eff_now, reconcile_fn=eff_reconcile_fn,
        )

    if submit_exc is not None:
        submit_res = {"ok": False, "error": str(submit_exc)}

    submitted = bool(submit_res.get("ok"))
    operation_logs.write_operation_log(
        db, module="drama_magnet_fallback", action="submit", trigger=trigger,
        target_type="task", target_id=str(drama_task_id), target_name=task.taskname,
        status="success" if submitted else "failed",
        summary="已提交到 115 网盘离线下载" if submitted else "未能提交到 115 网盘离线下载，请检查账号和保存目录",
        detail={"offline_task_id": off_task.id, "submitted": submitted},
    )
    if submitted:
        recorded = list(
            dict.fromkeys([
                *[str(h or "").strip().lower() for h in (extra.get("submitted_magnet_hashes") or []) if str(h or "").strip()],
                selected_hash,
            ])
        )[-100:]
        extra["submitted_magnet_hashes"] = recorded
        _save_extra(task, extra)
        db.flush()
        return {
            "submitted": True,
            "reason": "magnet_offline_submitted",
            "offline_task_id": int(off_task.id),
            "account_name": acc_115.name,
            "savepath": save_dir,
            "info_hash": selected_hash,
            "title": cand_title,
        }

    return {
        "submitted": False,
        "reason": "offline_submit_failed",
        "offline_task_id": int(off_task.id),
        "error": str(submit_res.get("error") or ""),
    }


def try_autoupdate_magnet_fallback_response(
    db: Session,
    task: Task,
    *,
    enabled: bool,
    magnet_suggestions: list[dict[str, Any]],
    target_season: int | None = None,
    current_season: int | None,
    current_episode: int | None,
    missing_se: set[tuple[int, int]] | None = None,
    quality_recheck: bool,
    tmdb_detail: Any,
    trigger: str,
) -> dict[str, Any] | None:
    if not enabled or not magnet_suggestions:
        return None
    genres = tmdb_detail.get("genres") if isinstance(tmdb_detail, dict) else None
    request = GapDeliveryRequest(task, frozenset(missing_se or ()), target_season, ("offline_115",), tmdb_detail)

    def submit(req):
        return try_submit_drama_magnet_fallback(
            db, req.task, magnet_candidates=magnet_suggestions,
            current_season=current_season, current_episode=current_episode, missing_se=missing_se,
            quality_recheck=quality_recheck, tmdb_genres=genres, tmdb_details=req.tmdb_details,
            target_season=req.target_season, trigger=trigger,
        )

    mf_res = GapDeliveryDispatcher(offline_115=submit).dispatch(request)
    if not mf_res:
        return None
    if mf_res.get("submitted"):
        return {
            "checked": True,
            "updated": False,
            "magnet_fallback_submitted": True,
            "reason": str(mf_res.get("reason") or "magnet_offline_submitted"),
            "magnet_fallback": mf_res,
            "db_changed": True,
        }
    if mf_res.get("pending_verify"):
        return {
            "checked": True,
            "updated": False,
            "magnet_fallback_submitted": False,
            "pending_verify": True,
            "reason": str(mf_res.get("reason") or "offline_receipt_pending_verify"),
            "magnet_fallback": mf_res,
            "db_changed": True,
        }
    return None
