from __future__ import annotations

import inspect
import logging
import os
import posixpath
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, TypeVar
from zoneinfo import ZoneInfo

from natsort import natsorted
from treelib import Tree

from app.core.errors import bad_request
from app.core.settings import settings
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.magic_rename import MagicRename
from app.extensions.runtime.retry_utils import RetryResult, retry_call, summarize_payload
from app.services.media_parser import ARCHIVE_EXTS as _ARCHIVE_EXTS, DirEpisodeSummary, VIDEO_EXTS_WITH_CAS as _VIDEO_EXTS, extract_existing_dest_episodes, summarize_directory_episodes


logger = logging.getLogger(__name__)

_FILE_DETAIL_LOG_LIMIT = 500



class SkipTask(Exception):
    pass


T = TypeVar("T")


def _validate_code_status(action: str, resp: Any) -> RetryResult:
    if not isinstance(resp, dict):
        return RetryResult(value=resp, ok=True)
    status = resp.get("status")
    if status is not None and status not in (200, "200"):
        return RetryResult(
            value=resp,
            ok=False,
            error_message=f"{action} status={status} message={resp.get('message') or ''} resp={summarize_payload(resp)}",
        )
    code = resp.get("code")
    if code is not None and code not in (0, "0"):
        return RetryResult(
            value=resp,
            ok=False,
            error_message=f"{action} code={code} message={resp.get('message') or ''} resp={summarize_payload(resp)}",
        )
    return RetryResult(value=resp, ok=True)


def _parse_enddate(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        logger.debug("drama_executor parse enddate failed value=%r: %s", value, exc)
        return None


def evaluate_drama_schedule_skip_reason(task_data: dict[str, Any], *, line: Callable[[str], Any] | None = None) -> str | None:
    """校验追剧任务调度条件（截止日期/运行星期），返回跳过原因；None 表示允许运行。"""

    def _emit(text: str) -> None:
        if line is not None:
            line(text)

    extra = task_data.get("extra") or {}
    allow_once = bool(task_data.get("allow_once") or extra.get("allow_once") or task_data.get("force_bypass_quality_wait"))
    if task_data.get("startfid"):
        task_data.setdefault("_anchor_primary", task_data.get("shareurl"))
    bypass_runweek = bool(task_data.get("bypass_runweek"))
    runweek_mode = str(extra.get("runweek_mode") or "manual").strip().lower()
    runweek = extra.get("runweek") or []
    enddate = _parse_enddate(task_data.get("enddate"))
    now = now_shanghai()
    _emit(f"执行时间: {now.strftime('%Y-%m-%d %H:%M:%S')}")
    if enddate and now.date() > enddate:
        _emit(f"跳过: 已超过截止日期 {enddate.isoformat()}")
        return "已超过截止日期"
    if allow_once:
        _emit("运行一次: 忽略按星期运行限制")
        return None
    if bypass_runweek:
        _emit("手动单次运行: 忽略按星期运行限制")
        return None
    if runweek_mode == "auto" or not runweek:
        from app.services.drama_share_queue_policy import airs_today, auto_runweek_bypass, finished_and_idle
        from app.services.drama_search_batch import schedule_context
        from sqlalchemy.exc import SQLAlchemyError

        if not task_data.get("tmdb_details") and not task_data.get("tmdb_detail"):
            try:
                task_data = schedule_context(task_data)
            except (SQLAlchemyError, TypeError, ValueError) as exc:
                logger.warning("追剧调度缓存不可用 %s", type(exc).__name__)
        bypass = auto_runweek_bypass(task_data, now)
        if finished_and_idle(task_data, now) and bypass != "换链后首次转存":
            reason = "已完结并追平，没有待补集或画质升级，跳过本次定时检查"
            _emit(reason)
            return reason
    if runweek_mode == "auto":
        if airs_today(task_data, now):
            _emit("今天有新集播出，本次忽略历史更新星期")
            return None
        days = task_data.get("tmdb_episode_weekdays") or task_data.get("tmdb_update_weekdays") or []
        try:
            week = set(int(x) for x in (days or []))
        except Exception:
            week = set()
        week = {int(x) for x in week if 1 <= int(x) <= 7}
        if not week:
            _emit("无法自动识别运行星期，本次放行")
            return None
        if now.isoweekday() not in week:
            if bypass:
                _emit(f"{bypass}放行: 本次忽略自动星期限制 {sorted(week)}")
                return None
            _emit(f"跳过: 星期 {now.isoweekday()} 不在 {sorted(list(week))}")
            return "不在允许运行的星期范围内"
        return None
    if not runweek:
        _emit("未配置运行星期: 默认允许运行")
        return None
    try:
        week = set(int(x) for x in runweek)
    except Exception:
        week = set()
    week = {int(x) for x in week if 1 <= int(x) <= 7}
    if not week:
        _emit("跳过: 未配置运行星期")
        return "未配置运行星期"
    if now.isoweekday() not in week:
        _emit(f"跳过: 星期 {now.isoweekday()} 不在 {sorted(list(week))}")
        return "不在允许运行的星期范围内"
    return None


def _normalize_name(name: str, ignore_extension: bool) -> str:
    normalized = name.strip().lower()
    if not ignore_extension:
        return normalized
    if "." in normalized:
        return normalized.rsplit(".", 1)[0]
    return normalized


def _has_file_extension(name: str) -> bool:
    _base, ext = os.path.splitext(str(name or "").strip())
    return len(str(ext or "")) > 1


def _is_video_name(name: str) -> bool:
    _base, ext = os.path.splitext(str(name or "").strip())
    return bool(ext) and ext.lower() in _VIDEO_EXTS


def _is_archive_name(name: str) -> bool:
    _base, ext = os.path.splitext(str(name or "").strip())
    return bool(ext) and ext.lower() in _ARCHIVE_EXTS


def is_dir(payload: dict[str, Any]) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("file_type") is not None:
        value = str(payload.get("file_type"))
        if value in ("0", "dir", "folder"):
            return True
        if value in ("1", "file"):
            return False
    return False


def get_name(payload: dict[str, Any]) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    )


def get_fid(payload: dict[str, Any]) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def _get_fid_token(payload: dict[str, Any]) -> str | None:
    value = payload.get("fid_token") or payload.get("share_fid_token") or payload.get("token")
    if value is None:
        return None
    return str(value)


def get_updated_at(payload: dict[str, Any]):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


# 兼容旧私有符号别名（供内部与历史单测平滑过渡）
_is_dir = is_dir
_get_name = get_name
_get_fid = get_fid
_get_updated_at = get_updated_at


@dataclass(slots=True)
class DramaPlanItem:
    fid: str
    fid_token: str | None
    origin_name: str
    target_name: str
    ep_key: str | None = None
    quality_fallback: bool = False
    replace_target: Any = None
    quality_label: str = ""
    file_size: int = 0
    target_season_dir: str = ""
    fingerprints: dict[str, str] | None = None



def now_shanghai() -> datetime:
    """v2.66.0 统一时钟源：播出日与排班按 Asia/Shanghai。"""
    try:
        return datetime.now(ZoneInfo("Asia/Shanghai"))
    except KeyError:
        return datetime.now(timezone(timedelta(hours=8)))


def now_utc_iso_z() -> str:
    """v2.66.0 统一时钟源：所有落库时间戳一律 UTC+Z。"""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _extract_canonical_se(name: str, *, full_path: str = "") -> tuple[int | None, int | None]:
    try:
        from app.services import library_episode_dedup

        sig = library_episode_dedup.extract_episode_signature(str(name or ""), full_path=str(full_path or ""))
        ep = sig.get("episode")
        sn = sig.get("season")
        if ep is not None and int(ep) > 0:
            return int(sn if sn is not None else 1), int(ep)
    except Exception as exc:
        logger.debug("extract canonical (season, ep) skipped name=%s err=%s", name, exc)
    return None, None


class DramaExecutorCoreMixin:
    def _plan_transfer(self, *, share_files, dest_file_list):
        """Apply the logical boundary before the legacy planner considers timestamps."""
        from .share_plan import apply_start_anchor

        share_files = apply_start_anchor(self, share_files)
        return super()._plan_transfer(share_files=share_files, dest_file_list=dest_file_list)

    def _sync_share_dir_stage_items(self, *, sorted_items, **kwargs):
        from app.services.drama_start_anchor import anchor_candidates

        if anchor := getattr(self, "_start_anchor", None):
            directories = [item for item in sorted_items if is_dir(item)]
            files = anchor_candidates([item for item in sorted_items if not is_dir(item)], anchor,
                                      self.task_data.get("extra") or {})
            sorted_items = directories + files
        return super()._sync_share_dir_stage_items(sorted_items=sorted_items, **kwargs)

    def __init__(self, *, adapter: Any, task_data: dict[str, Any], log: ExecutionLog | None = None):
        from app.services.drama_quality_policy import EffectiveQualityPolicy, normalize_quality_state

        from .multi_version import drama_destination_options

        self.adapter = adapter
        extra = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
        options = drama_destination_options({**extra, **task_data})
        self.coexist = options["allow_multi_version_coexist"]
        task_data.update(options)
        self.task_data = task_data
        self.log = log
        self.destinations = None
        self.transfer_count = 0
        self.changed_relative_dirs: set[str] = set()
        self.saved_history_entries: list[dict[str, str | None]] = []
        self._subdir_sync_failures = 0
        self.history_name_set = self._build_history_name_set(self._load_transfer_history())
        # v2.20 Q3 + Q5: 配额耗尽降级与风控文件统计
        self.partial_reason: str | None = None
        self.partial_message: str | None = None
        self.missing_episodes: list[str] = []
        self.risk_file_count: int = 0
        self.risk_file_names: list[str] = []
        # v2.59.0 Stage 1+2: 画质策略、等待窗口与自动洗版运行态
        raw_qp = task_data.get("effective_quality_policy")
        self.quality_policy: EffectiveQualityPolicy | None = raw_qp if isinstance(raw_qp, EffectiveQualityPolicy) else None
        self.quality_state: dict[str, Any] = normalize_quality_state(task_data.get("quality_state"))
        self.quality_state_dirty: bool = False
        init_saved_eps = task_data.get("quality_saved_ep_keys")
        self.quality_saved_ep_keys: set[str] = (
            {str(k).strip() for k in init_saved_eps if str(k or "").strip()}
            if isinstance(init_saved_eps, (set, list, tuple))
            else set()
        )
        self.quality_waiting_ep_keys: set[str] = set()
        self.quality_waiting_count: int = 0
        self.quality_now_utc: datetime | None = task_data.get("quality_now_utc") if isinstance(task_data.get("quality_now_utc"), datetime) else None
        raw_detailed = task_data.get("library_existing_episodes_detailed")
        self.library_existing_episodes_detailed: dict[str, list[Any]] = raw_detailed if isinstance(raw_detailed, dict) else {}
        self.manual_full_upgrade: bool = bool(task_data.get("manual_full_upgrade"))
        self.quality_upgrade_count: int = 0
        self.quality_upgraded_details: list[dict[str, Any]] = []
        self._last_renamed_fid: str = ""
        self._renamed_fids_map: dict[str, str] = {}

    @staticmethod
    def _is_quota_or_space_error(payload: Any, message: str = "") -> bool:
        """v2.20 Q3: 识别 31001 空间不足或网盘配额耗尽类错误（触发 partial 降级，不再重试）。"""
        if isinstance(payload, dict):
            raw_code = payload.get("code")
            if raw_code is not None and str(raw_code).strip() == "31001":
                return True
            data = payload.get("data")
            if isinstance(data, dict) and data.get("code") is not None and str(data.get("code")).strip() == "31001":
                return True
        msg_lower = str(message or "").lower()
        return any(
            kw in msg_lower
            for kw in ("空间不足", "容量不足", "配额", "当日转存", "quota", "insufficient space", "no space", "capacity limit", "quark_code=31001")
        )

    def _record_risk_files_from_payload(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        data = payload.get("data")
        if not isinstance(data, dict):
            return
        cnt = int(data.get("risk_file_count") or 0)
        names = data.get("risk_file_names")
        if isinstance(names, list) and names:
            added = 0
            for n in names:
                s = str(n or "").strip()
                if s and s not in self.risk_file_names:
                    self.risk_file_names.append(s)
                    added += 1
            if added > 0:
                self.risk_file_count += added
                self._line(f"WARN: 风控文件 {added} 个已跳过")
        elif cnt > 0:
            self.risk_file_count += cnt
            self._line(f"WARN: 风控文件 {cnt} 个已跳过")

    def _set_stage(self, stage: str | None) -> None:
        if self.log:
            self.log.set_stage(stage)

    def _section(self, title: str) -> None:
        if self.log:
            self.log.section(title)

    def _line(self, text: str = "") -> None:
        if self.log:
            self.log.line(text)

    def _line_file_details(self, entries: list[tuple[str, str]]) -> None:
        for idx, (origin, target) in enumerate(entries[:_FILE_DETAIL_LOG_LIMIT], start=1):
            origin_name = str(origin or "").strip()
            target_name = str(target or "").strip()
            if origin_name and target_name and origin_name != target_name:
                self._line(f"  {idx}. {origin_name} → {target_name}")
            else:
                self._line(f"  {idx}. {target_name or origin_name}")
        overflow = len(entries) - _FILE_DETAIL_LOG_LIMIT
        if overflow > 0:
            self._line(f"  ...（还有 {overflow} 个文件未列出）")

    def _normalize_relative_dir(self, relative_path: str | None) -> str:
        text = str(relative_path or "").strip().strip("/")
        return text

    def _join_relative_dir(self, parent_relative_path: str | None, child_name: str | None) -> str:
        parent = self._normalize_relative_dir(parent_relative_path)
        child = str(child_name or "").strip().strip("/")
        if not parent:
            return child
        if not child:
            return parent
        return f"{parent}/{child}"

    def _mark_changed_dir(self, relative_path: str | None) -> None:
        self.changed_relative_dirs.add(self._normalize_relative_dir(relative_path))

    def _load_transfer_history(self) -> list[dict[str, str | None]]:
        raw = self.task_data.get("transferred_history")
        if not isinstance(raw, list):
            return []
        result: list[dict[str, str | None]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            origin_name = str(item.get("origin_name") or "").strip() or None
            target_name = str(item.get("target_name") or "").strip() or None
            saved_fid = str(item.get("saved_fid") or "").strip() or None
            saved_at = str(item.get("saved_at") or "").strip() or None
            if not origin_name and not target_name:
                continue
            result.append(
                {
                    "origin_name": origin_name,
                    "target_name": target_name,
                    "saved_fid": saved_fid,
                    "saved_at": saved_at,
                    "relative_dir": str(item.get("relative_dir") or "").strip("/"),
                }
            )
        return result

    def _history_name_key(self, name: str | None, relative: str | None = "") -> str:
        text = str(name or "").strip()
        if not text:
            return ""
        if self.task_data.get("auto_season_subdir") and relative:
            text = self._join_relative_dir(relative, text)
        return _normalize_name(text, bool(self.task_data.get("ignore_extension")))

    def _build_history_name_set(self, entries: list[dict[str, str | None]]) -> set[str]:
        names: set[str] = set()
        for item in entries:
            for key in ("origin_name", "target_name"):
                normalized = self._history_name_key(item.get(key), item.get("relative_dir"))
                if normalized:
                    names.add(normalized)
        return names

    def _is_history_transferred(self, *, origin_name: str, target_name: str, relative_dir: str = "") -> bool:
        if not bool(self.task_data.get("skip_transferred_history_enabled")):
            return False
        candidates = {
            self._history_name_key(origin_name, relative_dir),
            self._history_name_key(target_name, relative_dir),
        }
        candidates.discard("")
        if not candidates:
            return False
        return any(item in self.history_name_set for item in candidates)

    def _record_final_history_entry(
        self,
        *,
        origin_name: str,
        final_name: str,
        fid: str = "",
        relative_dir: str = "",
        file_size: int | None = None,
    ) -> None:
        """v2.66.0: 重命名落地后写入最终文件名、规范 (season, ep) 与 UTC+Z 时间戳。"""
        origin = str(origin_name or "").strip() or None
        target = str(final_name or origin or "").strip() or None
        if not origin and not target:
            return
        sn, ep = _extract_canonical_se(target or origin or "", full_path=relative_dir)
        entry: dict[str, Any] = {
            "origin_name": origin,
            "target_name": target,
            "saved_fid": str(fid or "").strip() or None,
            "file_size": file_size,
            "saved_at": now_utc_iso_z(),
        }
        if relative_dir:
            entry["relative_dir"] = relative_dir
        if self.task_data.get("auto_season_subdir"):
            from .season_subdir import explicit_season, season_dir_number

            if ep is None and origin:
                _, ep = _extract_canonical_se(origin, full_path=relative_dir)
            season = explicit_season(target or "", origin or "")
            if season is None:
                season = season_dir_number(relative_dir or self.task_data.get("savepath"), self.task_data["season_folder_template"])
            if season is not None:
                sn = season
        if sn is not None and ep is not None:
            entry["season"] = int(sn)
            entry["episode"] = int(ep)
            entry["ep_key"] = f"S{int(sn):02d}E{int(ep):02d}"
        replaced = False
        for i, prev in enumerate(self.saved_history_entries):
            if origin and prev.get("origin_name") == origin and prev.get("relative_dir", "") == relative_dir:
                self.saved_history_entries[i] = entry
                replaced = True
                break
        if not replaced:
            self.saved_history_entries.append(entry)
        for value in (origin, target):
            normalized = self._history_name_key(value, relative_dir)
            if normalized:
                self.history_name_set.add(normalized)

    def _record_quality_saved_episode(self, ep_key: str, *, was_fallback: bool = False) -> None:
        """真实转存落地后再更新 quality_state（避免转存失败或配额耗尽提前清空 pending_episodes）。"""
        key = str(ep_key or "").strip()
        if not key:
            return
        self.quality_saved_ep_keys.add(key)
        self.quality_waiting_ep_keys.discard(key)
        self.quality_waiting_count = len(self.quality_waiting_ep_keys - self.quality_saved_ep_keys)
        pending = self.quality_state.setdefault("pending_episodes", {})
        if key in pending:
            pending.pop(key, None)
            self.quality_state_dirty = True
        if was_fallback:
            streak = int(self.quality_state.get("miss_high_streak") or 0) + 1
            self.quality_state["miss_high_streak"] = streak
            if streak >= 3:
                self.quality_state["high_quality_unavailable_hint"] = True
            self.quality_state_dirty = True
        elif self.quality_policy is not None and self.quality_policy.enabled:
            if self.quality_state.get("miss_high_streak") or self.quality_state.get("high_quality_unavailable_hint"):
                self.quality_state["miss_high_streak"] = 0
                self.quality_state["high_quality_unavailable_hint"] = False
                self.quality_state_dirty = True
