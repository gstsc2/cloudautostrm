"""115 单集漏集补全：配置校验、适用边界判定、权威缺口计算、单集候选校验与洗版移交评估。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
import hashlib
import json
import logging
import math
import posixpath
import re
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from sqlalchemy import event, select, update as sa_update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.models.tmdb_media_cache import TMDBMediaCache
from app.services.canonical_episode_slot import verified_pairs
from app.services.drama_content_guard import evaluate_share_content_mismatch
from app.services.drama_cross_progress import filter_sources
from app.services.drama_episode_slot import is_sample_filename, resolve_unified_episode_slot
from app.services.drama_gap_fill_library import (
    GapFillBatchContext,
    build_gap_fill_batch_context,
    query_strm_manifest_confirmed_episodes as _query_strm_manifest_confirmed_episodes,
    query_strm_scraped_confirmed_episodes as _query_strm_scraped_confirmed_episodes,
)
from app.services.drama_progress_index import MAIN_CONTENT_VARIANT, normalize_content_variant
from app.services.drama_quality_policy import (
    EffectiveQualityPolicy,
    MediaQualityInfo,
    QUALITY_LABEL_TO_RANK,
    VALID_QUALITIES,
    parse_media_quality,
    resolve_effective_quality_policy,
    resolve_local_timezone,
    resolve_task_content_profile,
)
from app.services.drama_slot_v2_store import query_slots
from app.services.drama_update_progress import (
    _episode_floor,
    _parse_air_date,
)
from app.services.library_episode_dedup import extract_episode_signature
from app.services.media_parser import parse_media_path
from app.services.media_parser.types import is_video_filename
from app.services.system_settings import get_drama_quality_policy
from app.services.task_savepath_snapshot import is_whole_episode
from app.services.drama_gap_delivery import blocked_slots
from app.services import drama_variety as variety

logger = logging.getLogger(__name__)

GAP_FILL_CONFIG_KEY = "gap_fill"
GAP_FILL_STATE_KEY = "gap_fill_v1"
CONFIRMED_LIBRARY_SOURCE_KINDS: frozenset[str] = frozenset({"media_library", "emby", "jellyfin", "plex"})

_TX_DIRTY_INFO_KEY = "_gap_fill_tx_has_flushed_writes"


def _mark_session_flushed(session: Session, *_args: Any) -> None:
    session.info[_TX_DIRTY_INFO_KEY] = True


def _clear_session_flushed(session: Session, *_args: Any) -> None:
    session.info.pop(_TX_DIRTY_INFO_KEY, None)


event.listen(Session, "after_flush", _mark_session_flushed)
event.listen(Session, "after_commit", _clear_session_flushed)
event.listen(Session, "after_rollback", _clear_session_flushed)
event.listen(Session, "after_soft_rollback", _clear_session_flushed)

STATE_WAITING_SEARCH = "waiting_search"
STATE_WAITING_QUALITY = "waiting_quality"
STATE_DISPATCHED_PENDING_VERIFY = "dispatched_pending_verify"
STATE_CONFIRMED = "confirmed"

VALID_SLOT_STATES: frozenset[str] = frozenset(
    {
        STATE_WAITING_SEARCH,
        STATE_WAITING_QUALITY,
        STATE_DISPATCHED_PENDING_VERIFY,
        STATE_CONFIRMED,
    }
)

STATE_LABELS_ZH: dict[str, str] = {
    STATE_WAITING_SEARCH: "待找资源",
    STATE_WAITING_QUALITY: "等待高画质",
    STATE_DISPATCHED_PENDING_VERIFY: "已派发待入库确认",
    STATE_CONFIRMED: "已确认入库",
}

DEFAULT_SEARCH_BUDGET_PER_RUN = 3
DEFAULT_SEARCH_BACKOFF_MINUTES = 60
MAX_TRACKED_SLOTS = 120
MAX_SCANNED_PACKAGE_FPS = 50
_CAS_MAX_RETRIES = 6

_CUTOFF_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_RANGE_SEP = r"[-~～－–—至到]"
_VARIETY_PERIOD_RE = re.compile(
    r"(?:第\s*\d{1,8}\s*期|(?<!\d)\d{4,8}\s*期|(?<![A-Za-z0-9])P(?:20\d{6}|\d{4})(?![A-Za-z0-9])|"
    r"加更版?|纯享版?|沉浸版?|抢先看?|超前企划|先导片?|衍生版?|特辑|花絮|番外|彩蛋|幕后)",
    re.I,
)
_VARIETY_TITLE_RE = re.compile(
    r"(?:脱口秀|真人秀|综艺|喜剧大赛|喜人|歌手\s*\d*|浪姐|披荆斩棘|奔跑吧|向往的生活|极限挑战|"
    r"密室大逃脱|大侦探|花儿与少年|声生不息|乐队的夏天|中国好声音|晚会|盛典|演唱会|音乐节)",
    re.I,
)
_MULTI_SEASON_RE = re.compile(
    rf"(?:(?<![A-Za-z0-9])S0*(\d{{1,2}})\s*{_RANGE_SEP}\s*S?0*(\d{{1,2}})(?![A-Za-z0-9])|"
    rf"Season\s*0*(\d{{1,2}})\s*{_RANGE_SEP}\s*0*(\d{{1,2}})|"
    rf"第\s*[0-9一二两三四五六七八九十百]+\s*{_RANGE_SEP}\s*[0-9一二两三四五六七八九十百]+\s*季|"
    r"全\s*[2-9二两三四五六七八九十百]+\s*季|多季合集|全季合集)",
    re.I,
)
_MULTI_EP_SPAN_RE = re.compile(
    rf"(?:(?<![A-Za-z0-9])(?:S0*\d{{1,2}})?(?:EP|E)0*(\d{{1,4}})\s*{_RANGE_SEP}\s*(?:EP|E)?0*(\d{{1,4}})(?![A-Za-z0-9])|"
    rf"第\s*0*(\d{{1,4}})\s*{_RANGE_SEP}\s*0*(\d{{1,4}})\s*集)",
    re.I,
)
_SEASON_HINT_ALL_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])S0*(\d{1,2})(?![A-Za-z0-9])|"
    r"Season[\s._\-]*0*(\d{1,2})(?!\d)|"
    r"(?<![A-Za-z0-9])0*(\d{1,2})(?:st|nd|rd|th)[\s._\-]*Season(?![A-Za-z0-9])|"
    r"第\s*([0-9]{1,2}|[一二两三四五六七八九十百]+)\s*季)",
    re.I,
)
_ANY_CN_SEASON_RE = re.compile(r"第\s*([^\s季]{1,8})\s*季")
_CN_SEASON_DIGITS: dict[str, int] = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_VARIETY_TMDB_TYPES: frozenset[str] = frozenset({"reality", "talk show", "news", "video", "documentary"})
_SCRIPTED_TMDB_TYPES: frozenset[str] = frozenset({"scripted", "miniseries"})
_VARIETY_GENRE_IDS: frozenset[int] = frozenset({10764, 10767, 10763, 10402})
_BUNDLE_TITLE_RE = re.compile(r"(?:全\s*\d+\s*集|全集|合集|更新至|连载中|打包)", re.I)


@dataclass(frozen=True, slots=True)
class GapFillEligibility:
    eligible: bool
    auto_fill_enabled: bool
    target_season: int | None
    drive_type: str
    profile: str
    tmdb_season_count: int
    ineligible_reason: str
    config: dict[str, Any]


@dataclass(frozen=True, slots=True)
class GapCandidate:
    url: str
    file_name: str
    fid: str = ""
    file_size: int | None = None
    parent_dir: str = ""
    share_title: str = ""
    files: tuple[dict[str, Any], ...] = ()
    file_count: int | None = None
    is_bundle: bool = False
    tmdb_id: int | None = None
    root_dir_names: tuple[str, ...] = ()
    passcode: str = ""
    package_id: str = ""


@dataclass(frozen=True, slots=True)
class CandidateValidationResult:
    accepted: bool
    reason: str
    season: int | None
    episode: int | None
    quality: MediaQualityInfo | None
    package_fingerprint: str


@dataclass(frozen=True, slots=True)
class CloudReconcileResult:
    status: str  # "present" | "absent" | "unknown"
    fid: str = ""
    file_name: str = ""
    full_path: str = ""
    file_size: int | None = None
    quality_rank: int | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class DispatchAcquireResult:
    acquired: bool
    state: str
    slot_key: str
    dispatch_id: str
    owner: str
    reason: str
    deferred_upgrade_recorded: bool = False


def make_slot_key(season: int, episode: int) -> str:
    sn = int(season)
    ep = int(episode)
    if sn <= 0 or ep <= 0:
        raise ValueError(f"非法季集槽位: season={season!r}, episode={episode!r}")
    return f"S{sn:02d}E{ep:02d}"


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_utc_iso(dt: datetime) -> str:
    return _ensure_utc(dt).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc_iso(raw: Any) -> datetime | None:
    text_v = str(raw or "").strip()
    if not text_v:
        return None
    if text_v.endswith("Z"):
        text_v = text_v[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text_v)
    except ValueError as exc:
        logger.debug("drama_gap_fill parse utc iso skipped raw=%r: %s", raw, exc)
        return None
    return _ensure_utc(parsed)


def _parse_extra_dict(raw: Any, *, strict_json: bool = False) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError) as exc:
        if strict_json:
            raise ValueError(f"Task.extra_json 格式损坏，拒绝覆盖写回: {exc}") from exc
        logger.debug("drama_gap_fill parse extra_json skipped: %s", exc)
        return {}
    if not isinstance(parsed, dict):
        if strict_json:
            raise ValueError("Task.extra_json 非 JSON 对象，拒绝覆盖写回")
        return {}
    return parsed


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    s = str(value).strip()
    if s.isdigit():
        iv = int(s)
        return iv if iv > 0 else None
    return None


def _strict_bool(value: Any, default: bool, *, field: str, strict: bool, invalid_fallback: bool | None = None) -> bool:
    if value is None:
        if strict:
            raise ValueError(f"{field} 不能为 null")
        return default
    if isinstance(value, bool):
        return value
    if strict:
        raise ValueError(f"{field} 必须为布尔值")
    if invalid_fallback is not None:
        return invalid_fallback
    return default


def _coerce_bounded_int(
    value: Any,
    default: int,
    *,
    min_v: int,
    max_v: int,
    field: str,
    strict: bool,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or isinstance(value, float):
        if strict:
            raise ValueError(f"{field} 必须为整数")
        return default
    try:
        iv = int(value)
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError(f"{field} 必须为整数") from exc
        return default
    if iv < min_v or iv > max_v:
        if strict:
            raise ValueError(f"{field} 超出范围 [{min_v}, {max_v}]")
        return max(min_v, min(max_v, iv))
    return iv


def _coerce_optional_bounded_int(
    value: Any,
    *,
    min_v: int,
    max_v: int,
    field: str,
    strict: bool,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, float):
        if strict:
            raise ValueError(f"{field} 必须为整数")
        return None
    try:
        iv = int(value)
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError(f"{field} 必须为整数") from exc
        return None
    if iv < min_v or iv > max_v:
        if strict:
            raise ValueError(f"{field} 超出范围 [{min_v}, {max_v}]")
        return None
    return iv


def default_gap_fill_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "search_budget_per_run": DEFAULT_SEARCH_BUDGET_PER_RUN,
        "search_backoff_minutes": DEFAULT_SEARCH_BACKOFF_MINUTES,
        "allow_low_quality_after_deadline": True,
        "target_quality": None,
        "wait_max_hours": None,
        "wait_cutoff_time": None,
        "min_episode": None,
        "max_episode": None,
    }


def normalize_gap_fill_config(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    cfg = default_gap_fill_config()
    if raw is None:
        return cfg
    if not isinstance(raw, Mapping):
        if strict:
            raise ValueError("gap_fill 配置必须为 JSON 对象")
        return cfg
    if "enabled" in raw:
        cfg["enabled"] = _strict_bool(raw["enabled"], False, field="gap_fill.enabled", strict=strict, invalid_fallback=False)
    if "search_budget_per_run" in raw:
        cfg["search_budget_per_run"] = _coerce_bounded_int(
            raw["search_budget_per_run"],
            DEFAULT_SEARCH_BUDGET_PER_RUN,
            min_v=1,
            max_v=20,
            field="gap_fill.search_budget_per_run",
            strict=strict,
        )
    if "search_backoff_minutes" in raw:
        cfg["search_backoff_minutes"] = _coerce_bounded_int(
            raw["search_backoff_minutes"],
            DEFAULT_SEARCH_BACKOFF_MINUTES,
            min_v=1,
            max_v=1440,
            field="gap_fill.search_backoff_minutes",
            strict=strict,
        )
    if "allow_low_quality_after_deadline" in raw:
        # 非严格读取时若遇到非法非 bool 值（如脏字符串 "false"），按 fail-closed 收敛为 False，避免把禁止降画质反转为允许
        cfg["allow_low_quality_after_deadline"] = _strict_bool(
            raw["allow_low_quality_after_deadline"],
            True,
            field="gap_fill.allow_low_quality_after_deadline",
            strict=strict,
            invalid_fallback=False,
        )
    if "target_quality" in raw and raw["target_quality"] is not None:
        tq = str(raw["target_quality"]).strip().lower()
        if tq in VALID_QUALITIES:
            cfg["target_quality"] = tq
        elif strict:
            raise ValueError(f"gap_fill.target_quality 非法值: {raw['target_quality']!r}")
    if "wait_max_hours" in raw and raw["wait_max_hours"] is not None:
        cfg["wait_max_hours"] = _coerce_optional_bounded_int(
            raw["wait_max_hours"],
            min_v=0,
            max_v=72,
            field="gap_fill.wait_max_hours",
            strict=strict,
        )
    if "wait_cutoff_time" in raw and raw["wait_cutoff_time"] is not None:
        ct = str(raw["wait_cutoff_time"]).strip()
        if ct == "" or _CUTOFF_TIME_RE.match(ct):
            cfg["wait_cutoff_time"] = ct
        elif strict:
            raise ValueError(f"gap_fill.wait_cutoff_time 格式非法: {raw['wait_cutoff_time']!r}")
    if "min_episode" in raw and raw["min_episode"] is not None:
        cfg["min_episode"] = _coerce_optional_bounded_int(
            raw["min_episode"], min_v=1, max_v=2000, field="gap_fill.min_episode", strict=strict,
        )
    if "max_episode" in raw and raw["max_episode"] is not None:
        cfg["max_episode"] = _coerce_optional_bounded_int(
            raw["max_episode"], min_v=1, max_v=2000, field="gap_fill.max_episode", strict=strict,
        )
    if cfg["min_episode"] is not None and cfg["max_episode"] is not None and cfg["min_episode"] > cfg["max_episode"]:
        if strict:
            raise ValueError("gap_fill.min_episode 不能大于 gap_fill.max_episode")
        cfg["min_episode"], cfg["max_episode"] = cfg["max_episode"], cfg["min_episode"]
    return cfg


def _normalize_gap_state(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {"version": 1, "slots": {}, "wash_handoff_queue": {}}
    raw_slots = raw.get("slots")
    slots: dict[str, dict[str, Any]] = {}
    if isinstance(raw_slots, Mapping):
        for k, v in raw_slots.items():
            if not isinstance(v, Mapping):
                logger.warning("drama_gap_fill 忽略损坏槽位结构 slot_key=%s", k)
                continue
            st = str(v.get("state") or "").strip()
            if st not in VALID_SLOT_STATES:
                logger.warning("drama_gap_fill 忽略非法槽位状态 slot_key=%s state=%r", k, st)
                continue
            slots[str(k)] = dict(v)
    raw_wash = raw.get("wash_handoff_queue")
    wash_q: dict[str, dict[str, Any]] = {}
    if isinstance(raw_wash, Mapping):
        for k, v in raw_wash.items():
            if isinstance(v, Mapping):
                wash_q[str(k)] = dict(v)
    return {"version": 1, "slots": slots, "wash_handoff_queue": wash_q}


def _prune_gap_slots(state: dict[str, Any]) -> dict[str, Any]:
    slots = state.get("slots")
    if not isinstance(slots, dict) or len(slots) <= MAX_TRACKED_SLOTS:
        return state
    active = {k: v for k, v in slots.items() if v.get("state") != STATE_CONFIRMED}
    confirmed = [(k, v) for k, v in slots.items() if v.get("state") == STATE_CONFIRMED]
    confirmed.sort(key=lambda kv: _parse_utc_iso(kv[1].get("confirmed_at") or kv[1].get("updated_at")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    budget = max(0, MAX_TRACKED_SLOTS - len(active))
    merged = dict(active)
    for k, v in confirmed[:budget]:
        merged[k] = v
    state["slots"] = merged
    return state


def _session_has_uncommitted_writes(db: Session) -> bool:
    if db.new or db.dirty or db.deleted:
        return True
    if bool(db.info.get(_TX_DIRTY_INFO_KEY)):
        return True
    if db.in_transaction():
        try:
            dialect = getattr(getattr(db.get_bind(), "dialect", None), "name", "")
            if dialect == "sqlite":
                raw_conn = getattr(db.connection().connection, "driver_connection", None)
                if bool(getattr(raw_conn, "in_transaction", False)):
                    return True
        except Exception as exc:
            logger.debug("check sqlite driver_connection in_transaction skipped: %s", exc)
            return True
    return False


def _sync_identity_map_extra(db: Session, tid: int, new_json: str) -> None:
    cached = db.identity_map.get((Task, (tid,), None))
    if cached is not None:
        set_committed_value(cached, "extra_json", new_json)


def _atomic_update_task_extra(
    db: Session, task_id: int, mutator: Callable[[dict[str, Any]], tuple[bool, Any]], *, commit: bool = True,
) -> Any:
    """数据库原子读写 `Task.extra_json`（严禁越权提交调用方活跃写事务，支持 SQLite 写锁升级与 MySQL FOR UPDATE）。"""
    tid = _positive_int(task_id)
    if tid is None:
        raise ValueError(f"非法 task_id={task_id!r}")

    engine = db.get_bind()
    dialect_name = getattr(getattr(engine, "dialect", None), "name", "")
    url_str = str(getattr(engine, "url", "") or "")
    is_memory_sqlite = dialect_name == "sqlite" and (":memory:" in url_str or "mode=memory" in url_str)

    # 仅在 commit=True 且调用方无任何未提交写事务（含已 flush 写入）且非内存库时，使用独立短连接提交，绝不越权 commit(db)
    if commit and not is_memory_sqlite and not _session_has_uncommitted_writes(db):
        new_json_out: str | None = None
        with engine.connect() as conn:
            if dialect_name == "sqlite":
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(select(Task.extra_json).where(Task.id == tid)).first()
                    if row is None:
                        conn.exec_driver_sql("ROLLBACK")
                        raise LookupError(f"任务不存在 task_id={tid}")
                    extra = _parse_extra_dict(row[0], strict_json=True)
                    changed, result = mutator(extra)
                    if changed:
                        new_json_out = json.dumps(extra, ensure_ascii=False)
                        conn.execute(sa_update(Task).where(Task.id == tid).values(extra_json=new_json_out))
                    conn.exec_driver_sql("COMMIT")
                except Exception:
                    conn.exec_driver_sql("ROLLBACK")
                    raise
            else:
                with conn.begin():
                    row = conn.execute(select(Task.extra_json).where(Task.id == tid).with_for_update()).first()
                    if row is None:
                        raise LookupError(f"任务不存在 task_id={tid}")
                    extra = _parse_extra_dict(row[0], strict_json=True)
                    changed, result = mutator(extra)
                    if changed:
                        new_json_out = json.dumps(extra, ensure_ascii=False)
                        conn.execute(sa_update(Task).where(Task.id == tid).values(extra_json=new_json_out))
        if new_json_out is not None:
            _sync_identity_map_extra(db, tid, new_json_out)
        return result

    # 调用方持有未提交事务（或 commit=False / 内存库）：严格留在调用方事务内，以保存点隔离且绝不越权 db.commit()
    caller_owns_tx = (not commit) or _session_has_uncommitted_writes(db)
    if dialect_name == "sqlite":
        conn = db.connection()
        # RELEASE of an outermost SAVEPOINT would commit the caller's transaction.
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            db.execute(sa_update(Task).where(Task.id == tid).values(updated_at=Task.updated_at))
    with db.begin_nested():
        row = db.execute(select(Task.extra_json).where(Task.id == tid).with_for_update()).first()
        if row is None:
            raise LookupError(f"任务不存在 task_id={tid}")
        extra = _parse_extra_dict(row[0], strict_json=True)
        changed, result = mutator(extra)
        new_json_out = None
        if changed:
            new_json_out = json.dumps(extra, ensure_ascii=False)
            db.execute(sa_update(Task).where(Task.id == tid).values(extra_json=new_json_out))
            db.flush()
    if new_json_out is not None:
        _sync_identity_map_extra(db, tid, new_json_out)
    if commit and not caller_owns_tx:
        db.commit()
    return result


def merge_task_extra_fields(
    task: Any,
    updater: Callable[[dict[str, Any]], None],
    *,
    db: Session | None = None,
) -> None:
    """按最新数据库快照原子合并 Task.extra_json，避免并发写回抹空 gap_fill_v1 等运行态字段。"""
    from sqlalchemy.orm import object_session

    raw_id = getattr(task, "id", None)
    tid = int(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0 else 0
    sess = db
    if sess is None and tid > 0:
        try:
            sess = object_session(task)
        except Exception as exc:
            logger.debug("merge_task_extra_fields object_session skipped: %s", exc)
            sess = None
    if sess is not None and tid > 0:
        def _mutate(fresh: dict[str, Any]) -> tuple[bool, None]:
            updater(fresh)
            return True, None

        try:
            _atomic_update_task_extra(sess, tid, _mutate, commit=False)
            return
        except LookupError as exc:
            logger.debug("merge_task_extra_fields fallback to in-memory task_id=%s: %s", tid, exc)
    extra = _parse_extra_dict(getattr(task, "extra_json", None))
    updater(extra)
    task.extra_json = json.dumps(extra, ensure_ascii=False)


def record_active_link_episode_hint(extra: dict[str, Any], *, new_shareurl: str, switch_diff: Mapping[str, Any]) -> None:
    """当自动换链将单集链接设为主链时记录单集提示，供常规追更主链与补漏槽位互斥协调。"""
    new_info = switch_diff.get("new") if isinstance(switch_diff.get("new"), Mapping) else {}
    files_cnt = _positive_int(new_info.get("files"))
    sn = _positive_int(new_info.get("season"))
    ep = _positive_int(new_info.get("episode"))
    if files_cnt == 1 and sn is not None and ep is not None and str(new_shareurl or "").strip():
        extra["active_link_episode_hint"] = {"url": str(new_shareurl).strip(), "season": sn, "episode": ep, "files": 1}
    else:
        extra.pop("active_link_episode_hint", None)


def set_task_gap_fill_config(
    db: Session,
    task_id: int,
    *,
    enabled: bool | None = None,
    search_budget_per_run: int | None = None,
    search_backoff_minutes: int | None = None,
    allow_low_quality_after_deadline: bool | None = None,
    target_quality: str | None = None,
    wait_max_hours: int | None = None,
    wait_cutoff_time: str | None = None,
    min_episode: int | None = None,
    max_episode: int | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """显式配置单任务 115 漏集补全开关与参数（布尔值严格校验 `isinstance(..., bool)`，保留 min_episode/max_episode）。"""
    patch: dict[str, Any] = {}
    if enabled is not None:
        patch["enabled"] = enabled
    if search_budget_per_run is not None:
        patch["search_budget_per_run"] = search_budget_per_run
    if search_backoff_minutes is not None:
        patch["search_backoff_minutes"] = search_backoff_minutes
    if allow_low_quality_after_deadline is not None:
        patch["allow_low_quality_after_deadline"] = allow_low_quality_after_deadline
    if target_quality is not None:
        patch["target_quality"] = target_quality
    if wait_max_hours is not None:
        patch["wait_max_hours"] = wait_max_hours
    if wait_cutoff_time is not None:
        patch["wait_cutoff_time"] = wait_cutoff_time
    if min_episode is not None:
        patch["min_episode"] = min_episode
    if max_episode is not None:
        patch["max_episode"] = max_episode
    normalize_gap_fill_config(patch, strict=True)

    def _mutate(extra: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        merged = normalize_gap_fill_config(extra.get(GAP_FILL_CONFIG_KEY), strict=False)
        merged.update(patch)
        validated = normalize_gap_fill_config(merged, strict=True)
        extra[GAP_FILL_CONFIG_KEY] = validated
        return True, validated

    return _atomic_update_task_extra(db, int(task_id), _mutate, commit=commit)


def _load_tmdb_details_for_task(db: Session, task: Task) -> dict[str, Any] | None:
    tid = _positive_int(getattr(task, "tmdb_id", None))
    if tid is None:
        return None
    mt = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower() or "tv"
    raw = db.scalar(
        select(TMDBMediaCache.payload_json)
        .where(TMDBMediaCache.media_type == mt, TMDBMediaCache.tmdb_id == tid)
        .order_by(TMDBMediaCache.updated_at.desc())
        .limit(1)
    )
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, ValueError) as exc:
        logger.debug("drama_gap_fill parse tmdb cache failed tmdb_id=%s: %s", tid, exc)
        return None


def _detect_task_drive_type(
    db: Session,
    task: Task,
    extra: Mapping[str, Any],
    *,
    batch_context: GapFillBatchContext | None = None,
) -> str:
    acc_name = str(getattr(task, "account_name", "") or "").strip()
    if acc_name:
        if batch_context is not None:
            acc = batch_context.accounts_by_name.get(acc_name)
            if acc is not None and getattr(acc, "drive_type", None):
                return str(acc.drive_type).strip().lower()
        else:
            dt = db.scalar(select(DriveAccount.drive_type).where(DriveAccount.name == acc_name).limit(1))
            if dt:
                return str(dt).strip().lower()
    url = str(getattr(task, "shareurl", "") or "").strip()
    if url:
        detected = AdapterRegistry.detect_drive_type(url)
        if detected:
            return str(detected).strip().lower()
    auto_search = extra.get("auto_search") if isinstance(extra.get("auto_search"), Mapping) else {}
    pref = auto_search.get("preferred_drives")
    if isinstance(pref, list) and len(pref) == 1 and str(pref[0]).strip():
        return str(pref[0]).strip().lower()
    return ""


def _count_tmdb_regular_seasons(tmdb_details: Mapping[str, Any] | None) -> list[int]:
    if not isinstance(tmdb_details, Mapping):
        return []
    seasons: set[int] = set()
    for key in ("seasons_full", "seasons"):
        raw_list = tmdb_details.get(key)
        if not isinstance(raw_list, list):
            continue
        for item in raw_list:
            if not isinstance(item, Mapping):
                continue
            sn = _positive_int(item.get("season_number"))
            if sn is not None:
                seasons.add(sn)
    if not seasons:
        last_ep = tmdb_details.get("last_episode_to_air")
        if isinstance(last_ep, Mapping):
            sn = _positive_int(last_ep.get("season_number"))
            if sn is not None:
                seasons.add(sn)
    return sorted(seasons)


_VARIETY_EPISODE_MODES = frozenset({"per_period", "date", "date_seq", "slot", "tmdb_season", "per_file", "keep_name"})


def _is_variety_tmdb_or_name(task: Task, extra: Mapping[str, Any], tmdb_details: Mapping[str, Any] | None) -> bool:
    # 任务表单允许单独覆盖综艺集号或衍生内容策略，无需另存 is_variety。
    if any(extra.get(key) for key in ("is_variety", "variety_mode", "variety_episode_mode",
                                      "variety_extra_policy", "tmdb_season_skip_unmatched")):
        return True
    if str(extra.get("episode_mode") or "").strip().lower() in _VARIETY_EPISODE_MODES:
        return True
    taskname = str(getattr(task, "taskname", "") or "")
    if _VARIETY_PERIOD_RE.search(taskname) or _VARIETY_TITLE_RE.search(taskname):
        return True
    if isinstance(tmdb_details, Mapping):
        t_type = str(tmdb_details.get("type") or "").strip().lower()
        if t_type and (t_type in _VARIETY_TMDB_TYPES or t_type not in _SCRIPTED_TMDB_TYPES):
            return True
        for name_key in ("name", "original_name"):
            t_name = str(tmdb_details.get(name_key) or "")
            if t_name and (_VARIETY_PERIOD_RE.search(t_name) or _VARIETY_TITLE_RE.search(t_name)):
                return True
        genres = tmdb_details.get("genres")
        genre_ids: set[int] = set()
        if isinstance(genres, list):
            for g in genres:
                gid = _positive_int(g.get("id") if isinstance(g, Mapping) else g)
                if gid is not None:
                    genre_ids.add(gid)
                gname = str((g.get("name") if isinstance(g, Mapping) else "") or "").strip().lower()
                if gname in {"reality", "talk", "news", "music", "音乐", "真人秀", "脱口秀", "综艺"}:
                    return True
        if genre_ids & _VARIETY_GENRE_IDS:
            return True
    return False


def evaluate_task_gap_fill_eligibility(
    db: Session,
    task: Task,
    *,
    tmdb_details: dict[str, Any] | None = None,
    batch_context: GapFillBatchContext | None = None,
) -> GapFillEligibility:
    """判定任务是否落在 115 单集漏集补全的首版严格适用边界内。"""
    extra = _parse_extra_dict(getattr(task, "extra_json", None))
    cfg = normalize_gap_fill_config(extra.get(GAP_FILL_CONFIG_KEY), strict=False)
    auto_enabled = bool(cfg.get("enabled", False))
    details = tmdb_details if isinstance(tmdb_details, dict) else _load_tmdb_details_for_task(db, task)
    genres = details.get("genres") if isinstance(details, dict) else None
    profile = resolve_task_content_profile(task, tmdb_genres=genres)
    drive_type = _detect_task_drive_type(db, task, extra, batch_context=batch_context)
    regular_seasons = _count_tmdb_regular_seasons(details)
    season_count = len(regular_seasons)

    if str(getattr(task, "task_type", "") or "").strip().lower() != "drama":
        return GapFillEligibility(False, auto_enabled, None, drive_type, profile, season_count, "非追剧任务，不启用单集漏集补全", cfg)
    if drive_type != "115":
        return GapFillEligibility(False, auto_enabled, None, drive_type, profile, season_count, "首版仅支持 115 网盘普通剧单集补漏", cfg)
    if profile == "movie" or str(getattr(task, "tmdb_media_type", "") or "").strip().lower() == "movie":
        return GapFillEligibility(False, auto_enabled, None, drive_type, "movie", season_count, "电影任务不适用分集补漏", cfg)
    if "selected_fids" in extra:
        return GapFillEligibility(False, auto_enabled, None, drive_type, profile, season_count, "手选文件禁止自动补集", cfg)
    if profile == "variety" or variety.period_of(task.taskname or "") or _is_variety_tmdb_or_name(task, extra, details):
        return GapFillEligibility(False, auto_enabled, None, drive_type, "variety", season_count, "综艺分期（如 1217期）暂不自动接管补漏", cfg)
    if _positive_int(getattr(task, "tmdb_id", None)) is None:
        return GapFillEligibility(False, auto_enabled, None, drive_type, profile, season_count, "未绑定 TMDB 剧集编号，无法确认权威已播集范围", cfg)
    if bool(extra.get("allow_multi_season")) or _MULTI_SEASON_RE.search(str(getattr(task, "taskname", "") or "")):
        return GapFillEligibility(False, auto_enabled, None, drive_type, profile, season_count, "多季混包任务暂不自动接管补漏", cfg)

    requested = extra["target_season"] if extra.get("target_season") is not None else extra.get("season")
    if requested in (0, "0", "00"):
        return GapFillEligibility(False, auto_enabled, None, drive_type, profile, season_count, "特别篇禁止自动补集", cfg)
    explicit_season = _positive_int(requested)
    if explicit_season is None:
        if len(regular_seasons) == 1:
            explicit_season = regular_seasons[0]
        else:
            return GapFillEligibility(False, auto_enabled, None, drive_type, profile, season_count, "未明确锁定单季，多季或未知季任务暂不自动补漏", cfg)

    return GapFillEligibility(True, auto_enabled, explicit_season, drive_type, profile, max(1, season_count), "", cfg)


def resolve_expected_aired_in_scope(
    task: Task,
    *,
    season: int,
    tmdb_details: dict[str, Any] | None,
    today: date | None = None,
) -> tuple[set[int], str]:
    """计算「本季已播且在任务应追范围内」的权威集号集合（绝不拿最大已见集号或 1..max 盲扫）。"""
    if season <= 0 or not isinstance(tmdb_details, dict):
        return set(), "缺少本季权威 TMDB 已播集信息，暂不自动推断缺集"

    extra = _parse_extra_dict(getattr(task, "extra_json", None))
    floor = _episode_floor(extra, season)
    if floor is None:
        return set(), f"当前任务应追范围不包含第 {season} 季"

    ref_today = today or datetime.now(resolve_local_timezone()).date()
    aired: set[int] = set()

    seasons_full = tmdb_details.get("seasons_full")
    if not isinstance(seasons_full, list) or not seasons_full:
        return set(), f"缺少第 {season} 季权威单集播出明细（seasons_full），禁止 1..max 盲扫"
    season_found = False
    for s_item in seasons_full:
        if not isinstance(s_item, Mapping) or _positive_int(s_item.get("season_number")) != season:
            continue
        season_found = True
        for ep in s_item.get("episodes") or ():
            if not isinstance(ep, Mapping):
                continue
            ep_num = _positive_int(ep.get("episode_number"))
            air_d = _parse_air_date(ep.get("air_date"))
            if ep_num is not None and air_d is not None and air_d <= ref_today:
                aired.add(ep_num)

    if not season_found:
        return set(), f"TMDB 明细中未包含第 {season} 季分集列表，禁止 1..max 盲扫"
    if not aired:
        return set(), f"第 {season} 季暂无可确认的已播集信息"

    cfg = normalize_gap_fill_config(extra.get(GAP_FILL_CONFIG_KEY), strict=False)
    min_ep = max(floor, _positive_int(cfg.get("min_episode")) or 1)
    max_ep = _positive_int(cfg.get("max_episode"))
    in_scope = {ep for ep in aired if ep >= min_ep and (max_ep is None or ep <= max_ep)}
    return in_scope, ""


def _normalize_confirmed_pairs(raw_items: Iterable[Any], *, default_season: int) -> set[tuple[int, int]]:
    pairs: set[tuple[int, int]] = set()
    for item in raw_items:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            sn = _positive_int(item[0])
            ep = _positive_int(item[1])
            if sn is not None and ep is not None:
                pairs.add((sn, ep))
        elif isinstance(item, int) and not isinstance(item, bool) and item > 0:
            pairs.add((default_season, item))
        elif isinstance(item, str):
            m = re.search(r"S0*(\d{1,2})E0*(\d{1,4})", item, re.I)
            if m:
                sn_v, ep_v = int(m.group(1)), int(m.group(2))
                if sn_v > 0 and ep_v > 0:
                    pairs.add((sn_v, ep_v))
    return pairs


def resolve_confirmed_library_episodes(
    db: Session,
    task: Task,
    *,
    season: int,
    emby_confirmed_episodes: Iterable[Any] | None = None,
    batch_context: GapFillBatchContext | None = None,
) -> set[int]:
    """解析当前季「媒体库已确认入库」的集号集合。

    严格遵守「网盘已转存 ≠ 已入库」红线：
    - 严禁将 `DramaEpisodeProgressIndexV2(source_kind="transfer" | "backfill" | "lsdir_cache" | "organize")`
      或无来源区分的旧表 `DramaEpisodeProgressIndex` 视为已确认入库；
    - 仅认可显式 `emby_confirmed_episodes`、真实媒体库同步来源（`source_kind in CONFIRMED_LIBRARY_SOURCE_KINDS`）、
      已刮削确认的 `StrmScrapeItem`，以及标准 302 STRM 已生成落盘的 `StrmManifestEntry` 清单记录。
    """
    if season <= 0:
        return set()
    if emby_confirmed_episodes is not None:
        pairs = _normalize_confirmed_pairs(emby_confirmed_episodes, default_season=season)
        return {ep for sn, ep in pairs if sn == season}

    task_id = _positive_int(getattr(task, "id", None))
    if task_id is None:
        return set()

    confirmed: set[int] = set()
    if batch_context is not None:
        slot_rows = batch_context.v2_slots_by_task.get(task_id, ())
    else:
        v2_slots = query_slots(db, [task_id])
        if v2_slots.get(task_id):
            filter_sources(db, [task], v2_slots, {})
        slot_rows = v2_slots.get(task_id, ())
    if slot_rows:
        library_rows = [
            row
            for row in slot_rows
            if str(getattr(row, "source_kind", "") or "").strip().lower() in CONFIRMED_LIBRARY_SOURCE_KINDS
        ]
        confirmed.update(ep for sn, ep in verified_pairs(library_rows) if sn == season)

    confirmed.update(_query_strm_scraped_confirmed_episodes(db, task, season=season, batch_context=batch_context))
    confirmed.update(_query_strm_manifest_confirmed_episodes(db, task, season=season, batch_context=batch_context))
    return confirmed


def _canonical_share_url(url: str | None) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"
    except ValueError:
        logger.debug("drama_gap_fill urlsplit skipped raw=%r", raw)
    return raw.lower().split("#", 1)[0].split("?", 1)[0].rstrip("/")


def candidate_package_fingerprint(cand: GapCandidate) -> str:
    """生成单候选包稳定指纹，防止同轮/跨轮反复扫描同一已知无效分享包。"""
    key_parts = [
        str(cand.package_id or "").strip().lower(),
        _canonical_share_url(cand.url),
        str(cand.fid or "").strip().lower(),
        str(cand.file_name or "").strip().lower(),
        str(cand.file_size if cand.file_size is not None else ""),
    ]
    return hashlib.sha256("|".join(key_parts).encode("utf-8")).hexdigest()[:20]


def _parse_cn_season_number(token: str) -> int | None:
    s = str(token or "").strip()
    if not s:
        return None
    if s.isdigit():
        iv = int(s)
        return iv if 0 <= iv <= 99 else None
    if s in _CN_SEASON_DIGITS:
        return _CN_SEASON_DIGITS[s]
    if s == "十":
        return 10
    if "百" in s:
        return None
    if "十" in s:
        parts = s.split("十", 1)
        tens_str, ones_str = parts[0], parts[1]
        if tens_str == "":
            tens = 1
        elif tens_str in _CN_SEASON_DIGITS and _CN_SEASON_DIGITS[tens_str] > 0:
            tens = _CN_SEASON_DIGITS[tens_str]
        else:
            return None
        if ones_str == "":
            ones = 0
        elif ones_str in _CN_SEASON_DIGITS:
            ones = _CN_SEASON_DIGITS[ones_str]
        else:
            return None
        val = tens * 10 + ones
        return val if 1 <= val <= 99 else None
    return None


def _extract_season_hints_from_text(text_val: str | None) -> tuple[set[int], bool]:
    seasons: set[int] = set()
    has_unrecognized = False
    raw = str(text_val or "").strip()
    if not raw:
        return seasons, False
    for m in _SEASON_HINT_ALL_RE.finditer(raw):
        token = m.group(1) or m.group(2) or m.group(3) or m.group(4) or ""
        parsed = _parse_cn_season_number(token)
        if parsed is not None:
            seasons.add(parsed)
        elif token:
            has_unrecognized = True
    for m in _ANY_CN_SEASON_RE.finditer(raw):
        tok = m.group(1) or ""
        if _parse_cn_season_number(tok) is None:
            has_unrecognized = True
    return seasons, has_unrecognized


def _check_single_episode_evidence(cand: GapCandidate) -> tuple[bool, str, str, int | None]:
    """核验候选具备明确单集视频文件实证（拒绝合集/含子目录包/多文件包/无文件目录宣称/带合集标题包）。"""
    if cand.is_bundle:
        return False, "reject_bundle_or_no_single_episode_evidence", "", None
    if cand.file_count is not None:
        if isinstance(cand.file_count, bool):
            return False, "reject_bundle_or_no_single_episode_evidence", "", None
        try:
            if int(cand.file_count) != 1:
                return False, "reject_bundle_or_no_single_episode_evidence", "", None
        except (TypeError, ValueError):
            return False, "reject_bundle_or_no_single_episode_evidence", "", None

    if _BUNDLE_TITLE_RE.search(cand.share_title or ""):
        return False, "reject_bundle_or_no_single_episode_evidence", "", None
    for dname in (cand.root_dir_names or ()):
        if dname and _BUNDLE_TITLE_RE.search(str(dname)):
            return False, "reject_bundle_or_no_single_episode_evidence", "", None

    if cand.files is not None and len(cand.files) > 0:
        video_files: list[dict[str, Any]] = []
        for entry in cand.files:
            if not isinstance(entry, Mapping):
                return False, "reject_bundle_or_no_single_episode_evidence", "", None
            # 含任意子目录即视为合集包，严禁忽略子目录只看根目录单个视频
            if bool(entry.get("is_dir") or entry.get("dir")):
                return False, "reject_bundle_or_no_single_episode_evidence", "", None
            fname = str(entry.get("file_name") or entry.get("name") or "").strip()
            if fname and is_video_filename(fname):
                video_files.append(dict(entry))
        if len(video_files) != 1:
            return False, "reject_bundle_or_no_single_episode_evidence", "", None
        chosen = video_files[0]
        eff_name = str(chosen.get("file_name") or chosen.get("name") or "").strip()
        eff_size = _positive_int(chosen.get("size") or chosen.get("file_size"))
        return True, "", eff_name, eff_size

    # 若调用方显式传了空列表 []（已列举确认零文件），直接按无单集实证拒收
    if isinstance(cand.files, list) and len(cand.files) == 0:
        return False, "reject_bundle_or_no_single_episode_evidence", "", None

    fname = str(cand.file_name or "").strip()
    if not fname or not is_video_filename(fname):
        return False, "reject_bundle_or_no_single_episode_evidence", "", None
    return True, "", fname, cand.file_size


def excluded_gap_content(cand, effective=""):
    names = [f.get("file_name") or f.get("name") for f in (getattr(cand, "files", None) or ()) if isinstance(f, Mapping)]
    texts = (
        effective,
        getattr(cand, "file_name", None),
        getattr(cand, "share_title", None),
        getattr(cand, "parent_dir", None),
        *(getattr(cand, "root_dir_names", None) or ()),
        *names,
    )
    return any(txt and (_VARIETY_PERIOD_RE.search(txt) or variety.period_of(txt) or variety.part_of(txt)
                        or variety.uncertain_part(txt) or variety.role(txt) == "derivative") for txt in texts)


def validate_gap_candidate(
    cand: GapCandidate,
    *,
    task: Task,
    target_season: int,
    target_episode: int,
    tmdb_names: Sequence[str] = (),
    tmdb_season_count: int = 1,
    expected_aired_episodes: int | None = None,
) -> CandidateValidationResult:
    """对 115 单集漏集补全候选执行零容忍边界校验（仅 115 / 0 串季 / 0 合集 / 0 综艺 / 0 多集混包）。"""
    fp = candidate_package_fingerprint(cand)
    if blocked_slots(_parse_extra_dict(getattr(task, "extra_json", None)), {(target_season, target_episode)}):
        return CandidateValidationResult(False, "reject_dispatch_locked", None, None, None, fp)
    raw_url = str(cand.url or "").strip()
    if not raw_url:
        return CandidateValidationResult(False, "reject_missing_share_url", None, None, None, fp)
    if str(AdapterRegistry.detect_drive_type(raw_url) or "").strip().lower() != "115":
        return CandidateValidationResult(False, "reject_non_115_share_url", None, None, None, fp)

    task_tmdb = _positive_int(getattr(task, "tmdb_id", None))
    if cand.tmdb_id is not None and task_tmdb is not None and int(cand.tmdb_id) != task_tmdb:
        return CandidateValidationResult(False, "reject_tmdb_mismatch", None, None, None, fp)

    root_dirs = tuple(cand.root_dir_names or ())
    for txt in (cand.file_name, cand.parent_dir, cand.share_title, *root_dirs):
        if txt and _MULTI_SEASON_RE.search(txt):
            return CandidateValidationResult(False, "reject_multi_season_pack", None, None, None, fp)

    ok_ev, ev_reason, eff_name, eff_size = _check_single_episode_evidence(cand)
    if not ok_ev:
        return CandidateValidationResult(False, ev_reason, None, None, None, fp)

    if eff_name and _MULTI_SEASON_RE.search(eff_name):
        return CandidateValidationResult(False, "reject_multi_season_pack", None, None, None, fp)
    if _MULTI_EP_SPAN_RE.search(eff_name) or _MULTI_EP_SPAN_RE.search(cand.share_title or ""):
        return CandidateValidationResult(False, "reject_bundle_or_no_single_episode_evidence", None, None, None, fp)

    if is_sample_filename(eff_name) or not is_whole_episode(eff_name) or excluded_gap_content(cand, eff_name):
        return CandidateValidationResult(False, "reject_variety_or_non_main", None, None, None, fp)

    sig = extract_episode_signature(eff_name, full_path=posixpath.join(cand.parent_dir, eff_name) if cand.parent_dir else "")
    ir = parse_media_path(eff_name, parent_dir=cand.parent_dir, treat_as_path=False)
    if sig.get("period") or normalize_content_variant(sig.get("content_variant") or sig.get("version") or ir.content_variant) != MAIN_CONTENT_VARIANT:
        return CandidateValidationResult(False, "reject_variety_or_non_main", None, None, None, fp)
    if ir.is_special or ir.is_extra or (ir.ep_start is not None and ir.ep_end is not None and ir.ep_end > ir.ep_start):
        return CandidateValidationResult(False, "reject_bundle_or_no_single_episode_evidence", None, None, None, fp)

    file_seasons, bad_file_sn = _extract_season_hints_from_text(eff_name)
    ctx_seasons: set[int] = set()
    bad_ctx_sn = False
    for txt in (cand.parent_dir, cand.share_title, *root_dirs):
        sn_set, bad_flag = _extract_season_hints_from_text(txt)
        ctx_seasons.update(sn_set)
        bad_ctx_sn = bad_ctx_sn or bad_flag
    if bad_file_sn or bad_ctx_sn:
        return CandidateValidationResult(False, "reject_ambiguous_season", None, None, None, fp)

    all_seasons = set(file_seasons) | set(ctx_seasons)
    if ir.season is not None:
        all_seasons.add(int(ir.season))
    if len(all_seasons) > 1:
        return CandidateValidationResult(False, "reject_multi_season_pack", None, None, None, fp)

    explicit_season: int | None = None
    if file_seasons:
        explicit_season = next(iter(file_seasons))
    elif ctx_seasons:
        explicit_season = next(iter(ctx_seasons))
    elif ir.season is not None:
        explicit_season = int(ir.season)

    if explicit_season is not None:
        if explicit_season <= 0:
            return CandidateValidationResult(False, "reject_special_season", explicit_season, None, None, fp)
        if explicit_season != int(target_season):
            return CandidateValidationResult(False, "reject_season_mismatch", explicit_season, None, None, fp)
        resolved_season = explicit_season
    else:
        if int(target_season) > 1 or int(tmdb_season_count) > 1:
            return CandidateValidationResult(False, "reject_ambiguous_season", None, None, None, fp)
        resolved_season = int(target_season)

    resolved_ep = _positive_int(ir.ep_start) or _positive_int(sig.get("episode"))
    if resolved_ep is None:
        slot = resolve_unified_episode_slot(
            eff_name,
            parent_dir=cand.parent_dir,
            task_tmdb_title=str(getattr(task, "taskname", "") or ""),
            media_type="tv",
            default_season=resolved_season,
        )
        if slot.ep_span and "-" not in slot.ep_span and slot.ep_span.isdigit():
            resolved_ep = int(slot.ep_span)
    if resolved_ep != int(target_episode):
        return CandidateValidationResult(False, "reject_episode_mismatch", resolved_season, resolved_ep, None, fp)

    eff_names = [n for n in tmdb_names if str(n or "").strip()]
    if not eff_names:
        tname = str(getattr(task, "taskname", "") or "").strip()
        if tname:
            eff_names = [tname]
    if eff_names:
        mismatch = evaluate_share_content_mismatch(
            tmdb_names=eff_names,
            share_title=cand.share_title or None,
            root_dir_names=list(root_dirs),
            sample_names=[eff_name],
            claimed_episode=target_episode,
            expected_aired_episodes=expected_aired_episodes,
            actual_video_count=1,
            actual_max_episode=resolved_ep,
        )
        if mismatch.blocked:
            return CandidateValidationResult(False, "reject_content_mismatch", resolved_season, resolved_ep, None, fp)
    elif task_tmdb is not None and cand.tmdb_id is None:
        return CandidateValidationResult(False, "reject_missing_tmdb_anchor", resolved_season, resolved_ep, None, fp)

    qinfo = parse_media_quality(
        eff_name,
        file_size=eff_size,
        parent_path=cand.parent_dir or None,
        context_hint=cand.share_title or None,
    )
    if qinfo.is_cam_ts:
        return CandidateValidationResult(False, "reject_cam_ts", resolved_season, resolved_ep, qinfo, fp)
    return CandidateValidationResult(True, "", resolved_season, resolved_ep, qinfo, fp)


def compute_gap_wait_deadline(
    first_seen_utc: datetime,
    *,
    wait_max_hours: int,
    wait_cutoff_time: str,
    tz: tzinfo | None = None,
) -> datetime:
    """计算等待高画质的确定性截止时间（按首次进入等待持久化）。"""
    first_utc = _ensure_utc(first_seen_utc)
    local_tz = tz or resolve_local_timezone()
    first_local = first_utc.astimezone(local_tz)
    max_h = max(0, int(wait_max_hours or 0))
    max_deadline = first_utc + timedelta(hours=max_h) if max_h > 0 else None

    cutoff_text = str(wait_cutoff_time or "").strip()
    cutoff_utc: datetime | None = None
    if cutoff_text and _CUTOFF_TIME_RE.match(cutoff_text):
        hh, mm = (int(x) for x in cutoff_text.split(":", 1))
        cutoff_local = first_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if first_local >= cutoff_local:
            return first_utc
        cutoff_utc = cutoff_local.astimezone(timezone.utc)

    if max_deadline is not None and cutoff_utc is not None:
        return min(max_deadline, cutoff_utc)
    if cutoff_utc is not None:
        return cutoff_utc
    if max_deadline is not None:
        return max_deadline
    return first_utc


def _resolve_gap_quality_target(
    db: Session,
    task: Task,
    cfg: Mapping[str, Any],
    *,
    tmdb_genres: Any = None,
) -> tuple[bool, int, str, int, str, EffectiveQualityPolicy]:
    global_qp = get_drama_quality_policy(db)
    eff = resolve_effective_quality_policy(global_qp, task_or_data=task, tmdb_genres=tmdb_genres)
    target_q = str(cfg.get("target_quality") or eff.target_quality or "4k").strip().lower()
    target_rank = QUALITY_LABEL_TO_RANK.get(target_q, 4)
    wait_h = int(cfg["wait_max_hours"]) if cfg.get("wait_max_hours") is not None else int(eff.wait_max_hours or 0)
    cutoff_t = str(cfg["wait_cutoff_time"]) if cfg.get("wait_cutoff_time") is not None else str(eff.wait_cutoff_time or "")
    should_wait = bool(
        (cfg.get("target_quality") is not None and (wait_h > 0 or bool(cutoff_t)))
        or (eff.enabled and eff.mode in {"wait_quality", "wait_then_upgrade"} and (wait_h > 0 or bool(cutoff_t)))
    )
    return should_wait, target_rank, target_q, wait_h, cutoff_t, eff


def evaluate_confirmed_slot_upgrade_handoff(
    db: Session,
    task: Task,
    *,
    season: int,
    episode: int,
    slot_entry: Mapping[str, Any],
    upgrade_candidate: Mapping[str, Any],
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """已确认入库后，将高画质候选交由独立洗版规则评估（绝不走补漏二次转存；关闭洗版策略时严格 fail-closed）。"""
    task_id = _positive_int(getattr(task, "id", None))
    if task_id is None:
        raise ValueError("evaluate_confirmed_slot_upgrade_handoff 要求有效的持久化 task.id")
    slot_key = make_slot_key(season, episode)
    now = _ensure_utc(now_utc)
    now_iso = _to_utc_iso(now)
    global_qp = get_drama_quality_policy(db)
    policy = resolve_effective_quality_policy(global_qp, task_or_data=task)

    def _skip(reason: str) -> dict[str, Any]:
        return {
            "action": "skipped_by_wash_policy",
            "should_wash": False,
            "slot_key": slot_key,
            "task_id": task_id,
            "evaluated_at": now_iso,
            "reason": reason,
        }

    cand_url = str(upgrade_candidate.get("url") or "").strip()
    if not cand_url:
        return _skip("候选缺少有效分享链接，跳过洗版移交")
    if not policy.enabled or str(policy.mode or "").strip().lower() not in {"upgrade", "wait_then_upgrade"}:
        return _skip("当前任务未启用自动洗版策略，保留已入库版本")

    cand_name = str(upgrade_candidate.get("file_name") or "").strip()
    cand_size = _positive_int(upgrade_candidate.get("file_size"))
    cand_q = parse_media_quality(cand_name, file_size=cand_size, parent_path=str(upgrade_candidate.get("parent_dir") or "") or None)
    # 若文件名已可解析画质则以实测为准，避免外部错报 quality_rank 抬高画质
    cand_rank = int(cand_q.rank) if cand_name else int(upgrade_candidate.get("quality_rank") or 1)
    to_label = str(cand_q.label if cand_name and cand_q.label != "unknown" else (upgrade_candidate.get("quality_label") or cand_q.label or "unknown"))

    old_rank = int(slot_entry.get("dispatched_quality_rank") or 1)
    old_size = _positive_int(slot_entry.get("cloud_file_size"))
    cutoff_rank = QUALITY_LABEL_TO_RANK.get(policy.cutoff_quality, 4)

    if cand_rank <= old_rank:
        return _skip("候选画质未高于当前已入库版本，无需洗版")
    if old_rank >= cutoff_rank:
        return _skip(f"当前已入库画质已达封顶目标 {policy.cutoff_quality.upper()}，无需洗版")
    min_mb = int(policy.upgrade_min_bytes_4k_mb or 0) if cand_rank >= 4 else int(policy.upgrade_min_bytes_1080p_mb or 0)
    if min_mb > 0 and cand_size is not None and cand_size < min_mb * 1024 * 1024:
        return _skip(f"候选体积低于防假高画质下限 {min_mb} MiB，跳过洗版")
    raw_ratio = getattr(policy, "upgrade_min_size_ratio", 1.0)
    try:
        ratio = float(1.0 if raw_ratio is None else raw_ratio)
    except (TypeError, ValueError):
        ratio = 1.0
    if ratio < 0 or not math.isfinite(ratio):
        ratio = 1.0
    if ratio > 0 and old_size and cand_size is not None and cand_size < math.ceil(old_size * ratio):
        return _skip("候选体积涨幅未达洗版比例门槛，跳过洗版")

    handoff_fp = hashlib.sha256(f"{task_id}|{slot_key}|{_canonical_share_url(cand_url)}|{cand_name.lower()}".encode("utf-8")).hexdigest()[:16]
    return {
        "action": "handed_off_to_wash",
        "should_wash": True,
        "handoff_id": f"wash-{handoff_fp}",
        "slot_key": slot_key,
        "season": int(season),
        "episode": int(episode),
        "from_quality": str(slot_entry.get("dispatched_quality_label") or "unknown"),
        "to_quality": to_label,
        "candidate_url": cand_url,
        "candidate_file_name": cand_name,
        "candidate_passcode": str(upgrade_candidate.get("passcode") or "").strip(),
        "candidate_file_size": cand_size,
        "evaluated_at": now_iso,
        "reason": f"已确认首次入库，已将 {to_label} 候选移交独立洗版队列",
        "old_file_action": policy.old_file_action,
        "task_id": task_id,
    }


def _collect_valid_candidates_within_budget(
    task: Task,
    *,
    season: int,
    episode: int,
    budget: int,
    prior_fps: Sequence[str],
    search_candidates: Callable[[Task, int, int, int], Sequence[GapCandidate]],
    tmdb_names: Sequence[str],
    tmdb_season_count: int,
    expected_aired_count: int,
    seen_round: set[str] | None = None,
) -> tuple[list[tuple[GapCandidate, MediaQualityInfo]], list[str], int, list[str]]:
    if budget <= 0:
        return [], list(prior_fps), 0, []
    round_seen = seen_round if seen_round is not None else set()
    prior_set = set(prior_fps)
    scanned_fps = list(prior_fps)
    valid: list[tuple[GapCandidate, MediaQualityInfo]] = []
    rejected_reasons: list[str] = []
    attempts = 0

    for cand in list(search_candidates(task, season, episode, budget) or ()):
        if attempts >= budget:
            break
        fp = candidate_package_fingerprint(cand)
        if fp in round_seen or fp in prior_set:
            continue
        round_seen.add(fp)
        attempts += 1
        res = validate_gap_candidate(
            cand, task=task, target_season=season, target_episode=episode,
            tmdb_names=tmdb_names, tmdb_season_count=tmdb_season_count, expected_aired_episodes=expected_aired_count,
        )
        if res.accepted and res.quality is not None:
            valid.append((cand, res.quality))
        else:
            rejected_reasons.append(res.reason)
            if fp not in prior_set:
                prior_set.add(fp)
                scanned_fps.append(fp)

    valid.sort(key=lambda item: (int(item[1].rank), int(item[1].file_size or 0)), reverse=True)
    return valid, scanned_fps, attempts, rejected_reasons


def _pick_stored_best_candidate(slot_entry: Mapping[str, Any]) -> tuple[GapCandidate, int, str] | None:
    best = slot_entry.get("best_candidate")
    if not isinstance(best, Mapping) or not str(best.get("url") or "").strip():
        return None
    cand = GapCandidate(
        url=str(best.get("url") or ""),
        file_name=str(best.get("file_name") or ""),
        fid=str(best.get("fid") or ""),
        file_size=_positive_int(best.get("file_size")),
        parent_dir=str(best.get("parent_dir") or ""),
        share_title=str(best.get("share_title") or ""),
        passcode=str(best.get("passcode") or ""),
    )
    return cand, int(best.get("quality_rank") or 1), str(best.get("quality_label") or "unknown")
