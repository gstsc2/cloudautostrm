from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
import threading
import time
from typing import Any, Literal

logger = logging.getLogger(__name__)

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.session import SessionLocal, is_lock_error, isolated_short_session, sqlite_session_holds_write_lock
from app.models.task import Task
from app.models.tmdb_media_cache import TMDBMediaCache
from app.models.tmdb_setting import TMDBSetting
from app.services.background_jobs import BackgroundJobExecutorProxy, background_job_manager
from app.services.outbound_probe_coordinator import current_flight_cancel_event, outbound_probe_coordinator
from app.services.tmdb_settings import DEFAULT_TMDB_SETTING_ID, get_or_create_tmdb_setting, get_tmdb_runtime_config
from app.thirdparty.tmdb_client import (
    TMDBClient, TmdbPartialRateLimit, _extract_upstream_status_and_retry, check_tmdb_active, tmdb_request_budget,
)


MediaType = Literal["movie", "tv"]

_REFRESH_EXECUTOR_PROXY = BackgroundJobExecutorProxy("tmdb_refresh", 4)
_TOUCH_EXECUTOR_PROXY = BackgroundJobExecutorProxy("tmdb_touch", 1, ephemeral=True)
_lock_timeout = timedelta(minutes=10)
_touch_min_interval = timedelta(minutes=10)
_touch_state_lock = threading.Lock()
_touch_inflight_row_ids: set[int] = set()
_touch_latest_requested_at: dict[int, datetime] = {}


def _get_refresh_executor() -> BackgroundJobExecutorProxy:
    return _REFRESH_EXECUTOR_PROXY


def _get_touch_executor() -> BackgroundJobExecutorProxy:
    return _TOUCH_EXECUTOR_PROXY


def shutdown_tmdb_cache_executors(*, wait: bool = False) -> None:
    """兼容性停机垫片：线程池已统一收口至 BackgroundJobManager 与 OutboundProbeCoordinator。"""
    _REFRESH_EXECUTOR_PROXY.shutdown(wait=wait, cancel_futures=True)
    _TOUCH_EXECUTOR_PROXY.shutdown(wait=wait, cancel_futures=True)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _touch_last_accessed_at_best_effort(*, row_id: int, accessed_at: datetime) -> None:
    if row_id <= 0:
        return
    for attempt in range(1, 4):
        try:
            with SessionLocal() as db:
                db.execute(
                    update(TMDBMediaCache)
                    .where(TMDBMediaCache.id == int(row_id))
                    .values(last_accessed_at=accessed_at)
                )
                db.commit()
            return
        except OperationalError as exc:
            if is_lock_error(exc) and attempt < 3:
                import time

                time.sleep(0.05 * attempt)
                continue
            return
        except Exception as exc:
            logger.debug("tmdb_cache touch write skipped: %s", exc)
            return


def _schedule_last_accessed_at_touch(*, row_id: int, accessed_at: datetime) -> None:
    if row_id <= 0:
        return
    should_submit = False
    with _touch_state_lock:
        existing = _touch_latest_requested_at.get(int(row_id))
        if existing is None or accessed_at > existing:
            _touch_latest_requested_at[int(row_id)] = accessed_at
        if int(row_id) not in _touch_inflight_row_ids:
            _touch_inflight_row_ids.add(int(row_id))
            should_submit = True
    if should_submit:
        rid_int = int(row_id)
        fut = background_job_manager.submit_ephemeral(
            lambda rid=rid_int: _drain_last_accessed_at_touch(rid),
            name=f"tmdb_touch:{rid_int}",
            ignore_errors=True,
        )
        if fut is None:
            with _touch_state_lock:
                _touch_inflight_row_ids.discard(rid_int)
                _touch_latest_requested_at.pop(rid_int, None)


def _drain_last_accessed_at_touch(row_id: int) -> None:
    while True:
        with _touch_state_lock:
            target = _touch_latest_requested_at.pop(int(row_id), None)
            if target is None:
                _touch_inflight_row_ids.discard(int(row_id))
                return
        _touch_last_accessed_at_best_effort(row_id=int(row_id), accessed_at=target)


def _should_schedule_last_accessed_touch(*, current_value: datetime | None, accessed_at: datetime) -> bool:
    if current_value is None:
        return True
    try:
        return (accessed_at - current_value) >= _touch_min_interval
    except Exception:
        return True


def _load_json(payload: str | None) -> Any:
    if not payload:
        return None
    try:
        return json.loads(payload)
    except (TypeError, ValueError) as exc:
        logger.debug("tmdb_cache json loads skipped: %s", exc)
        return None


def _dump_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def _pick_date(value: Any) -> str | None:
    v = str(value or "").strip()
    return v or None


def _pick_year(value: Any) -> str | None:
    d = _pick_date(value)
    if not d or len(d) < 4:
        return None
    y = d[:4]
    return y if y.isdigit() else None


def _parse_date(value: Any) -> date | None:
    try:
        ds = str(value or "").strip()
        if not ds:
            return None
        return date.fromisoformat(ds)
    except (TypeError, ValueError) as exc:
        logger.debug("tmdb_cache parse date skipped value=%r: %s", value, exc)
        return None


def compute_expires_at(details: dict[str, Any], *, media_type: MediaType, now: datetime, fail_count: int = 0) -> datetime:
    if details.get("seasons_complete") is False:
        return now + timedelta(minutes=15)
    if fail_count > 0:
        hours = min((2 ** max(0, fail_count - 1)), 24)
        return now + timedelta(hours=int(hours))

    if media_type == "movie":
        rd = _parse_date(details.get("release_date"))
        if rd is not None:
            if abs((rd - now.date()).days) <= 90:
                return now + timedelta(days=7)
        return now + timedelta(days=30)

    status = str(details.get("status") or "").strip()
    if status in ("Returning Series", "In Production"):
        next_ep = details.get("next_episode_to_air") if isinstance(details.get("next_episode_to_air"), dict) else None
        next_day = _parse_date(next_ep.get("air_date") if isinstance(next_ep, dict) else None)
        if next_day is not None and 0 <= (next_day - now.date()).days <= 14:
            return now + timedelta(hours=6)
        return now + timedelta(hours=12)
    if status in ("Ended", "Canceled"):
        return now + timedelta(days=30)
    return now + timedelta(hours=24)


def _infer_weekdays_from_weekday_samples(weekdays: list[int], *, next_air: date | None = None) -> list[int]:
    samples = [int(x) for x in weekdays if 1 <= int(x) <= 7]
    if not samples:
        return []
    unique = sorted({int(x) for x in samples if 1 <= int(x) <= 7})
    total = len(samples)
    decay = 0.9
    raw_counts: dict[int, int] = {}
    weighted_counts: dict[int, float] = {}
    weighted_total = 0.0
    for i, day in enumerate(samples):
        age = (total - 1) - i
        w = float(decay**age)
        weighted_total += w
        raw_counts[int(day)] = int(raw_counts.get(int(day), 0)) + 1
        weighted_counts[int(day)] = float(weighted_counts.get(int(day), 0.0)) + w

    most_weight = max(weighted_counts.values())
    picked = {d for d, w in weighted_counts.items() if raw_counts[d] >= 2 and w / weighted_total >= 0.15}
    if not picked or (total >= 7 and len(unique) >= 5 and most_weight / weighted_total <= 0.4):
        picked.update(unique)
    if next_air and next_air >= datetime.now(timezone(timedelta(hours=8))).date():
        picked.add(next_air.isoweekday())
    return sorted(picked)


def infer_tv_episode_weekdays_from_details(details: dict[str, Any]) -> list[int]:
    def compute(*, season_number: int | None) -> list[int]:
        out: list[date] = []
        seen: set[date] = set()

        seasons_full = details.get("seasons_full") if isinstance(details.get("seasons_full"), list) else []
        for s in seasons_full:
            if not isinstance(s, dict):
                continue
            try:
                sn = int(s.get("season_number") or 0)
            except Exception:
                sn = 0
            if sn <= 0:
                continue
            if season_number is not None and sn != int(season_number):
                continue
            episodes = s.get("episodes") if isinstance(s.get("episodes"), list) else []
            for ep in episodes:
                if not isinstance(ep, dict):
                    continue
                dt = _parse_date(ep.get("air_date"))
                if dt is None or dt in seen:
                    continue
                seen.add(dt)
                out.append(dt)

        last_ep = details.get("last_episode_to_air") if isinstance(details.get("last_episode_to_air"), dict) else None
        last_dt = _parse_date(last_ep.get("air_date") if isinstance(last_ep, dict) else None)
        if last_dt is not None and last_dt not in seen:
            seen.add(last_dt)
            out.append(last_dt)

        next_ep = details.get("next_episode_to_air") if isinstance(details.get("next_episode_to_air"), dict) else None
        next_dt = _parse_date(next_ep.get("air_date") if isinstance(next_ep, dict) else None)
        if next_dt is not None and next_dt not in seen:
            seen.add(next_dt)
            out.append(next_dt)

        out.sort()
        if not out:
            return []
        if len(out) > 100:
            out = out[-100:]
        weekdays = [d.isoweekday() for d in out]
        return _infer_weekdays_from_weekday_samples(weekdays, next_air=next_dt)

    last_ep = details.get("last_episode_to_air") if isinstance(details.get("last_episode_to_air"), dict) else None
    last_season_number = int(last_ep.get("season_number") or 0) if isinstance(last_ep, dict) else 0
    if last_season_number > 0:
        picked = compute(season_number=last_season_number)
        if picked:
            return picked
    return compute(season_number=None)


def infer_tv_update_weekdays(tv_id: int, details: dict[str, Any], client: TMDBClient) -> list[int]:
    def parse_weekday(value: Any) -> int | None:
        dt = _parse_date(value)
        return dt.isoweekday() if dt is not None else None

    next_ep = details.get("next_episode_to_air") if isinstance(details.get("next_episode_to_air"), dict) else None
    next_air = _parse_date(next_ep.get("air_date")) if next_ep else None

    last_ep = details.get("last_episode_to_air") if isinstance(details.get("last_episode_to_air"), dict) else None
    season_number = int(last_ep.get("season_number") or 0) if isinstance(last_ep, dict) else 0
    if season_number <= 0:
        seasons = details.get("seasons") if isinstance(details.get("seasons"), list) else []
        best = 0
        for s in seasons:
            if not isinstance(s, dict):
                continue
            try:
                n = int(s.get("season_number") or 0)
            except (TypeError, ValueError) as exc:
                logger.debug("tmdb_cache parse best season_number skipped: %s", exc)
                continue
            if n > best:
                best = n
        season_number = best

    weekdays: list[int] = []
    if season_number > 0:
        picked = None
        seasons_full = details.get("seasons_full") if isinstance(details.get("seasons_full"), list) else []
        for s in seasons_full:
            if not isinstance(s, dict):
                continue
            try:
                sn = int(s.get("season_number") or 0)
            except (TypeError, ValueError) as exc:
                logger.debug("tmdb_cache parse picked season_number skipped: %s", exc)
                continue
            if sn == int(season_number):
                picked = s
                break

        season = picked or {}
        if not season and "seasons_full_meta" not in details:
            season = client.get_tv_season(tv_id, season_number) or {}
        episodes = season.get("episodes") if isinstance(season.get("episodes"), list) else []
        air_dates: list[str] = []
        for ep in episodes:
            if not isinstance(ep, dict):
                continue
            ad = str(ep.get("air_date") or "").strip()
            if ad:
                air_dates.append(ad)
        air_dates.sort()
        for ad in air_dates[-10:]:
            d = parse_weekday(ad)
            if d is not None:
                weekdays.append(d)

    if next_air:
        weekdays.append(next_air.isoweekday())

    return _infer_weekdays_from_weekday_samples(weekdays, next_air=next_air)


def _extract_summary(details: dict[str, Any], *, media_type: MediaType) -> dict[str, Any]:
    if media_type == "movie":
        title = str(details.get("title") or "").strip() or None
        original = str(details.get("original_title") or "").strip() or None
        release_date = _pick_date(details.get("release_date"))
        return {
            "display_title": title,
            "original_title": original,
            "year": _pick_year(release_date),
            "status": str(details.get("status") or "").strip() or None,
            "release_date": release_date,
            "poster_path": _pick_date(details.get("poster_path")),
            "vote_average": details.get("vote_average"),
            "vote_count": details.get("vote_count"),
        }

    name = str(details.get("name") or "").strip() or None
    original_name = str(details.get("original_name") or "").strip() or None
    first_air_date = _pick_date(details.get("first_air_date"))
    last_air_date = _pick_date(details.get("last_air_date"))
    next_ep = details.get("next_episode_to_air") if isinstance(details.get("next_episode_to_air"), dict) else None
    next_episode_air_date = _pick_date(next_ep.get("air_date") if isinstance(next_ep, dict) else None)
    return {
        "display_title": name,
        "original_title": original_name,
        "year": _pick_year(first_air_date),
        "status": str(details.get("status") or "").strip() or None,
        "first_air_date": first_air_date,
        "last_air_date": last_air_date,
        "next_episode_air_date": next_episode_air_date,
        "poster_path": _pick_date(details.get("poster_path")),
        "vote_average": details.get("vote_average"),
        "vote_count": details.get("vote_count"),
    }


def _get_runtime_tmdb_config(db: Session) -> tuple[bool, str, str, str]:
    with isolated_short_session(db) as cfg_db:
        setting = cfg_db.get(TMDBSetting, DEFAULT_TMDB_SETTING_ID)
        if setting is not None:
            cfg_db.expunge(setting)
    if setting is None:
        setting = db.get(TMDBSetting, DEFAULT_TMDB_SETTING_ID)
    if setting is None:
        return False, "", "", ""
    cfg = get_tmdb_runtime_config(setting)
    api_key = str(cfg.get("api_key") or "").strip()
    if not api_key:
        return False, "", "", ""
    language = str(cfg.get("language") or "zh-CN").strip() or "zh-CN"
    poster_language = str(cfg.get("poster_language") or "zh-CN").strip() or "zh-CN"
    return True, api_key, language, poster_language


def _new_tmdb_client(*, api_key: str, language: str) -> TMDBClient:
    try:
        client = TMDBClient(api_key, language=language, raise_on_error=True)
    except TypeError:
        client = TMDBClient(api_key, language=language)
        client.raise_on_error = True
    return client


def _fetch_tmdb_detail_raw(
    client: TMDBClient,
    *,
    media_type: MediaType,
    tmdb_id: int,
    language: str,
    poster_language: str,
    deadline: float | None = None,
) -> tuple[dict[str, Any] | None, list[int], list[int]]:
    with tmdb_request_budget(12.0, deadline=deadline, cancel_event=current_flight_cancel_event()) as deadline:
        return _fetch_detail_with_budget(client, media_type, tmdb_id, language, poster_language, deadline)


def _rate_limit_delay(exc):
    status, retry = _extract_upstream_status_and_retry(exc)
    return (retry or 60.0) if status == 429 else None


def _valid_season(data, sn, expected=None):
    if not isinstance(data, dict) or type(data.get("season_number")) is not int or data["season_number"] != sn:
        return False
    episodes = data.get("episodes")
    if not isinstance(episodes, list) or (expected is not None and len(episodes) != expected):
        return False
    numbers = set()
    for ep in episodes:
        if not isinstance(ep, dict) or ep.get("season_number", sn) != sn:
            return False
        number = ep.get("episode_number")
        if type(number) is not int or number <= 0 or number in numbers:
            return False
        numbers.add(number)
    return True


def _merge_previous_seasons(details, row, client, tmdb_id, weekdays, episode_days):
    if not row or "seasons_full_meta" not in details:
        return details, weekdays, episode_days
    old = _load_json(row.payload_json)
    if not isinstance(old, dict) or not isinstance(old.get("seasons_full"), list):
        return details, weekdays, episode_days
    merged = {s["season_number"]: s for s in details["seasons_full"]}
    stale = []
    for season in old["seasons_full"]:
        sn = season.get("season_number") if isinstance(season, dict) else None
        if type(sn) is not int or not _valid_season(season, sn):
            continue
        if sn not in merged or len(merged[sn]["episodes"]) < len(season["episodes"]):
            merged[sn] = season
            stale.append(sn)
    if stale:
        # Single-flight 的结果可能由其他调用方共享，不就地改写。
        failed = sorted(set(details["failed_seasons"]) | set(stale))
        meta = dict(details["seasons_full_meta"], complete=False, failed=failed, stale=sorted(stale))
        details = dict(details, seasons_full=[merged[n] for n in sorted(merged)], seasons_complete=False,
                       failed_seasons=failed, stale_seasons=sorted(stale), seasons_full_meta=meta)
        weekdays = infer_tv_update_weekdays(tmdb_id, details, client)
        episode_days = infer_tv_episode_weekdays_from_details(details)
    return details, weekdays, episode_days


def _fetch_detail_with_budget(client, media_type, tmdb_id, language, poster_language, deadline):
    if media_type == "movie":
        details = client.get_movie_details(tmdb_id)
    else:
        details = client.get_tv_details(tmdb_id)
    if not details:
        return None, [], []

    details = dict(details)
    retry_after = None
    if poster_language == "original" and time.monotonic() < deadline:
        original_language = str(details.get("original_language") or "")
        if original_language == "zh":
            original_language = "zh-CN"
        if original_language and original_language != language:
            try:
                fetch = client.get_movie_details if media_type == "movie" else client.get_tv_details
                alt = fetch(tmdb_id, language=original_language)
                if alt and alt.get("poster_path"):
                    details["poster_path"] = alt.get("poster_path")
            except Exception as exc:
                retry_after = _rate_limit_delay(exc)
                logger.debug("TMDB 原语言海报获取失败: %s", type(exc).__name__)

    update_weekdays: list[int] = []
    episode_weekdays: list[int] = []
    if media_type == "tv":
        seasons = details.get("seasons") if isinstance(details.get("seasons"), list) else []
        expected_counts = {s["season_number"]: s.get("episode_count") for s in seasons
                           if isinstance(s, dict) and type(s.get("season_number")) is int and s["season_number"] >= 0}
        season_numbers = sorted(expected_counts)

        seasons_full: list[dict[str, Any]] = []
        failed: list[int] = []
        for index, sn in enumerate(season_numbers):
            if retry_after is not None or deadline - time.monotonic() < 1:
                failed.extend(season_numbers[index:])
                break
            try:
                check_tmdb_active(deadline)
                season = client.get_tv_season(tmdb_id, sn)
            except Exception as exc:
                logger.warning("TMDB %s 第 %s 季拉取失败: %s", tmdb_id, sn, type(exc).__name__)
                retry_after = _rate_limit_delay(exc)
                season = None
            if time.monotonic() <= deadline and _valid_season(season, sn, expected_counts[sn]):
                seasons_full.append(season)
            else:
                failed.append(sn)
        expected = details.get("number_of_seasons")
        complete = bool(season_numbers) and not failed and len(season_numbers) == len(seasons)
        if isinstance(expected, int) and expected > sum(sn > 0 for sn in season_numbers):
            complete = False
        last_ep = details.get("last_episode_to_air")
        if isinstance(last_ep, dict) and type(last_ep.get("season_number")) is int and last_ep["season_number"] > 0:
            if last_ep["season_number"] not in expected_counts:
                complete = False
        details["seasons_full"] = seasons_full
        details["failed_seasons"] = failed
        details["seasons_complete"] = complete
        details["seasons_full_meta"] = {
            "expected": len(season_numbers), "fetched": len(seasons_full), "failed": failed, "complete": complete,
        }
        update_weekdays = infer_tv_update_weekdays(tmdb_id, details, client)
        episode_weekdays = infer_tv_episode_weekdays_from_details(details)
    result = details, update_weekdays, episode_weekdays
    if retry_after is not None:
        raise TmdbPartialRateLimit(result, retry_after)
    return result


def _fetch_tmdb_detail(
    client: TMDBClient,
    *,
    media_type: MediaType,
    tmdb_id: int,
    language: str,
    poster_language: str,
    deadline_mono: float | None = None,
) -> tuple[dict[str, Any] | None, list[int], list[int]]:
    req_key = f"detail:{media_type}:{int(tmdb_id)}:{language}:{poster_language}"
    deadline = time.monotonic() + 12.0
    if deadline_mono is not None:
        deadline = min(deadline, deadline_mono)
        check_tmdb_active(deadline)
    try:
        return outbound_probe_coordinator.execute(
            domain="tmdb", source_key="tmdb", request_key=req_key, single_flight=True,
            timeout_seconds=deadline - time.monotonic(),
            fn=lambda: _fetch_tmdb_detail_raw(
                client, media_type=media_type, tmdb_id=tmdb_id, language=language,
                poster_language=poster_language, deadline=deadline,
            ),
        )
    except TmdbPartialRateLimit as exc:
        return exc.partial_detail


def _attach_detail_status(
    row: TMDBMediaCache,
    *,
    status: str,
    error: str | None = None,
    exc: BaseException | None = None,
) -> TMDBMediaCache:
    setattr(row, "_detail_status", status)
    setattr(row, "_detail_error", error)
    setattr(row, "_detail_exc", exc)
    return row


def _make_ephemeral_status_row(
    *,
    media_type: MediaType,
    tmdb_id: int,
    language: str,
    poster_language: str,
    status: str,
    error: str | None = None,
    exc: BaseException | None = None,
    fail_count: int = 0,
    fetched_at: datetime | None = None,
) -> TMDBMediaCache:
    row = TMDBMediaCache(
        media_type=media_type,
        tmdb_id=tmdb_id,
        language=language,
        poster_language=poster_language,
        fail_count=fail_count,
        last_error=error,
        fetched_at=fetched_at,
    )
    return _attach_detail_status(row, status=status, error=error, exc=exc)


def classify_tmdb_detail_result(
    configured: bool,
    details: dict[str, Any] | None,
    row: Any,
) -> tuple[str, str | None, BaseException | None]:
    """区分 TMDB 详情查询终态：unconfigured / ok / upstream_error / busy / not_found。

    仅当 TMDB 已配置、返回空详情，且明确确认 404（fail_count==0、last_error 为空、未处于刷新锁忙状态）时
    才判定为 `not_found`；任何 429/5xx/熔断/刷新锁冲突/DB 锁错一律归为 `upstream_error` 或 `busy`。
    """
    if not configured:
        return "unconfigured", None, None
    if isinstance(details, dict) and details:
        return "ok", None, None
    if row is None:
        # 兼容既有单测 stub 返回 `(True, None, None, None, None)` 表示 404；真实 tmdb_cache 遇错必返带状态 row
        return "not_found", None, None

    explicit_status = str(getattr(row, "_detail_status", "") or "").strip().lower()
    explicit_err = getattr(row, "_detail_error", None)
    explicit_exc = getattr(row, "_detail_exc", None)
    if explicit_status == "upstream_error":
        err_msg = str(explicit_err or getattr(row, "last_error", None) or "TMDB 上游异常").strip()
        return "upstream_error", err_msg, explicit_exc if isinstance(explicit_exc, BaseException) else None
    if explicit_status == "busy":
        err_msg = str(explicit_err or getattr(row, "last_error", None) or "TMDB 详情刷新忙，请稍后重试").strip()
        return "busy", err_msg, explicit_exc if isinstance(explicit_exc, BaseException) else None
    if explicit_status == "not_found":
        return "not_found", None, None

    fail_count = int(getattr(row, "fail_count", 0) or 0)
    last_error = str(getattr(row, "last_error", None) or "").strip()
    if fail_count > 0 or last_error:
        return "upstream_error", last_error or "TMDB 上游异常", explicit_exc if isinstance(explicit_exc, BaseException) else None
    if bool(getattr(row, "refresh_in_progress", False)):
        return "busy", "TMDB 详情正在刷新中，请稍后重试", None
    if getattr(row, "fetched_at", None) is not None:
        return "not_found", None, None
    return "busy", "TMDB 详情缓存尚未完成首次拉取", None


def _get_cache_row(db: Session, *, media_type: MediaType, tmdb_id: int, language: str, poster_language: str) -> TMDBMediaCache | None:
    return (
        db.execute(
            select(TMDBMediaCache).where(
                TMDBMediaCache.media_type == media_type,
                TMDBMediaCache.tmdb_id == tmdb_id,
                TMDBMediaCache.language == language,
                TMDBMediaCache.poster_language == poster_language,
            )
        )
        .scalars()
        .first()
    )


def _try_acquire_refresh_lock(db: Session, *, row_id: int, now: datetime) -> bool:
    from app.db.session import with_db_retry

    deadline = now - _lock_timeout
    stmt = (
        update(TMDBMediaCache)
        .where(
            TMDBMediaCache.id == row_id,
            or_(
                TMDBMediaCache.refresh_in_progress.is_(False),
                TMDBMediaCache.refresh_started_at.is_(None),
                TMDBMediaCache.refresh_started_at < deadline,
            ),
        )
        .values(refresh_in_progress=True, refresh_started_at=now)
    )

    def _op() -> bool:
        res = db.execute(stmt)
        acquired = bool(getattr(res, "rowcount", 0))
        if acquired:
            db.commit()
        return acquired

    return with_db_retry(db, _op, attempts=4, base_delay=0.2, module="tmdb_cache", action="acquire_lock")


def _release_refresh_lock(db: Session, *, row_id: int) -> None:
    from app.db.session import with_db_retry

    def _op() -> None:
        db.execute(
            update(TMDBMediaCache)
            .where(TMDBMediaCache.id == row_id)
            .values(refresh_in_progress=False, refresh_started_at=None)
        )
        db.commit()

    with_db_retry(db, _op, attempts=4, base_delay=0.2, module="tmdb_cache", action="release_lock")


def _decode_row_payload(row: TMDBMediaCache, *, media_type: MediaType) -> tuple[dict[str, Any] | None, list[int], list[int]]:
    payload = _load_json(row.payload_json)
    stored = _load_json(row.update_weekdays_json) if row.update_weekdays_json else None
    update_weekdays = stored if isinstance(stored, list) else []
    episode_weekdays = (
        infer_tv_episode_weekdays_from_details(payload) if isinstance(payload, dict) and media_type == "tv" else []
    )
    return (payload if isinstance(payload, dict) else None), update_weekdays, episode_weekdays


def _fetch_detail_without_db_write(
    db: Session,
    *,
    media_type: MediaType,
    tmdb_id: int,
    language: str,
    poster_language: str,
    force: bool,
    now: datetime,
) -> tuple[TMDBMediaCache | None, dict[str, Any] | None, list[int], list[int]]:
    """SQLite 调用方已持有写锁时的无自锁旁路：只读缓存，未命中则直拉 TMDB 并返回带准确终态的临时行。"""
    from app.core.net_safety import mask_secrets

    existing_row: TMDBMediaCache | None = None
    try:
        with isolated_short_session(db) as read_db:
            existing_row = _get_cache_row(
                read_db,
                media_type=media_type,
                tmdb_id=tmdb_id,
                language=language,
                poster_language=poster_language,
            )
            if existing_row is not None:
                read_db.expunge(existing_row)
    except SQLAlchemyError as exc:
        logger.debug("tmdb_cache lock-bypass read skipped %s:%s -> %s", media_type, tmdb_id, exc)
        existing_row = None

    if existing_row is not None and not force and existing_row.expires_at is not None and existing_row.expires_at > now and existing_row.payload_json:
        payload, update_weekdays, episode_weekdays = _decode_row_payload(existing_row, media_type=media_type)
        if isinstance(payload, dict):
            _attach_detail_status(existing_row, status="ok")
            return existing_row, payload, update_weekdays, episode_weekdays

    configured, api_key, _, _ = _get_runtime_tmdb_config(db)
    if not configured:
        return existing_row, None, [], []
    client = _new_tmdb_client(api_key=api_key, language=language)
    try:
        details, update_weekdays, episode_weekdays = _fetch_tmdb_detail(
            client, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language,
            deadline_mono=db.info.get("identify_deadline_mono"),
        )
        if details is None:
            nf_row = _make_ephemeral_status_row(
                media_type=media_type,
                tmdb_id=tmdb_id,
                language=language,
                poster_language=poster_language,
                status="not_found",
                fail_count=0,
                fetched_at=now,
            )
            return nf_row, None, [], []
        details, update_weekdays, episode_weekdays = _merge_previous_seasons(
            details, existing_row, client, tmdb_id, update_weekdays, episode_weekdays
        )
        summary = _extract_summary(details, media_type=media_type)
        ok_row = TMDBMediaCache(
            media_type=media_type,
            tmdb_id=tmdb_id,
            language=language,
            poster_language=poster_language,
            payload_json=_dump_json(details),
            update_weekdays_json=_dump_json(update_weekdays),
            fetched_at=now,
            expires_at=compute_expires_at(details, media_type=media_type, now=now, fail_count=0),
            fail_count=0,
            last_error=None,
            refresh_in_progress=False,
            refresh_started_at=None,
            **summary,
        )
        _attach_detail_status(ok_row, status="ok")
        return ok_row, details, update_weekdays, episode_weekdays
    except Exception as e:
        masked_err = mask_secrets(str(e))[:1000]
        if existing_row is not None and existing_row.payload_json:
            payload, update_weekdays, episode_weekdays = _decode_row_payload(existing_row, media_type=media_type)
            if isinstance(payload, dict):
                _attach_detail_status(existing_row, status="ok", error=masked_err, exc=e)
                return existing_row, payload, update_weekdays, episode_weekdays
        err_row = _make_ephemeral_status_row(
            media_type=media_type,
            tmdb_id=tmdb_id,
            language=language,
            poster_language=poster_language,
            status="upstream_error",
            error=masked_err,
            exc=e,
            fail_count=1,
        )
        return err_row, None, [], []


def refresh_tmdb_detail_sync(
    db: Session,
    *,
    media_type: MediaType,
    tmdb_id: int,
    language: str,
    poster_language: str,
    force: bool = False,
) -> tuple[TMDBMediaCache | None, dict[str, Any] | None, list[int], list[int]]:
    from app.core.net_safety import mask_secrets
    from app.db.session import with_db_retry

    now = _now()
    if sqlite_session_holds_write_lock(db):
        return _fetch_detail_without_db_write(
            db,
            media_type=media_type,
            tmdb_id=tmdb_id,
            language=language,
            poster_language=poster_language,
            force=force,
            now=now,
        )

    row_id: int | None = None

    # 短会话 #1：确保缓存行存在并检查未过期缓存（严禁对调用方 db 执行 commit/rollback）
    with isolated_short_session(db) as init_db:
        row = _get_cache_row(init_db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language)
        if row is None:
            try:
                row = TMDBMediaCache(
                    media_type=media_type,
                    tmdb_id=tmdb_id,
                    language=language,
                    poster_language=poster_language,
                )
                init_db.add(row)
                init_db.commit()
            except SQLAlchemyError as exc:
                logger.debug("tmdb_cache insert race/lock skipped %s:%s -> %s", media_type, tmdb_id, exc)
                try:
                    init_db.rollback()
                except Exception as rb_exc:
                    logger.debug("tmdb_cache init rollback skipped: %s", rb_exc)
                try:
                    row = _get_cache_row(
                        init_db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language
                    )
                except SQLAlchemyError as sel_exc:
                    logger.debug("tmdb_cache re-select skipped %s:%s -> %s", media_type, tmdb_id, sel_exc)
                    row = None
                if row is None:
                    err_row = _make_ephemeral_status_row(
                        media_type=media_type,
                        tmdb_id=tmdb_id,
                        language=language,
                        poster_language=poster_language,
                        status="busy",
                        error=mask_secrets(str(exc))[:500],
                        exc=exc,
                    )
                    return err_row, None, [], []

        if not force and row.expires_at is not None and row.expires_at > now and row.payload_json:
            payload, update_weekdays, episode_weekdays = _decode_row_payload(row, media_type=media_type)
            init_db.expunge(row)
            _attach_detail_status(row, status="ok" if isinstance(payload, dict) else "busy")
            return row, payload, update_weekdays, episode_weekdays

        row_id = int(row.id)
        init_db.expunge(row)

    configured, api_key, _, _ = _get_runtime_tmdb_config(db)
    if not configured:
        return row, None, [], []
    client = _new_tmdb_client(api_key=api_key, language=language)

    # 短会话 #2：抢占行级刷新锁并立即提交释放连接，绝不在写事务内做 TMDB 网络 I/O
    try:
        with isolated_short_session(db) as lock_db:
            acquired = _try_acquire_refresh_lock(lock_db, row_id=row_id, now=now)
            if not acquired:
                cur_row = lock_db.get(TMDBMediaCache, row_id)
                if cur_row is None:
                    err_row = _make_ephemeral_status_row(
                        media_type=media_type,
                        tmdb_id=tmdb_id,
                        language=language,
                        poster_language=poster_language,
                        status="busy",
                        error="TMDB 详情正在刷新中，请稍后重试",
                    )
                    return err_row, None, [], []
                payload, update_weekdays, episode_weekdays = _decode_row_payload(cur_row, media_type=media_type)
                lock_db.expunge(cur_row)
                if isinstance(payload, dict):
                    _attach_detail_status(cur_row, status="ok")
                    return cur_row, payload, update_weekdays, episode_weekdays
                _attach_detail_status(cur_row, status="busy", error="TMDB 详情正在刷新中，请稍后重试")
                return cur_row, None, [], []
    except SQLAlchemyError as lock_exc:
        masked_lock_err = mask_secrets(str(lock_exc))[:500]
        logger.warning("tmdb_cache acquire lock failed %s:%s -> %s", media_type, tmdb_id, masked_lock_err)
        err_row = _make_ephemeral_status_row(
            media_type=media_type,
            tmdb_id=tmdb_id,
            language=language,
            poster_language=poster_language,
            status="busy",
            error=masked_lock_err,
            exc=lock_exc,
        )
        return err_row, None, [], []

    lock_released = False
    try:
        details, update_weekdays, episode_weekdays = _fetch_tmdb_detail(
            client, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language
        )

        if details is None:
            # 确认 HTTP 404：单条原子 UPDATE 同时写回 404 终态并释放刷新锁
            exp_404 = compute_expires_at({}, media_type=media_type, now=now, fail_count=0)
            with isolated_short_session(db) as write_db:
                def _write_not_found() -> None:
                    write_db.execute(
                        update(TMDBMediaCache)
                        .where(TMDBMediaCache.id == row_id)
                        .values(
                            last_error=None,
                            fail_count=0,
                            fetched_at=now,
                            expires_at=exp_404,
                            refresh_in_progress=False,
                            refresh_started_at=None,
                        )
                    )
                    write_db.commit()

                with_db_retry(write_db, _write_not_found, attempts=4, base_delay=0.2, module="tmdb_cache", action="write_404")
                lock_released = True
                saved_row = write_db.get(TMDBMediaCache, row_id)
                if saved_row is not None:
                    write_db.expunge(saved_row)
                    _attach_detail_status(saved_row, status="not_found")
                    return saved_row, None, [], []
            nf_row = _make_ephemeral_status_row(
                media_type=media_type,
                tmdb_id=tmdb_id,
                language=language,
                poster_language=poster_language,
                status="not_found",
                fail_count=0,
                fetched_at=now,
            )
            return nf_row, None, [], []

        # 成功拿到详情：在单次 with_db_retry 闭包内以单条 UPDATE 原子写入 payload_json + 摘要 + 解锁
        details, update_weekdays, episode_weekdays = _merge_previous_seasons(
            details, row, client, tmdb_id, update_weekdays, episode_weekdays
        )
        summary = _extract_summary(details, media_type=media_type)
        update_values: dict[str, Any] = {
            "payload_json": _dump_json(details),
            "update_weekdays_json": _dump_json(update_weekdays),
            "fetched_at": now,
            "expires_at": compute_expires_at(details, media_type=media_type, now=now, fail_count=0),
            "fail_count": 0,
            "last_error": None,
            "refresh_in_progress": False,
            "refresh_started_at": None,
            **summary,
        }
        with isolated_short_session(db) as write_db:
            def _write_ok() -> None:
                write_db.execute(
                    update(TMDBMediaCache)
                    .where(TMDBMediaCache.id == row_id)
                    .values(**update_values)
                )
                write_db.commit()

            with_db_retry(write_db, _write_ok, attempts=4, base_delay=0.2, module="tmdb_cache", action="write_detail")
            lock_released = True
            saved_row = write_db.get(TMDBMediaCache, row_id)
            if saved_row is not None:
                write_db.expunge(saved_row)
                _attach_detail_status(saved_row, status="ok")
                return saved_row, details, update_weekdays, episode_weekdays
        return None, details, update_weekdays, episode_weekdays
    except Exception as e:
        masked_err = mask_secrets(str(e))[:1000]
        saved_row: TMDBMediaCache | None = None
        try:
            with isolated_short_session(db) as err_db:
                def _write_err() -> None:
                    cur = err_db.get(TMDBMediaCache, row_id)
                    next_fail = int(getattr(cur, "fail_count", 0) or 0) + 1
                    next_exp = compute_expires_at({}, media_type=media_type, now=now, fail_count=next_fail)
                    err_db.execute(
                        update(TMDBMediaCache)
                        .where(TMDBMediaCache.id == row_id)
                        .values(
                            fail_count=next_fail,
                            last_error=masked_err,
                            expires_at=next_exp,
                            refresh_in_progress=False,
                            refresh_started_at=None,
                        )
                    )
                    err_db.commit()

                with_db_retry(err_db, _write_err, attempts=4, base_delay=0.2, module="tmdb_cache", action="write_error")
                lock_released = True
                saved_row = err_db.get(TMDBMediaCache, row_id)
                if saved_row is not None:
                    err_db.expunge(saved_row)
        except Exception as db_exc:
            logger.warning("tmdb_cache write error state failed %s:%s -> %s", media_type, tmdb_id, mask_secrets(str(db_exc)))

        if saved_row is None:
            err_row = _make_ephemeral_status_row(
                media_type=media_type,
                tmdb_id=tmdb_id,
                language=language,
                poster_language=poster_language,
                status="upstream_error",
                error=masked_err,
                exc=e,
                fail_count=1,
            )
            return err_row, None, [], []

        payload, update_weekdays, episode_weekdays = _decode_row_payload(saved_row, media_type=media_type)
        _attach_detail_status(
            saved_row,
            status="ok" if isinstance(payload, dict) else "upstream_error",
            error=masked_err,
            exc=e,
        )
        return saved_row, payload, update_weekdays, episode_weekdays
    finally:
        if not lock_released and row_id is not None:
            try:
                with isolated_short_session(db) as rel_db:
                    _release_refresh_lock(rel_db, row_id=row_id)
            except Exception as rel_exc:
                logger.debug("tmdb_cache finalize unlock skipped row_id=%s: %s", row_id, rel_exc)


def _refresh_tmdb_detail_background(media_type: MediaType, tmdb_id: int, language: str, poster_language: str) -> None:
    with SessionLocal() as db:
        row = _get_cache_row(db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language)
        if row is None:
            refresh_tmdb_detail_sync(db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language, force=True)
            db.commit()
            return
        refresh_tmdb_detail_sync(db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language, force=True)
        db.commit()


def trigger_refresh_async(db: Session, *, media_type: MediaType, tmdb_id: int, language: str, poster_language: str) -> None:
    row = _get_cache_row(db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language)
    if row is None:
        return
    now = _now()
    if row.refresh_in_progress and row.refresh_started_at and row.refresh_started_at > (now - _lock_timeout):
        return
    try:
        background_job_manager.submit(
            "tmdb_refresh",
            lambda _ctx: _refresh_tmdb_detail_background(media_type, tmdb_id, language, poster_language),
            name=f"TMDB 缓存刷新:{media_type}:{tmdb_id}",
            dedup_key=f"{media_type}:{tmdb_id}:{language}:{poster_language}",
            max_concurrency=4,
            stoppable=False,
        )
    except RuntimeError as exc:
        logger.debug("trigger_refresh_async skipped during shutdown: %s", exc)


def fetch_tmdb_detail_lightweight(
    db: Session,
    *,
    media_type: MediaType,
    tmdb_id: int,
) -> dict[str, Any] | None:
    """轻量获取单条 TMDB 详情与别名表（仅 1 次 /movie|/tv 请求，绝不遍历拉取 TV 全部季详情，防别名核验请求放大）。"""
    configured, api_key, language, poster_language = _get_runtime_tmdb_config(db)
    if not configured:
        return None
    cached_payload: dict[str, Any] | None = None
    try:
        with isolated_short_session(db) as rdb:
            row = _get_cache_row(
                rdb,
                media_type=media_type,
                tmdb_id=int(tmdb_id),
                language=language,
                poster_language=poster_language,
            )
            if row is not None and row.payload_json:
                parsed = _load_json(row.payload_json)
                if isinstance(parsed, dict):
                    cached_payload = parsed
    except SQLAlchemyError as exc:
        logger.debug("fetch_tmdb_detail_lightweight cache read skipped %s:%s -> %s", media_type, tmdb_id, exc)

    if isinstance(cached_payload, dict) and (
        "alternative_titles" in cached_payload or "translations" in cached_payload
    ):
        return cached_payload

    client = _new_tmdb_client(api_key=api_key, language=language)
    req_key = f"light:{media_type}:{int(tmdb_id)}:{language}"
    try:
        det = outbound_probe_coordinator.execute(
            domain="tmdb",
            source_key="tmdb",
            request_key=req_key,
            single_flight=True,
            fn=lambda: (
                client.get_movie_details(int(tmdb_id))
                if media_type == "movie"
                else client.get_tv_details(int(tmdb_id))
            ),
        )
        if isinstance(det, dict) and det:
            return det
    except Exception as exc:
        logger.debug("fetch_tmdb_detail_lightweight remote skipped %s:%s -> %s", media_type, tmdb_id, exc)
    return cached_payload


def get_tmdb_detail_cached(
    db: Session,
    *,
    media_type: MediaType,
    tmdb_id: int,
    force_refresh: bool = False,
    read_only: bool = False,
) -> tuple[bool, dict[str, Any] | None, list[int], list[int], TMDBMediaCache | None]:
    configured, _, language, poster_language = _get_runtime_tmdb_config(db)
    if not configured:
        return False, None, [], [], None

    now = _now()
    if read_only:
        # 只读预览允许临时拉取详情，绝不触碰访问时间、刷新锁或后台队列。
        row, details, weekdays, episode_days = _fetch_detail_without_db_write(
            db, media_type=media_type, tmdb_id=tmdb_id, language=language,
            poster_language=poster_language, force=force_refresh, now=now,
        )
        return True, details, weekdays, episode_days, row
    row: TMDBMediaCache | None = None
    with isolated_short_session(db) as read_db:
        row = _get_cache_row(read_db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language)
        if row is not None:
            read_db.expunge(row)
    if row is None and not db.info.get("short_worker_reads"):
        row = _get_cache_row(db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language)
    if row is not None:
        should_touch = _should_schedule_last_accessed_touch(current_value=getattr(row, "last_accessed_at", None), accessed_at=now)
        if should_touch:
            _schedule_last_accessed_at_touch(row_id=int(getattr(row, "id", 0) or 0), accessed_at=now)
        if force_refresh:
            row2, details, update_weekdays, episode_weekdays = refresh_tmdb_detail_sync(
                db,
                media_type=media_type,
                tmdb_id=tmdb_id,
                language=language,
                poster_language=poster_language,
                force=True,
            )
            return True, details, update_weekdays, episode_weekdays, row2
        if row.expires_at is not None and row.expires_at > now and row.payload_json:
            payload, update_weekdays, episode_weekdays = _decode_row_payload(row, media_type=media_type)
            if isinstance(payload, dict):
                _attach_detail_status(row, status="ok")
                return True, payload, update_weekdays, episode_weekdays, row
        if row.payload_json:
            trigger_refresh_async(db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language)
            payload, update_weekdays, episode_weekdays = _decode_row_payload(row, media_type=media_type)
            if isinstance(payload, dict):
                _attach_detail_status(row, status="ok")
                return True, payload, update_weekdays, episode_weekdays, row

    row2, details, update_weekdays, episode_weekdays = refresh_tmdb_detail_sync(
        db,
        media_type=media_type,
        tmdb_id=tmdb_id,
        language=language,
        poster_language=poster_language,
        force=True,
    )
    return True, details, update_weekdays, episode_weekdays, row2


def refresh_linked_tasks(
    db: Session,
    *,
    enabled_only: bool = True,
    max_items: int = 200,
    force: bool = True,
) -> dict[str, int]:
    configured, _, language, poster_language = _get_runtime_tmdb_config(db)
    if not configured:
        return {"configured": 0, "targets": 0, "refreshed": 0}

    stmt = select(Task.tmdb_media_type, Task.tmdb_id).where(Task.tmdb_id.is_not(None))
    if enabled_only:
        stmt = stmt.where(Task.enabled.is_(True))
    pairs = db.execute(stmt).all()

    targets: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for mt, tid in pairs:
        t = str(mt or "").strip().lower()
        if t not in ("movie", "tv"):
            continue
        if tid is None:
            continue
        key = (t, int(tid))
        if key in seen:
            continue
        seen.add(key)
        targets.append(key)

    refreshed = 0
    for t, tid in targets[: max(0, int(max_items))]:
        row, _, _, _ = refresh_tmdb_detail_sync(
            db,
            media_type=t,  # type: ignore[arg-type]
            tmdb_id=tid,
            language=language,
            poster_language=poster_language,
            force=force,
        )
        if row is not None:
            refreshed += 1
    return {"configured": 1, "targets": len(targets), "refreshed": refreshed}


def refresh_expired_cache(
    db: Session,
    *,
    max_items: int = 200,
    force: bool = True,
) -> dict[str, int]:
    configured, _, language, poster_language = _get_runtime_tmdb_config(db)
    if not configured:
        return {"configured": 0, "targets": 0, "refreshed": 0}

    now = _now()
    rows = (
        db.execute(
            select(TMDBMediaCache)
            .where(
                TMDBMediaCache.language == language,
                TMDBMediaCache.poster_language == poster_language,
                or_(TMDBMediaCache.expires_at.is_(None), TMDBMediaCache.expires_at <= now),
            )
            # MySQL 不支持 NULLS FIRST，用 IS NULL 降序前置实现同语义（NULL 最先）
            .order_by(TMDBMediaCache.expires_at.is_(None).desc(), TMDBMediaCache.expires_at.asc())
            .limit(max(1, int(max_items)))
        )
        .scalars()
        .all()
    )

    refreshed = 0
    for row in rows:
        r, _, _, _ = refresh_tmdb_detail_sync(
            db,
            media_type=row.media_type,  # type: ignore[arg-type]
            tmdb_id=int(row.tmdb_id),
            language=language,
            poster_language=poster_language,
            force=force,
        )
        if r is not None:
            refreshed += 1
    return {"configured": 1, "targets": len(rows), "refreshed": refreshed}


def purge_cold_cache(db: Session, *, retention_days: int = 60) -> int:
    cutoff = _now() - timedelta(days=max(1, int(retention_days)))
    referenced = exists(
        select(1).where(and_(Task.tmdb_id == TMDBMediaCache.tmdb_id, Task.tmdb_media_type == TMDBMediaCache.media_type))
    )
    stmt = delete(TMDBMediaCache).where(
        TMDBMediaCache.last_accessed_at.is_not(None),
        TMDBMediaCache.last_accessed_at < cutoff,
        ~referenced,
    )
    res = db.execute(stmt)
    return int(getattr(res, "rowcount", 0) or 0)


def list_cache(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 20,
    media_type: str | None = None,
    q: str | None = None,
    status: str | None = None,
    expired_only: bool = False,
) -> tuple[bool, int, str, str, list[TMDBMediaCache]]:
    configured, _, language, poster_language = _get_runtime_tmdb_config(db)
    if not configured:
        return False, 0, language, poster_language, []

    p = max(1, int(page))
    ps = max(1, min(200, int(page_size)))
    conds: list[Any] = [
        TMDBMediaCache.language == language,
        TMDBMediaCache.poster_language == poster_language,
    ]

    mt = str(media_type or "").strip().lower()
    if mt in ("movie", "tv"):
        conds.append(TMDBMediaCache.media_type == mt)

    s = str(status or "").strip()
    if s:
        conds.append(TMDBMediaCache.status == s)

    keyword = str(q or "").strip()
    if keyword:
        like = f"%{keyword}%"
        conds.append(or_(TMDBMediaCache.display_title.ilike(like), TMDBMediaCache.original_title.ilike(like)))

    if expired_only:
        now = _now()
        conds.append(or_(TMDBMediaCache.expires_at.is_(None), TMDBMediaCache.expires_at <= now))

    total = int(db.execute(select(func.count(TMDBMediaCache.id)).where(*conds)).scalar() or 0)
    if total == 0:
        return True, 0, language, poster_language, []

    page_ids = list(
        db.execute(
            select(TMDBMediaCache.id)
            .where(*conds)
            .order_by(
                TMDBMediaCache.expires_at.is_(None).desc(),
                TMDBMediaCache.expires_at.asc(),
                TMDBMediaCache.id.desc(),
            )
            .offset((p - 1) * ps)
            .limit(ps)
        )
        .scalars()
        .all()
    )
    if not page_ids:
        return True, total, language, poster_language, []

    from sqlalchemy.orm import defer

    fetched = (
        db.execute(
            select(TMDBMediaCache)
            .where(TMDBMediaCache.id.in_(page_ids))
            .options(
                defer(TMDBMediaCache.payload_json),
                defer(TMDBMediaCache.update_weekdays_json),
            )
        )
        .scalars()
        .all()
    )
    row_by_id = {row.id: row for row in fetched}
    rows = [row_by_id[rid] for rid in page_ids if rid in row_by_id]
    return True, total, language, poster_language, rows


def set_ttl_seconds(db: Session, *, media_type: MediaType, tmdb_id: int, ttl_seconds: int) -> tuple[bool, TMDBMediaCache | None]:
    configured, _, language, poster_language = _get_runtime_tmdb_config(db)
    if not configured:
        return False, None
    row = _get_cache_row(db, media_type=media_type, tmdb_id=tmdb_id, language=language, poster_language=poster_language)
    if row is None:
        return True, None
    now = _now()
    row.expires_at = now + timedelta(seconds=max(60, int(ttl_seconds)))
    db.flush()
    return True, row


def get_cache_entry(
    db: Session,
    *,
    media_type: str,
    tmdb_id: int,
    language: str,
    poster_language: str,
) -> TMDBMediaCache | None:
    return (
        db.execute(
            select(TMDBMediaCache).where(
                TMDBMediaCache.media_type == str(media_type),
                TMDBMediaCache.tmdb_id == int(tmdb_id),
                TMDBMediaCache.language == str(language),
                TMDBMediaCache.poster_language == str(poster_language),
            )
        )
        .scalars()
        .first()
    )


def delete_cache_item(db: Session, *, media_type: MediaType, tmdb_id: int) -> tuple[bool, int]:
    configured, _, language, poster_language = _get_runtime_tmdb_config(db)
    if not configured:
        return False, 0
    stmt = delete(TMDBMediaCache).where(
        TMDBMediaCache.media_type == media_type,
        TMDBMediaCache.tmdb_id == tmdb_id,
        TMDBMediaCache.language == language,
        TMDBMediaCache.poster_language == poster_language,
    )
    res = db.execute(stmt)
    return True, int(getattr(res, "rowcount", 0) or 0)
