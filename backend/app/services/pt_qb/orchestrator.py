import logging
import threading
import time
from copy import deepcopy
from contextlib import contextmanager

logger = logging.getLogger(__name__)

from app.core.errors import ApiError, bad_request
from app.services.notifications.sender import send_runtime_async
from . import feeds, require_enabled, seeding
from .config_store import check_push_capacity, inflight_episodes, edit_state, load_config, read_state
from .qb_client import QbClient, tags
from .quality_filter import gap_authorized, already_pushed, evaluate_and_rank_candidates, existing, normalized
from .security import scrub_pt_sensitive_text

_BUSY = threading.Lock()
_active = threading.Event()


@contextmanager
def operation():
    if not _BUSY.acquire(blocking=False):
        raise bad_request("VALIDATION_ERROR", "PT 正在处理另一项操作，请稍后重试")
    events = []
    try:
        require_enabled()
        yield events
    finally:
        _BUSY.release()
        for event, title, content, name in events:
            send_runtime_async(title, content, event_key="pt_" + event, ctx={"task_name": name, "message": content})


def _notify(cfg, events, event, name="", message=""):
    if getattr(cfg.notify_policy, "on_" + event):
        name = scrub_pt_sensitive_text(name)
        title = {"download_started": "📥 PT 开始下载：" + name, "download_completed": "✅ PT 下载完成：" + name,
                 "torrent_error": "🚨 PT 红种/Tracker 异常：" + name, "disk_space_low": "⚠️ PT 下载磁盘空间预警"}
        events.append((event, title[event], scrub_pt_sensitive_text(message), name))


def _disk_guard(cfg, client, events):
    free = client.server_state()["free_space_on_disk"]
    if free < cfg.qb.disk_pause_threshold_gb * 2**30:
        with edit_state() as state:
            if time.time() - state.get("last_disk_alert_at", 0) >= 21600:
                state["last_disk_alert_at"] = time.time()
                _notify(cfg, events, "disk_space_low", message=f"剩余 {free / 2**30:.1f} GB，已暂停推种")
        raise bad_request("PT_QB_DISK_SPACE_LOW", "下载磁盘剩余空间低于设定阈值")


def _collect(sources, query, cache, errors):
    candidates = []
    for source in sources:
        fail_key = ("__failed__", source.id)
        if fail_key in cache:
            continue
        key = source.id, query if source.protocol == "torznab" else ""
        if key not in cache:
            require_enabled()
            try:
                cache[key] = feeds.fetch(source, key[1])
            except ApiError as exc:
                errors.append({"source_id": source.id, "code": exc.code, "message": exc.message})
                cache[key] = []
                cache[fail_key] = True
        candidates.extend(c for c in cache[key] if not query or normalized(query) in normalized(c.title))
        if key[1]:
            del cache[key]
    return candidates


def search(query="", source_id=None, accepted_only=False):
    cfg, errors = load_config(), []
    sources = [s for s in cfg.sources if s.enabled and (not source_id or s.id == source_id)]
    candidates = _collect(sources, query, {}, errors)
    tasks = QbClient(cfg.qb).torrents() if cfg.qb.url else []
    history, hashes = existing(read_state(), tasks, cfg.filter_policy)
    rows = evaluate_and_rank_candidates(candidates, cfg.filter_policy, history, hashes)
    return {"items": [r.public() for r in rows if not accepted_only or not r.reject_reason], "errors": errors}


def _record(state, row, infohash):
    c = row.candidate
    item = dict(guid_hash=c.guid_hash, infohash=infohash, dedup_key=row.dedup_key,
                title=scrub_pt_sensitive_text(c.title), tier=row.tier, tier_rank=row.tier_rank, promo=c.promo,
                is_hr=c.is_hr, category=row.category, source_id=c.source_id, pushed_at=time.time())
    episodes = list(row.covered_episodes or ([row.episode] if row.episode else []))
    item.update(status="inflight", subscription_id=row.subscription_id, episodes=episodes)
    state["pushed_history"].append(item)
    state["torrent_watch"][infohash] = dict(
        is_hr=c.is_hr, category=row.category, promo=c.promo,
        status="inflight", subscription_id=row.subscription_id, episodes=episodes,
    )
    return item


def _push(cfg, client, source, row, history, hashes, events):
    c = row.candidate
    if row.reject_reason or already_pushed(row, history, hashes):
        raise bad_request("VALIDATION_ERROR", row.reject_reason or "种子或剧集已存在")
    _disk_guard(cfg, client, events)
    infohash, content = feeds.download(source, c)
    if already_pushed(row, history, hashes, infohash):
        raise bad_request("VALIDATION_ERROR", "相同种子已存在")
    require_enabled()
    with edit_state() as state:
        planned = deepcopy(state)
        item = _record(planned, row, infohash)
        check_push_capacity(planned)
        try:
            client.add(content, cfg.route(row.category), c)
        except ApiError:
            if not infohash:
                raise
            try:
                reconciled = client.torrents(infohash=infohash)
            except ApiError:
                reconciled = []
            if not reconciled:
                raise
        state.update(planned)
    _active.set()
    history.append(item)
    hashes.add(infohash.lower())
    _notify(cfg, events, "download_started", c.title, f"{row.category} · {row.tier}")
    return dict(row.public(), infohash=infohash)


def push(source_id, guid_hash, query="", category=None):
    with operation() as events:
        cfg = load_config()
        client = QbClient(cfg.qb)
        source = next((s for s in cfg.sources if s.id == source_id and s.enabled), None)
        if not source:
            raise bad_request("VALIDATION_ERROR", "未找到已启用的站点")
        c = next((i for i in feeds.fetch(source, query) if i.guid_hash == guid_hash), None)
        if not c:
            raise bad_request("VALIDATION_ERROR", "候选已变更，请重新搜索")
        history, hashes = existing(read_state(), client.torrents(), cfg.filter_policy)
        row = evaluate_and_rank_candidates([c], cfg.filter_policy, history, hashes)[0]
        row.category = category or row.category
        return _push(cfg, client, source, row, history, hashes, events)


def _batches(cfg, state, history, hashes, sources, errors, subscriptions_only):
    cache = {}
    subs = [s for s in cfg.subscriptions if s.enabled]
    for sub in subs:
        candidates = _collect(sources, sub.title, cache, errors)
        yield evaluate_and_rank_candidates(candidates, cfg.filter_policy, history, hashes, subscription=sub,
                                           episodes=inflight_episodes(state, sub.id) | set(state["downloaded_episodes"].get(sub.id, ())))
    if not subscriptions_only:
        candidates = _collect([s for s in sources if s.rss_auto_push], "", cache, errors)
        rows = evaluate_and_rank_candidates(candidates, cfg.filter_policy, history, hashes)
        # The unfiltered feed must not undo a stricter subscription policy (check title, aliases, AND tmdb_id).
        subscribed_titles = set()
        subscribed_tmdbs = set()
        for sub in subs:
            norm_t = normalized(sub.title)
            if norm_t:
                subscribed_titles.add(norm_t)
            for alias in (getattr(sub, "aliases", None) or ()):
                norm_a = normalized(str(alias or ""))
                if norm_a:
                    subscribed_titles.add(norm_a)
            if getattr(sub, "tmdb_id", None):
                subscribed_tmdbs.add(int(sub.tmdb_id))
        yield [
            row for row in rows
            if row.work not in subscribed_titles
            and not (row.tmdb_id is not None and int(row.tmdb_id) in subscribed_tmdbs)
        ]


def poll_rss_and_push(max_push, trigger, *, cancel=None):
    return _poll(max_push=max_push, trigger=trigger, cancel=cancel)


def search_and_push(keywords, *, max_push, cancel):
    return _poll(keywords=keywords, max_push=max_push, trigger="workflow", cancel=cancel)


def pt_qb_rss_poll(*, subscriptions_only=False):
    return _poll(subscriptions_only=subscriptions_only)


def _search_batches(cfg, state, history, hashes, sources, errors, keywords):
    cache = {}
    for query in dict.fromkeys(keywords):
        if not normalized(query):
            continue
        candidates = _collect(sources, query, cache, errors)
        sub = next((s for s in cfg.subscriptions if s.enabled and normalized(s.title) == normalized(query)), None)
        episodes = inflight_episodes(state, sub.id) | set(state["downloaded_episodes"].get(sub.id, ())) if sub else ()
        yield evaluate_and_rank_candidates(candidates, cfg.filter_policy, history, hashes,
                                           subscription=sub, episodes=episodes)


def deliver_subscription_gaps(request, subscription_id):
    slots = {f"S{sn:02d}E{ep:02d}" for sn, ep in request.missing_slots
             if sn == request.target_season and ep > 0}
    if not slots:
        return None
    return _poll(subscriptions_only=True, max_push=1,
                 gap=(subscription_id, request.task.tmdb_id, request.target_season, slots))


def _poll(*, subscriptions_only=False, max_push=None, keywords=None, trigger="scheduler", cancel=None, gap=None):
    with operation() as events:
        cfg, state = load_config(), read_state()
        if gap:
            sub_id, tmdb_id, season, slots = gap
            subs = [sub for sub in cfg.subscriptions if sub.enabled and sub.id == sub_id
                    and sub.tmdb_id == tmdb_id and sub.season == season and sub.category == "tv"]
            if len(subs) != 1:
                return None
            cfg = cfg.model_copy(update={"subscriptions": subs})
        client = QbClient(cfg.qb)
        sources = {s.id: s for s in cfg.sources if s.enabled}
        tasks = client.torrents()
        if any(cfg.qb.managed_tag in tags(task) for task in tasks):
            _active.set()
        history, hashes = existing(state, tasks, cfg.filter_policy)
        pushed, skipped, errors = [], [], []
        if keywords is None:
            batches = _batches(cfg, state, history, hashes, sources.values(), errors, subscriptions_only)
        else:
            batches = _search_batches(cfg, state, history, hashes, sources.values(), errors, keywords)
        for batch in batches:
            selected = set()
            for row in batch:
                if (cancel and cancel.is_set()) or (max_push is not None and len(pushed) >= max_push):
                    break
                if gap and (row.subscription_id != sub_id or not gap_authorized(row, season, slots)):
                    continue
                c = row.candidate
                reason = row.reject_reason
                if not reason and row.dedup_key in selected:
                    reason = "已选择更优版本"
                if not reason:
                    try:
                        pushed.append(_push(cfg, client, sources[c.source_id], row, history, hashes, events))
                        selected.add(row.dedup_key)
                        continue
                    except ApiError as exc:
                        if exc.code in ("PT_QB_DISK_SPACE_LOW", "PT_QB_PLUGIN_DISABLED"):
                            raise
                        reason = exc.message
                        errors.append({"source_id": c.source_id, "code": exc.code, "message": reason})
                skipped.append(dict(row.public(), reject_reason=reason, accepted=False))
            if (cancel and cancel.is_set()) or (max_push is not None and len(pushed) >= max_push):
                break
        summary = dict(pushed=len(pushed), skipped=len(skipped), errors=len(errors))
        if keywords is None and not gap:
            with edit_state() as current:
                current.update(last_rss_poll_at=time.time(), last_rss_summary=summary)
        result = dict(summary=summary, pushed=pushed, skipped=skipped, errors=errors)
        if trigger != "scheduler":
            result["trigger"] = trigger
        return result


def list_torrents(scope):
    cfg = load_config()
    client = QbClient(cfg.qb)
    items, watch = [], read_state()["torrent_watch"]
    for task in client.torrents(managed=scope == "managed"):
        if cfg.qb.managed_tag in tags(task):
            _active.set()
        row = {k: task.get(k) for k in ("hash", "progress", "dlspeed", "upspeed", "eta", "ratio",
                                        "seeding_time", "state", "size", "category", "tags", "save_path")}
        row.update(watch.get(task["hash"], {}))
        row.update(name=scrub_pt_sensitive_text(task["name"]), error=_error(task))
        items.append(row)
    return {"items": items, "server_state": client.server_state()}


def _error(task):
    if task.get("state") in ("error", "missingFiles", "unknown") or task.get("error"):
        return scrub_pt_sensitive_text(task.get("error") or "下载器异常或文件缺失")
    return ""


def _ingest(cfg, task, watch):
    dest = seeding.hardlink(cfg, task, watch.get("category"))
    watch.update(hardlinked_at=time.time(), hardlink_dest=dest)
    return dest


def run_task(action, **kwargs):
    with operation():
        cfg, state = load_config(), read_state()
        client = QbClient(cfg.qb)
        if action == "retire":
            return seeding.retire(cfg, client, client.torrents(), state, **kwargs)
        if action == "hardlink":
            task = client.task(kwargs["infohash"])
            watch = state["torrent_watch"].setdefault(task["hash"], {})
            dest = _ingest(cfg, task, watch)
            with edit_state() as current:
                current["torrent_watch"][task["hash"]] = watch
            return {"hardlink_dest": dest}
        return seeding.manual_action(cfg, client, state, action=action, **kwargs)


def execute_retire(dry_run, delete_source_files, trigger):
    """严格遵循硬链入库门禁与保种规则：delete_source_files=True 时未确认硬链入库绝不移除 qB 任务或源文件。"""
    if type(dry_run) is not bool or type(delete_source_files) is not bool:
        raise bad_request("VALIDATION_ERROR", "退种选项必须为布尔值")
    with operation():
        cfg, state = load_config(), read_state()
        client = QbClient(cfg.qb)
        tasks = client.torrents()
        effective_policy = cfg.seeding_policy.model_copy(
            update={"retire_delete_source_files": delete_source_files}
        )
        effective_cfg = cfg.model_copy(update={"seeding_policy": effective_policy})
        rows = seeding.retire_plan(effective_cfg, tasks, state, dry_run=dry_run)
        count = freed = 0
        errors = []
        for idx, (task, row) in enumerate(zip(tasks, rows)):
            if not row["will_retire"]:
                continue
            if (delete_source_files or cfg.seeding_policy.auto_hardlink_on_complete) and not row["hardlink_verified"]:
                continue
            require_enabled()
            try:
                if not delete_source_files:
                    # 仅退种时逐个重检保种策略。
                    row = seeding.retire(effective_cfg, client, [task], state, dry_run=dry_run)["items"][0]
                    if not row["will_retire"]:
                        continue
                elif not dry_run and not seeding.retire_one(effective_cfg, client, tasks, rows, idx):
                    continue
            except ApiError as exc:
                errors.append({"infohash": task.get("hash", ""), "code": exc.code, "message": exc.message})
                continue
            except (OSError, TimeoutError, RuntimeError) as exc:
                errors.append({"infohash": task.get("hash", ""), "code": type(exc).__name__, "message": str(exc)[:200]})
                continue
            count += 1
            if row["will_delete_files"] and not dry_run:
                freed += max(0, int(seeding.metric(task, "size")))
        return dict(retired_count=count, freed_bytes=freed, dry_run=dry_run, trigger=trigger, errors=errors)


def _reconcile_downloads(state, tasks):
    """只消费成功的全量快照。旧版无状态记录保留原有语义。"""
    by_hash = {task["hash"]: task for task in tasks}
    for infohash, watch in state["torrent_watch"].items():
        previous = watch.get("status")
        if previous not in ("inflight", "failed"):
            continue
        task = by_hash.get(infohash)
        if task is None:
            watch["misses"] = watch.get("misses", 0) + 1
            if watch["misses"] < 2:
                continue
            status = "removed"
        else:
            watch.pop("misses", None)
            if task.get("state") in ("error", "missingFiles") or task.get("error"):
                status = "failed"
            elif seeding.completed(task) and not _error(task):
                status = "downloaded"
                if watch.get("subscription_id"):
                    done = state["downloaded_episodes"].setdefault(watch["subscription_id"], [])
                    for ep in watch["episodes"]:
                        if ep not in done:
                            done.append(ep)
            elif previous == "failed" and not _error(task):
                status = "inflight"
            else:
                continue
        watch["status"] = status
        for item in reversed(state["pushed_history"]):
            if item.get("infohash") == infohash and item.get("status") == previous:
                item["status"] = status
                break


def pt_qb_lifecycle_watch():
    if not _active.is_set():
        if not any(w.get("status") in ("inflight", "failed") for w in read_state()["torrent_watch"].values()):
            return
        _active.set()
    completed = 0
    with operation() as events:
        cfg, state, now = load_config(), read_state(), time.time()
        if not cfg.qb.url:
            return
        client, policy = QbClient(cfg.qb), cfg.seeding_policy
        try:
            tasks = client.torrents(managed=False)
        except Exception as exc:
            logger.warning("pt_qb_lifecycle_watch 拉取 qB 任务失败，保留监控激活态：%s", scrub_pt_sensitive_text(str(exc)))
            return
        torrent_watch = state.setdefault("torrent_watch", {})
        _reconcile_downloads(state, tasks)
        if not tasks:
            with edit_state() as current:
                current.update(state)
            # 瞬时空列表在仍有未完成入库/未通知跟踪项时不盲清 _active，避免 qB 重启瞬间永久停摆
            if not any(
                isinstance(w, dict) and w.get("status") not in ("removed", "failed") and not w.get("completed_notified")
                for w in torrent_watch.values()
            ):
                _active.clear()
            return
        for task in tasks:
            if cfg.qb.managed_tag not in tags(task):
                continue
            watch = torrent_watch.setdefault(task["hash"], {})
            error = _error(task)
            message = "已完成下载"
            if seeding.completed(task) and not error:
                ingest_ok = True
                if policy.auto_hardlink_on_complete and not watch.get("hardlinked_at"):
                    try:
                        _ingest(cfg, task, watch)
                        message = "已硬链接入库"
                    except (ApiError, OSError) as exc:
                        ingest_ok = False
                        error = message = exc.message if isinstance(exc, ApiError) else str(exc)
                if ingest_ok and not error and not watch.get("completed_notified"):
                    _notify(cfg, events, "download_completed", task["name"], message)
                    watch["completed_notified"] = True
                    completed += 1
            if error and now - watch.get("last_error_notified_at", 0) >= 43200:
                _notify(cfg, events, "torrent_error", task["name"], error)
                watch["last_error_notified_at"] = now
        if policy.auto_retire_enabled and now - state.get("last_retire_at", 0) >= 3600:
            require_enabled()
            seeding.retire(cfg, client, tasks, state, dry_run=False)
            state["last_retire_at"] = now
        with edit_state() as current:
            current.update(state)
    if completed:
        from app.services.workflow_engine import emit_workflow_event
        emit_workflow_event("pt_download_done", {"new_files": completed})
