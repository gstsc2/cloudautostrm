"""One automatic drama run. Only progress, cooldown and short-lived hints survive it."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import re
import threading
import time

from sqlalchemy import select

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.task import Task
from app.services.drama_candidate_log import safe_log
from app.services.drama_content_guard import preview_max_episode, work_year
from app.services.drama_cross_drive import json_object, matching_account
from app.services.drama_run_policy import AutoSourceDramaRunner, drama_runner, pending_trial
from app.services.drama_share_expiry import (
    is_invalid_share, rewrite_share_subdir_url_preserving_code, share_stability, suggestion_with_code,
)
from app.services.invalid_share_links import canonical_share_key, list_invalid_shareurls, upsert_invalid_share_link

logger = logging.getLogger(__name__)
_INITIAL = ContextVar("drama_initial_candidates", default=None)
_RUNTIME = ContextVar("drama_runtime_source", default=None)
TTL = timedelta(days=7)


def is_linkless_autosource(task, extra=None):
    if extra is None:
        extra = json_object(getattr(task, "extra_json", None))
    cfg = extra.get("auto_search")
    # Legacy enabled-only tasks persist their first link and repair it thereafter.
    # Existing linkless runs retain their hints and cooldown even without the newer mode flags.
    if (isinstance(cfg, dict) and "keep_manual" not in cfg and "dynamic_search_each_run" not in extra
            and (str(getattr(task, "shareurl", "") or "").strip() or not isinstance(extra.get("auto_source_state"), dict))):
        return False
    return (getattr(task, "task_type", "drama") == "drama"
            and isinstance(drama_runner(extra), AutoSourceDramaRunner)
            and not (isinstance(cfg, dict) and cfg.get("keep_manual")))


def schedule_config(task):
    """The batch reader loads only id and extra_json when selecting a page of tasks."""
    extra = json_object(task.extra_json)
    cfg = extra.get("auto_search")
    cfg = cfg if isinstance(cfg, dict) else {}
    if extra.get("dynamic_search_each_run") and "selected_fids" not in extra and not cfg.get("keep_manual"):
        return dict(cfg, enabled=True)
    return cfg


def _state(extra):
    value = extra.get("auto_source_state")
    return dict(value) if isinstance(value, dict) else {}


def _now(now=None):
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _recent(stamp, now):
    from app.services.drama_share_queue_policy import parse_iso_utc

    dt = parse_iso_utc(stamp)
    return dt is not None and timedelta() <= now - dt < TTL


def gate(db, task, now, *, quality=False, manual=False):
    from app.services import drama_share_autoupdate as auto
    from app.services.system_settings import get_drama_quality_policy

    extra = auto._task_extra(task)
    cfg = dict(auto.get_auto_search_config(task))
    last = _state(extra).get("last_search_at")
    if last:
        cfg["last_auto_search_at"] = last
    if not manual and auto._is_in_auto_search_cooldown(cfg, now_utc=now)[0]:
        return "cooldown", False, False
    quality = quality or bool(extra.get("manual_full_upgrade")) or auto._task_needs_quality_recheck(
        db, task, global_policy=get_drama_quality_policy(db), now_utc=now,
    )[0]
    trigger = str(cfg.get("trigger") or "both").strip().lower()
    if not manual and not quality and trigger in ("when_outdated", "both"):
        skip, reason, probe = auto._evaluate_when_outdated_gate(db, task, now_utc=now)
        return reason if skip else "", False, probe
    return "", quality, False


@dataclass(frozen=True)
class Candidate:
    url: str = field(repr=False)
    drive_type: str
    account: str
    season: int
    episode: int
    files: int
    rank: int
    gain: int

    def hint(self, now):
        return dict(url=self.url, drive_type=self.drive_type, updated_at=now.isoformat(), multi_file=True)


def _work(task):
    extra = json_object(task.extra_json)
    return (task.id, task.task_uid, task.tmdb_id, task.tmdb_media_type, task.taskname, task.account_name, task.savepath,
            extra.get("preferred_accounts"), extra.get("target_season"), extra.get("only_after_season"))


def _key(url):
    return canonical_share_key(url) or url


def source_ref(url):
    drive = AdapterRegistry.detect_drive_type(url)
    if not drive:
        return ""
    # Never include a URL component or a password in a receipt.
    return f"{drive}:{sha256(_key(url).encode()).hexdigest()[:8]}***"


def readonly_roots(db):
    """Do not let an optional local-library lookup initialize settings on a fresh install."""
    from app.models.dl302_setting import DL302Setting

    return None if db.scalar(select(DL302Setting.id).limit(1)) is not None else []


def _cached_context(db, task):
    from app.models.tmdb_media_cache import TMDBMediaCache
    from app.services import drama_share_autoupdate as auto

    if not task.tmdb_id:
        return None
    payload = db.scalar(select(TMDBMediaCache.payload_json).where(
        TMDBMediaCache.tmdb_id == task.tmdb_id, TMDBMediaCache.media_type == task.tmdb_media_type,
    ).order_by(TMDBMediaCache.updated_at.desc()).limit(1))
    detail = json_object(payload)
    names = [detail.get(k) for k in ("name", "title", "original_name", "original_title") if detail.get(k)]
    return auto._TMDBContext(names=auto._dedupe_preserve_order(names), detail=detail) if names else None


class Waterfall:
    def __init__(self, db, task, now, *, quality=False, dry=False, adapter=None):
        from app.services import drama_share_autoupdate as auto, drama_source_reputation as reputation
        from app.services.drama_quality_policy import resolve_effective_quality_policy, QUALITY_LABEL_TO_RANK
        from app.services.system_settings import get_drama_quality_policy

        self.db, self.task, self.now = db, task, now
        self.dry, self.adapter = dry, adapter
        self.extra, self.cfg = auto._task_extra(task), auto.get_auto_search_config(task)
        budget, self.fetch_timeout = auto._search_timeouts(self.extra, self.cfg)
        self.deadline_mono = time.monotonic() + budget
        self.identity = auto.repair_gates.SearchIdentityVerifier(
            db, task.tmdb_id, allow_ai=bool(self.extra.get("ai_fallback_enabled")), remaining=0 if dry else 3,
            deadline_mono=self.deadline_mono,
        )
        self.media = task.tmdb_media_type or "tv"
        context = _cached_context(db, task) if dry else auto._load_tmdb_context(db, task)
        keywords = self.extra.get("search_keywords") or self.cfg.get("search_keywords")
        names = keywords or (context.names if context else [auto._clean_search_keyword(task.taskname)])
        self.names = auto._dedupe_preserve_order([str(x).strip() for x in names if x])
        self.detail = context.detail if context else None
        self.mapper = auto.EpisodeSlotMapper(self.detail)
        self.seasons = (self.detail or {}).get("seasons") or []
        self.target = None
        if self.media != "movie":
            self.target = auto.repair_gates.resolve_effective_target_season(task, auto.extract_explicit_target_season(task))
            if self.target is None:
                self.target = auto.derive_target_season_for_task(db, task, tmdb_detail=self.detail)
        accounts, _, ordered, self.bonus = reputation.compute_effective_drive_priority_map(db, task, self.extra)
        self.drives = drama_runner(self.extra).drives(task, auto._pick_drive_type(db, task), ordered, self.cfg)
        self.drives.discard("magnet")
        self.saved = set()
        self.current = (None, None)
        if self.media != "movie":
            from app.services.drama_progress_evidence import SearchCoverage
            from app.services.library_episode_dedup import collect_library_existing_episodes

            keys = collect_library_existing_episodes(
                db, account_name=task.account_name, account_names=accounts or None, taskname=task.taskname,
                tmdb_series_title=context.names[0] if context else None, tmdb_id=task.tmdb_id, media_type=self.media,
                strm_root_dirs=readonly_roots(db), task_uid=task.task_uid, savepath=task.savepath,
            )
            self.saved = SearchCoverage(auto.existing_episode_pairs(keys))
            self.current = auto.resolve_saved_task_progress(db, task, saved_pairs=self.saved)
        self.missing = auto.policy.missing_slots(self.saved, self.extra)
        policy = resolve_effective_quality_policy(get_drama_quality_policy(db), task_or_data=task,
                                                  tmdb_genres=(self.detail or {}).get("genres"))
        self.quality = quality or bool(self.extra.get("manual_full_upgrade")) or (dry and auto._task_needs_quality_recheck(
            db, task, global_policy=get_drama_quality_policy(db), now_utc=now,
        )[0])
        self.target_rank = QUALITY_LABEL_TO_RANK.get(policy.cutoff_quality if policy.mode == "upgrade" else policy.target_quality, 4)
        self.raw_count = 0
        self.verified_current = set()
        self.tried = set()
        self.magnets = []
        self.release_reader = False
        self.dead = []
        cache = _state(self.extra).get("rejected")
        self.rejected = {k: v for k, v in cache.items() if _recent(v, now)} if isinstance(cache, dict) else {}

    def _reject_key(self, url):
        # An unnumbered first season becomes S01 once the first receipt lands.
        season = 1 if self.target is None and self.media != "movie" else self.target
        key = (self.task.tmdb_id or self.task.taskname, self.media, season, _key(url))
        return sha256(str(key).encode()).hexdigest()[:24]

    def _account(self, drive):
        if self.adapter is not None and drive == getattr(self.adapter, "DRIVE_TYPE", drive):
            return getattr(self.adapter, "account_name", None) or "override"
        return matching_account(self.db, self.task, drive, self.extra)

    def _probe(self, item, account):
        from app.services import share_preview_batch as batch

        url = item["shareurl"]
        drive = AdapterRegistry.detect_drive_type(url)
        adapter = self.adapter
        key = None
        if adapter is not None and getattr(adapter, "DRIVE_TYPE", drive) != drive:
            return None
        if adapter is None:
            scopes = {}
            batch._load_candidate_accounts_by_drive(self.db, [drive], specified_account=account, scopes=scopes)
            key = batch._preview_cache_key(url, account, drive_type=drive, scope=scopes[drive])
            manager = batch.DatabaseAccountManager(self.db, no_login=True)
            try:
                adapter = manager.manager.get_adapter(account)
            except Exception as exc:
                logger.warning("预览账号暂不可用 drive=%s error=%s", drive, type(exc).__name__)
                return None
        if adapter is None:
            return None
        if self.release_reader:
            self.db.close()
        # Use the non-collecting preview worker. No cache/invalid writes during dry runs.
        lock = threading.Lock()
        return batch._preview_one_url_task(
            timer=batch._PreviewTimer(self.deadline_mono, limit=5.0),
            drive_type=drive, url=url, candidate_names=[account], key=key, drive_sem=threading.BoundedSemaphore(),
            get_ready_adapter=lambda _: adapter, get_adapter_call_lock=lambda _: lock,
        ).item

    def _verify(self, item, preview, account):
        from app.services import drama_share_autoupdate as auto

        url = item["shareurl"]
        if not preview or not preview.ok:
            message = getattr(preview, "message", None) or ""
            if auto.preview_link_status(preview) == "invalid" and is_invalid_share(message):
                self.dead.append((url, message))
            return None
        if not auto.is_preview_usable_for_binding(preview) or share_stability(preview) < 0:
            return None
        candidate = auto._resolve_candidate(
            suggestion=item, preview=preview, fallback_season=self.current[0], tv_seasons=self.seasons,
            media_type=self.media, explicit_target_season=self.target, mapper=self.mapper,
            max_tmdb_season=auto.extract_max_tmdb_season(self.seasons), target_title=self.task.taskname,
        )
        if candidate is None:
            return None
        metrics = auto.extract_share_quality_metrics(preview, mapper=self.mapper)
        claimed = auto._resolve_title_progress(candidate.taskname, tv_seasons=self.seasons)[1]
        content, decision = self.identity.verify_candidate(
            actual_video_count=int(preview.video_count or 0),
            actual_max_episode=preview_max_episode(preview, self.target if self.target is not None else candidate.season, self.mapper),
            tmdb_names=self.names, suggestion_title=candidate.taskname, preview=preview, expected_season=self.target,
            candidate_season=candidate.season, candidate_episode=candidate.episode, media_type=self.media,
            claimed_episode=claimed, mapper=self.mapper, target_year=work_year(self.detail), tmdb_detail=self.detail,
            expected_aired_episodes=auto.estimate_expected_aired_episodes(self.detail, title_episode=claimed, media_type=self.media),
            from_unknown_bucket=item.get("_schedule_bucket") == "unknown", target_title=self.task.taskname,
        )
        if decision.failure_kind == "transient_error":
            return None
        if decision.failure_kind == "confirmed_conflict":
            self.rejected[self._reject_key(url)] = self.now.isoformat()
            return None
        if content.blocked or not decision.verified:
            return None
        slots = set(metrics["episode_pairs"]) or {(candidate.season, candidate.episode)}
        if self.target is not None:
            slots = {p for p in slots if p[0] == self.target}
        new = slots - self.saved
        if self.missing is not None and self.current[1]:
            new = {p for p in new if p in self.missing or p > self.current}
        wash = self.quality and metrics["resolution_rank"] >= self.target_rank
        if not new and not (slots and wash):
            if slots and slots <= self.saved:
                self.verified_current.add(_key(url))
            return None
        resolved = getattr(preview, "resolved_pdir_fid", None)
        if resolved:
            url, _ = rewrite_share_subdir_url_preserving_code(url, item.get("share_pwd"), resolved)
        return Candidate(url, AdapterRegistry.detect_drive_type(url), account, candidate.season, candidate.episode,
                         metrics["files"], metrics["resolution_rank"], len(new))

    def _try(self, item):
        if time.monotonic() >= self.deadline_mono:
            return None
        url = item["shareurl"]
        drive = AdapterRegistry.detect_drive_type(url)
        if drive not in self.drives or _key(url) in self.tried or self._reject_key(url) in self.rejected:
            return None
        self.tried.add(_key(url))
        account = self._account(drive)
        if account:
            return self._verify(item, self._probe(item, account), account)
        return None

    def hint(self):
        hint = _state(self.extra).get("warm_folder_hint")
        if not isinstance(hint, dict) or hint.get("multi_file") is not True or not _recent(hint.get("updated_at"), self.now):
            return None
        url = str(hint.get("url") or "").strip()
        if not url or AdapterRegistry.detect_drive_type(url) != hint.get("drive_type"):
            return None
        if list_invalid_shareurls(self.db, shareurls=[url]):
            return None
        return self._try(dict(shareurl=url, taskname="", _schedule_bucket="unknown"))

    def search(self, on_progress):
        from app.services import drama_share_autoupdate as auto

        if not self.names or not self.drives or time.monotonic() >= self.deadline_mono:
            return []
        drives = self.drives
        if not self.dry and self.extra.get("magnet_fallback_enabled") is True:
            _, blocked = auto.delivery_eligibility(self.task, tmdb_details=self.detail, target_season=self.target,
                                                  missing_slots=self.missing)
            if not blocked:
                drives = self.drives | {"magnet"}
        if self.release_reader:
            self.db.close()
        rows, _, stats = auto._search_candidates(
            self.db, names=self.names, search_queries=auto.build_season_aware_search_queries(self.names, self.target),
            allowed_drives=drives, on_progress=on_progress, deep=int(self.cfg.get("deep") or 0),
            deadline_mono=self.deadline_mono, fetch_timeout_s=self.fetch_timeout, tmdb_id=self.task.tmdb_id,
            media_type=self.media, target_season=self.target, tmdb_detail=self.detail, read_only=self.dry,
        )
        self.raw_count = int(stats.get("fetched_total") or len(rows))
        self.magnets = [r for r in rows if str(r.get("shareurl") or "").lower().startswith("magnet:?")]
        return self.select([r for r in rows if r not in self.magnets])

    def select(self, rows):
        from app.services import drama_share_autoupdate as auto, drama_source_reputation as reputation

        suggestions = [suggestion_with_code(x) for x in rows if x.get("shareurl")]
        live = [x for x in suggestions if _key(x["shareurl"]) not in self.tried
                and self._reject_key(x["shareurl"]) not in self.rejected]
        plan = auto.repair_gates.schedule_preview_candidates(
            self.db, live, dead_urls=list_invalid_shareurls(self.db, shareurls=[x["shareurl"] for x in live]),
            rate_limited_drives=auto.repair_gates.collect_rate_limited_drives(self.drives),
            reputation_channels=reputation.load_reputation(self.db).get("channels") or {},
            current_season=self.current[0], current_episode=self.current[1], missing_se=self.missing,
            tv_seasons=self.seasons, explicit_target_season=self.target,
            max_tmdb_season=auto.extract_max_tmdb_season(self.seasons),
            allow_same_episode_higher_quality=self.quality, emergency_repair=True,
        )
        # Reserve a first chance for each drive, then fill from the scheduler's ranking.
        first, rest = {}, []
        for item in plan.selected:
            drive = AdapterRegistry.detect_drive_type(item["shareurl"])
            if drive in first:
                rest.append(item)
            elif drive in self.drives:
                first[drive] = item
        winners = []
        for item in [*first.values(), *rest][:3]:
            if candidate := self._try(item):
                winners.append(candidate)
                if len(winners) == (1 if self.dry else 3):
                    break
        return sorted(winners, key=lambda c: (bool(c.gain), c.gain, c.episode, c.rank, self.bonus.get(c.drive_type, 0)),
                      reverse=True)


def mark_dead(db, url, message="分享已失效"):
    upsert_invalid_share_link(db, shareurl=url, drive_type=AdapterRegistry.detect_drive_type(url),
                              message=safe_log(message))


def _store(db, task, flow, winners, probe):
    from app.services.drama_gap_fill_policy import merge_task_extra_fields

    def merge(extra):
        if not is_linkless_autosource(task, extra):
            return
        state = _state(extra)
        state.pop("warm_folder_hint", None)
        if winners and winners[0].files > 1:
            state["warm_folder_hint"] = winners[0].hint(flow.now)
        state["last_search_at"] = flow.now.isoformat()
        if flow.rejected:
            state["rejected"] = dict(list(flow.rejected.items())[-32:])
        else:
            state.pop("rejected", None)
        extra["auto_source_state"] = state
        if probe:
            extra["last_caught_up_probe_at"] = flow.now.isoformat()

    for url, message in flow.dead:
        mark_dead(db, url, message)
    merge_task_extra_fields(task, merge, db=db)


def _all_aired_recorded(flow: Waterfall) -> bool:
    """A display hint only. Empty dispatch queues alone do not prove coverage."""
    from app.services.drama_progress_evidence import aired_pairs, history_pairs

    if flow.media == "movie" or flow.quality or flow.missing:
        return False
    decision = getattr(flow.saved, "decision", None)
    if decision and (decision.missing_cloud or decision.transfer_candidates):
        return False
    recorded = flow.saved | history_pairs(flow.task)
    if not recorded:
        return False
    aired, complete = aired_pairs(flow.detail, flow.extra)
    if complete:
        return bool(aired) and aired <= recorded
    # A compact TMDB response may have season counts but no episode air dates.
    # In that case require every numbered episode, not just the latest one.
    from app.services.drama_start_anchor import episode_floor, positive

    counts = {positive(s.get("season_number")): positive(s.get("episode_count"))
              for s in flow.seasons if isinstance(s, dict) and positive(s.get("season_number"))}
    upper = max(positive((flow.detail or {}).get("number_of_seasons")), max(counts, default=0))
    if not upper or upper > 10000 or not aired <= recorded:
        return False
    checked = False
    for sn in range(1, upper + 1):
        floor = episode_floor(flow.extra, sn)
        if floor is None:
            continue
        count = counts.get(sn, 0)
        if count < floor or count - floor + 1 > len(recorded):
            return False
        if any((sn, ep) not in recorded for ep in range(floor, count + 1)):
            return False
        checked = True
    return checked


def resolve(db, task, *, now=None, trigger="scheduler", quality=False, on_progress=None, exclude=None):
    from app.services import drama_search_batch

    if not is_linkless_autosource(task) or pending_trial(json_object(task.extra_json)):
        return dict(checked=False, updated=False, reason="pending_reconcile")
    now = _now(now)
    reason, quality, probe = gate(db, task, now, quality=quality, manual=trigger == "manual" or bool(exclude))
    if reason:
        return dict(checked=False, updated=False, reason=reason)
    flow = Waterfall(db, task, now, quality=quality)
    drama_search_batch.finish_preparation(db)
    if exclude:
        flow.tried.add(_key(exclude))
    hit = flow.hint()
    winners = [hit] if hit else flow.search(on_progress)
    _store(db, task, flow, winners, probe)
    if not winners and flow.magnets:
        from app.services.drama_magnet_fallback import try_autoupdate_magnet_fallback_response

        fallback = try_autoupdate_magnet_fallback_response(
            db, task, enabled=True, magnet_suggestions=flow.magnets, target_season=flow.target,
            current_season=flow.current[0], current_episode=flow.current[1], missing_se=flow.missing,
            quality_recheck=quality, tmdb_detail=flow.detail, trigger=trigger,
        )
        if fallback:
            return fallback
    reason = "verified_source" if winners else "no_candidates"
    if not winners and _all_aired_recorded(flow):
        reason = "aired_recorded"
    return dict(checked=True, updated=False, queued=bool(winners), db_changed=True,
                reason=reason, quality_recheck=quality,
                plan=(_work(task), winners, bool(hit)), candidate_count=flow.raw_count)


def after_commit(db, task, result):
    from app.db.session import after_session_commit
    from app.services.tasks import trigger_async_initial_run_for_task

    tid, name, plan = task.id, task.taskname, result["plan"]
    after_session_commit(db, lambda: trigger_async_initial_run_for_task(tid, task_name=name, plan=plan))


@contextmanager
def initial_run(plan):
    token = _INITIAL.set(plan)
    try:
        yield
    finally:
        _INITIAL.reset(token)


def _activate(data, candidate):
    data.update(shareurl=candidate.url, shareurls=[candidate.url], drive_type=candidate.drive_type,
                account_name=candidate.account, startfid=None, source_share_ref=source_ref(candidate.url),
                _autoupdate_searched_in_prep=True, _zero_link_backfill_attempted=True, _linkless=True)


def prepare(executor, task, data, now, *, manual=False):
    """Accept only the current run's plan. A scheduler result never becomes a Task link."""
    def load(db):
        row = db.get(Task, task.id)
        if row is None or not is_linkless_autosource(row) or _work(row) != _work(task):
            return dict(reason="task_changed")
        result = resolve(db, row, now=now, trigger="manual" if manual else "scheduler")
        if not result.get("queued") and not result.get("magnet_fallback_submitted"):
            queue = data["extra"].get("pending_episode_share_queue")
            for item in queue if isinstance(queue, list) else ():
                if not isinstance(item, dict) or queue_expired(item, _now(now) - TTL):
                    continue
                url = str(item.get("url") or "").strip()
                drive = AdapterRegistry.detect_drive_type(url)
                if not drive or drive == "magnet" or list_invalid_shareurls(db, shareurls=[url]):
                    continue
                account = matching_account(db, row, drive, data["extra"])
                if account:
                    data["_queue_only"] = True
                    result["plan"] = (_work(row), [Candidate(url, drive, account, 0, 0, 1, 1, 0)], False)
                    break
        return result

    plan = _INITIAL.get()
    if not plan or plan[0] != _work(task):
        result = executor._write_with_session(load)
        plan = result.get("plan")
        if not plan or not plan[1]:
            return result.get("reason") or "no_candidates"
    _, candidates, warm = plan
    first = candidates[0]
    _activate(data, first)
    data["_linkless_warm"] = warm
    data["_linkless_candidates"] = candidates
    _queue_singles(data, candidates)
    return ""


def _queue_singles(data, candidates):
    from app.services.drama_share_queue_policy import merge_queue, queue_entry

    if not candidates:
        return
    first = candidates[0]
    # The existing bounded slot queue handles distinct single episodes on this drive.
    additions = [queue_entry(dict(url=x.url, season=x.season, episode=x.episode))
                 for x in candidates[1:] if x.files == 1 and x.drive_type == first.drive_type
                 and x.season and (x.season, x.episode) != (first.season, first.episode)]
    if additions:
        merge_queue(data["extra"], additions, protect=True)


def queue_partition(queue, drive):
    selected, deferred = [], []
    for item in queue:
        if isinstance(item, dict) and item.get("url"):
            dt = AdapterRegistry.detect_drive_type(item["url"])
            if dt:
                (selected if dt == drive else deferred).append(item)
    return selected, deferred


def _receipt_key(item):
    return tuple(item.get(k) or "" for k in ("saved_fid", "relative_dir", "origin_name", "target_name"))


def annotate(data, tree, url):
    if not data.get("_linkless"):
        return
    ref = source_ref(url)
    for row in getattr(tree, "_transferred_history_entries", ()) or ():
        row["source_share_ref"] = ref
        data.setdefault("_source_refs", {})[_receipt_key(row)] = ref


def runtime_data(task):
    data = _RUNTIME.get()
    return data if data and data.get("task_id") == task.id else {}


def receipt_ref(data, item):
    ref = item.get("source_share_ref")
    if isinstance(ref, str) and re.fullmatch(r"[a-z0-9_]+:[a-f0-9]{8}\*{3}", ref):
        return ref
    return data.get("_source_refs", {}).get(_receipt_key(item)) or source_ref(data.get("shareurl") or "")


def persist_history(executor, task, tree, account_id, data):
    """Enrich the legacy allow-listed history in the same transaction as the normal merge."""
    from app.extensions.runtime.task_executor_parts.history_and_state import _safe_json_list

    def write(db):
        row = db.get(Task, task.id, with_for_update=True)
        if not row or row.task_uid != task.task_uid:
            return
        executor._persist_transferred_history(task=task, tree=tree, account_id=account_id, session=db)
        history = _safe_json_list(row.transferred_history_json)
        for item in history:
            if isinstance(item, dict) and (ref := data["_source_refs"].get(_receipt_key(item))):
                item["source_share_ref"] = ref
        row.transferred_history_json = json.dumps(history, ensure_ascii=False)

    if getattr(tree, "_transferred_history_entries", None):
        executor._write_with_session(write)


def prior_refs(history):
    return {_receipt_key(r): r["source_share_ref"] for r in history or () if isinstance(r, dict)
            and re.fullmatch(r"[a-z0-9_]+:[a-f0-9]{8}\*{3}", str(r.get("source_share_ref") or ""))}


def remember_winner(db, task, candidate):
    from app.services.drama_gap_fill_policy import merge_task_extra_fields

    row = db.get(Task, task.id)
    if not row or _work(row) != _work(task) or not is_linkless_autosource(row):
        return

    def update(extra):
        state = _state(extra)
        state.pop("warm_folder_hint", None)
        if candidate.files > 1:
            state["warm_folder_hint"] = candidate.hint(_now())
        extra["auto_source_state"] = state

    merge_task_extra_fields(row, update, db=db)


def transfer(executor, *, banned, **kwargs):
    from app.extensions.runtime.task_executor_parts.drama_links_runner import SHARE_LINK_STAGES
    from app.extensions.runtime.drama_executor import SkipTask

    data, task = kwargs["task_data"], kwargs["task"]
    manager, lease, log = kwargs["account_manager"], kwargs["write_lease"], kwargs["log"]
    candidates = list(data["_linkless_candidates"])
    original_path = data["savepath"]
    original_meta = data["extra"].get("savepath_auto")
    while candidates:
        candidate = candidates.pop(0)
        _activate(data, candidate)
        data["savepath"] = original_path
        if original_meta:
            data["extra"]["savepath_auto"] = original_meta
        adapter = kwargs["adapter"]
        if not adapter or getattr(adapter, "account_name", None) != candidate.account:
            manager.init_for_tasks([data])
            adapter = manager.get_adapter_for_task(data)
        if not adapter:
            if candidates:
                continue
            raise SkipTask("本次找到的资源暂无可用账号")
        kwargs.update(adapter=adapter, selected_account_name=candidate.account)
        token = _RUNTIME.set(data)
        try:
            result = executor._run_transfer_with_account_failover(**kwargs)
        except Exception as exc:
            if isinstance(exc, SkipTask) or log.stage not in SHARE_LINK_STAGES:
                raise
            if is_invalid_share(str(exc)):
                executor._write_with_session(lambda db: mark_dead(db, candidate.url))
            if not candidates and not data["_linkless_warm"]:
                raise
        else:
            landed = getattr(result[1], "_transfer_count", 0)
            if landed and not data.get("_queue_only") and candidate != data["_linkless_candidates"][0]:
                executor._write_with_session(lambda db: remember_winner(db, task, candidate))
            if landed or (not candidates and not data["_linkless_warm"]):
                # Plugins receive plain task data, never the candidate list or the receipt index.
                data.pop("_linkless_candidates", None)
                data.pop("_source_refs", None)
                return result
        finally:
            _RUNTIME.reset(token)
        lease.close()
        if data["_linkless_warm"]:
            data["_linkless_warm"] = False

            def retry(db):
                row = db.get(Task, task.id)
                if not row or not is_linkless_autosource(row) or _work(task) != _work(row):
                    raise SkipTask("任务已变更，等待下次运行")
                return resolve(db, row, exclude=candidate.url)
            retry_result = executor._write_with_session(retry)
            if retry_result.get("reason") == "aired_recorded":
                raise SkipTask(skip_message("aired_recorded"))
            candidates = retry_result["plan"][1] if retry_result.get("queued") else []
            _queue_singles(data, candidates)
    raise SkipTask("暂未找到可补存的资源")


def preview(db, snapshot, adapter, now, *, short_session=False):
    """Resolve without updating search timestamps, preview caches, invalid links or account tokens."""
    from app.services import task_transfer_plan as planner
    from app.services.drama_quality_policy import resolve_effective_quality_policy
    from app.services.system_settings import get_drama_quality_policy

    flow = Waterfall(db, snapshot, _now(now), dry=True, adapter=adapter)
    flow.release_reader = short_session
    hit = flow.hint()
    winners = [hit] if hit else flow.search(None)
    if not winners:
        result = planner._build_zero_link_preview_payload(
            task_id=snapshot.id, keyword=snapshot.taskname, savepath=snapshot.savepath, account_name=snapshot.account_name or "",
            dedup_enabled=flow.extra.get("dedup_library_episodes", True), suggestions=[], search_msg=None,
            eff_qp=resolve_effective_quality_policy(get_drama_quality_policy(db), task_or_data=snapshot),
        )
        from app.services.drama_update_progress import missing_episode_pairs

        message = "暂未确认可转存的文件"
        season, episode = flow.current
        if (flow.media != "movie" and flow.raw_count and season is not None and episode
                and flow.missing == set() and not flow.quality and flow.verified_current
                and flow.verified_current == flow.tried and not missing_episode_pairs(flow.saved)):
            message = f"当前均无超出本地已有进度（S{season:02d}E{episode:02d}）的新集"
        result.update(candidate_count=flow.raw_count, message=f"找到 {flow.raw_count} 条候选，{message}")
        return result
    candidate = winners[0]
    snapshot.shareurl, snapshot.account_name = candidate.url, candidate.account
    snapshot.preview_candidate_count = flow.raw_count
    meta = flow.extra.get("savepath_auto")
    if isinstance(meta, dict) and not meta.get("user_customized"):
        from app.services.savepath_reanchor import compute_reanchored_savepath, find_account_managed_root

        root, _ = find_account_managed_root(db, account_name=candidate.account, drive_type=candidate.drive_type,
                                            mode=meta.get("mode") or "transfer", strict_account=True)
        snapshot.savepath, _, _ = compute_reanchored_savepath(current_savepath=snapshot.savepath, savepath_auto=meta,
                                                         target_drive_type=candidate.drive_type, target_root=root)
    return None


def scheduled(db, task, now, owned):
    tid = task.id
    try:
        result = resolve(db, task, now=now)
        if result.get("queued"):
            after_commit(db, task, result)
        if owned:
            db.commit()
        return result
    except Exception:
        logger.exception("自动追更失败 task_id=%s", tid)
        if owned:
            db.rollback()
        if db.is_active:
            from app.services.drama_gap_fill_policy import merge_task_extra_fields

            def stamp(extra):
                extra["auto_source_state"] = dict(_state(extra), last_search_at=now.isoformat())

            merge_task_extra_fields(task, stamp, db=db)
            if owned:
                db.commit()
        return dict(checked=True, failed=True)


def skip_message(reason):
    if reason == "aired_recorded":
        return "已播出的剧集均有转存或历史记录，当前无缺集，等待新集播出。分集记录核对完成后将自动更新为已追平。"
    if reason == "magnet_offline_submitted":
        return "已提交 115 离线下载，等待整理入库"
    if reason == "cooldown":
        return "距离上次查找时间较短，稍后再试"
    if reason.startswith(("caught_up", "movie_already")):
        return "已追平，暂时无需查找"
    return "暂未找到可补存的资源，等待下次追更"


def queue_expired(item, cutoff):
    from app.services.drama_share_queue_policy import parse_iso_utc

    queued = parse_iso_utc(item.get("queued_at"))
    return bool(queued and queued < cutoff)


def caught_up(library, target):
    evidence = library.get("progress_evidence") or {}
    return (not library.get("completion_blocked") and evidence.get("is_latest") is True
            and evidence.get("state") in {"caught_up", "complete", "library_lag"}
            and evidence.get("saved_episode") and evidence.get("saved_season") is not None
            and target in (None, evidence["saved_season"]) and not evidence.get("missing_episodes")
            and not evidence.get("missing_cloud") and not evidence.get("transfer_candidates"))
