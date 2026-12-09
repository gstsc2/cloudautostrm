from __future__ import annotations

import inspect
import logging
import os
import posixpath
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, TypeVar
from zoneinfo import ZoneInfo

from natsort import natsorted
from treelib import Tree

from app.core.errors import bad_request
from app.core.settings import settings
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.magic_rename import MagicRename
from app.extensions.runtime.retry_utils import RetryResult, retry_call, summarize_payload


logger = logging.getLogger(__name__)

_FILE_DETAIL_LOG_LIMIT = 500


_VIDEO_EXTS = {
    ".3g2",
    ".3gp",
    ".asf",
    ".mp4",
    ".mkv",
    ".avi",
    ".divx",
    ".f4v",
    ".flv",
    ".m4v",
    ".m2t",
    ".m2ts",
    ".mk3d",
    ".mov",
    ".mp2ts",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogm",
    ".ogv",
    ".qt",
    ".rm",
    ".rmvb",
    ".tp",
    ".trp",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
    ".xvid",
    ".iso",
    ".cas",
}
_ARCHIVE_EXTS = {".zip", ".rar", ".7z"}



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
    allow_once = bool(extra.get("allow_once"))
    runweek_mode = str(extra.get("runweek_mode") or "manual").strip().lower()
    runweek = extra.get("runweek") or []
    enddate = _parse_enddate(task_data.get("enddate"))
    # P2-2 (M-24): 追剧截止日期与星期判断统一采用东八区 Asia/Shanghai，避免 UTC 凌晨跨日误判
    try:
        from zoneinfo import ZoneInfo

        sh_tz = ZoneInfo("Asia/Shanghai")
    except Exception:
        from datetime import timedelta

        sh_tz = timezone(timedelta(hours=8))
    now = datetime.now(sh_tz)
    _emit(f"执行时间: {now.strftime('%Y-%m-%d %H:%M:%S')}")
    if enddate and now.date() > enddate:
        _emit(f"跳过: 已超过截止日期 {enddate.isoformat()}")
        return "已超过截止日期"
    if allow_once:
        _emit("运行一次: 忽略按星期运行限制")
        return None
    if runweek_mode == "auto":
        tmdb_id = int(task_data.get("tmdb_id") or 0)
        tmdb_media_type = str(task_data.get("tmdb_media_type") or "").strip().lower()
        if tmdb_id <= 0 or tmdb_media_type != "tv":
            _emit("跳过: 自动识别运行星期需要绑定 TMDB TV")
            return "未绑定 TMDB TV"
        if not bool(task_data.get("tmdb_configured")):
            _emit("跳过: TMDB 未配置，无法自动识别运行星期")
            return "TMDB 未配置"
        days = task_data.get("tmdb_episode_weekdays") or task_data.get("tmdb_update_weekdays") or []
        try:
            week = set(int(x) for x in (days or []))
        except Exception:
            week = set()
        week = {int(x) for x in week if 1 <= int(x) <= 7}
        if not week:
            _emit("跳过: 无法自动识别运行星期")
            return "无法自动识别运行星期"
        if now.isoweekday() not in week:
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


class DramaTaskExecutor:
    def __init__(self, *, adapter: Any, task_data: dict[str, Any], log: ExecutionLog | None = None):
        from app.services.drama_quality_policy import EffectiveQualityPolicy, normalize_quality_state

        self.adapter = adapter
        self.task_data = task_data
        self.log = log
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
                }
            )
        return result

    def _history_name_key(self, name: str | None) -> str:
        text = str(name or "").strip()
        if not text:
            return ""
        return _normalize_name(text, bool(self.task_data.get("ignore_extension")))

    def _build_history_name_set(self, entries: list[dict[str, str | None]]) -> set[str]:
        names: set[str] = set()
        for item in entries:
            for key in ("origin_name", "target_name"):
                normalized = self._history_name_key(item.get(key))
                if normalized:
                    names.add(normalized)
        return names

    def _is_history_transferred(self, *, origin_name: str, target_name: str) -> bool:
        if not bool(self.task_data.get("skip_transferred_history_enabled")):
            return False
        candidates = {
            self._history_name_key(origin_name),
            self._history_name_key(target_name),
        }
        candidates.discard("")
        if not candidates:
            return False
        return any(item in self.history_name_set for item in candidates)

    def _remember_saved_history(self, *, saved_fids: list[str], plan: list[DramaPlanItem]) -> None:
        if not saved_fids or not plan:
            return
        saved_at = datetime.now(timezone.utc).isoformat()
        limit = min(len(saved_fids), len(plan))
        for idx in range(limit):
            saved_fid = str(saved_fids[idx] or "").strip() or None
            item = plan[idx]
            origin_name = str(item.origin_name or "").strip() or None
            target_name = str(item.target_name or "").strip() or None
            if not origin_name and not target_name:
                continue
            entry = {
                "origin_name": origin_name,
                "target_name": target_name,
                "saved_fid": saved_fid,
                "saved_at": saved_at,
            }
            self.saved_history_entries.append(entry)
            for value in (origin_name, target_name):
                normalized = self._history_name_key(value)
                if normalized:
                    self.history_name_set.add(normalized)
            if item.ep_key:
                self._record_quality_saved_episode(item.ep_key, was_fallback=bool(item.quality_fallback))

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
            if int(self.quality_state.get("miss_high_streak") or 0) != 0:
                self.quality_state["miss_high_streak"] = 0
                self.quality_state_dirty = True

    @staticmethod
    def _coerce_quality_file_size(file_size: Any) -> int | None:
        if file_size is None or isinstance(file_size, bool):
            return None
        try:
            return int(file_size)
        except (TypeError, ValueError) as exc:
            logger.debug("coerce_quality_file_size invalid value=%r: %s", file_size, exc)
            return None

    def _is_upgrade_policy_active(self) -> bool:
        return bool(
            self.quality_policy is not None
            and self.quality_policy.enabled
            and self.quality_policy.mode in ("upgrade", "wait_then_upgrade")
        )

    def _lookup_library_existing_metas(self, origin_name: str) -> list[Any]:
        if not self._is_upgrade_policy_active() or not self.library_existing_episodes_detailed:
            return []
        if not _is_video_name(origin_name):
            return []
        from app.services.drama_quality_policy import derive_episode_key

        eff_mt = self.task_data.get("tmdb_media_type") or (
            "movie" if (self.quality_policy and self.quality_policy.profile == "movie") else "tv"
        )
        ep_key = derive_episode_key(
            origin_name,
            media_type=eff_mt,
            taskname=str(self.task_data.get("taskname") or ""),
        )
        return list(self.library_existing_episodes_detailed.get(ep_key) or [])

    def _precheck_quality_gate(
        self,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
        existing_metas: list[Any] | None = None,
    ) -> Any:
        """只读预判画质硬过滤（枪版/超体积/纯DV）、自动洗版四道护栏及本轮已转存同集跳过，不写 pending_episodes。"""
        if self.quality_policy is None or not self.quality_policy.enabled:
            return None
        if not _is_video_name(origin_name):
            return None
        from app.services.drama_quality_policy import QualityDecision, evaluate_episode_quality_decision

        size_int = self._coerce_quality_file_size(file_size)
        has_existing = bool(existing_metas)
        decision = evaluate_episode_quality_decision(
            origin_name,
            file_size=size_int,
            policy=self.quality_policy,
            quality_state=self.quality_state,
            now_utc=self.quality_now_utc,
            existing_in_library=has_existing,
            existing_metas=existing_metas or None,
            manual_full_upgrade=self.manual_full_upgrade,
            force_bypass_quality_wait=bool(self.task_data.get("force_bypass_quality_wait")),
            media_type=self.task_data.get("tmdb_media_type"),
            taskname=str(self.task_data.get("taskname") or ""),
            mutate_state=False,
        )
        label = context_label or origin_name
        if decision.action in (
            "skip_cam_blocked",
            "skip_oversize",
            "skip_dv_excluded",
            "skip_existing",
            "skip_existing_quality_ok",
        ):
            self._line(f"跳过: {decision.reason} file={label}")
            return decision
        if decision.ep_key in self.quality_saved_ep_keys:
            self._line(f"跳过: 本轮已转存同集版本（ep={decision.ep_key}） file={label}")
            return QualityDecision(
                action="skip_already_saved_ep",
                reason="本轮已转存同集版本",
                ep_key=decision.ep_key,
                quality=decision.quality,
            )
        return decision

    def _select_best_quality_entries(
        self,
        entries: list[dict[str, Any]],
        *,
        label_fn: Callable[[dict[str, Any]], str],
    ) -> list[dict[str, Any]]:
        """同批次存在多个非过滤候选命中同一 ep_key 时，按 (rank, prefer_hdr_bonus, file_size) 仅保留最高画质候选。"""
        if self.quality_policy is None or not self.quality_policy.enabled or len(entries) <= 1:
            return entries
        from app.services.drama_quality_policy import quality_candidate_sort_key

        best_idx_by_ep: dict[str, tuple[tuple[int, int, int], int, str]] = {}
        for idx, entry in enumerate(entries):
            dec = entry.get("q_decision")
            if dec is None:
                continue
            ek = str(dec.ep_key or "")
            if not ek:
                continue
            score = quality_candidate_sort_key(dec.quality, hdr_preference=self.quality_policy.hdr_preference)
            prev = best_idx_by_ep.get(ek)
            if prev is None or score > prev[0]:
                best_idx_by_ep[ek] = (score, idx, str(dec.quality.label))

        kept: list[dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            dec = entry.get("q_decision")
            if dec is None or not str(dec.ep_key or ""):
                kept.append(entry)
                continue
            ek = str(dec.ep_key)
            _score, win_idx, win_label = best_idx_by_ep[ek]
            if idx == win_idx:
                kept.append(entry)
            else:
                self._line(f"跳过: 同集择优保留更高画质版本（{win_label}） file={label_fn(entry)}")
        return kept

    def _commit_quality_decision(
        self,
        decision: Any,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
    ) -> bool:
        """对择优后的单集候选提交等待态或放行（返回 True=继续转存，False=挂起/跳过）。"""
        if decision is None:
            return True
        label = context_label or origin_name
        if decision.action in (
            "skip_cam_blocked",
            "skip_oversize",
            "skip_dv_excluded",
            "skip_already_saved_ep",
            "skip_existing",
            "skip_existing_quality_ok",
        ):
            return False
        if decision.ep_key in self.quality_saved_ep_keys:
            self._line(f"跳过: 本轮已转存同集版本（ep={decision.ep_key}） file={label}")
            return False
        if decision.action == "upgrade_replace":
            self._line(f"画质洗版放行: {decision.reason} file={label}")
            return True
        if decision.action == "wait_higher_quality":
            from app.services.drama_quality_policy import evaluate_episode_quality_decision

            size_int = self._coerce_quality_file_size(file_size)
            evaluate_episode_quality_decision(
                origin_name,
                file_size=size_int,
                policy=self.quality_policy,  # type: ignore[arg-type]
                quality_state=self.quality_state,
                now_utc=self.quality_now_utc,
                existing_in_library=False,
                force_bypass_quality_wait=False,
                ep_key=decision.ep_key,
                media_type=self.task_data.get("tmdb_media_type"),
                taskname=str(self.task_data.get("taskname") or ""),
                mutate_state=True,
            )
            self.quality_state_dirty = True
            self.quality_waiting_ep_keys.add(decision.ep_key)
            self.quality_waiting_count = len(self.quality_waiting_ep_keys - self.quality_saved_ep_keys)
            self._line(f"等待高画质: {decision.reason} file={label}")
            return False
        if decision.action == "save_wait_fallback":
            self._line(f"画质兜底放行: {decision.reason} file={label}")
        return True

    def _evaluate_quality_gate(
        self,
        *,
        origin_name: str,
        file_size: Any,
        context_label: str = "",
    ) -> Any:
        """v2.59.0 Stage 1: 对候选视频执行枪版/体积/纯DV过滤与等待高画质窗口判定。"""
        decision = self._precheck_quality_gate(
            origin_name=origin_name,
            file_size=file_size,
            context_label=context_label,
        )
        if decision is None:
            return None
        self._commit_quality_decision(
            decision,
            origin_name=origin_name,
            file_size=file_size,
            context_label=context_label,
        )
        return decision

    @staticmethod
    def _norm_cloud_path(raw: str | None) -> str:
        text = str(raw or "").strip().replace("\\", "/")
        if not text:
            return ""
        stripped = text.strip("/")
        return "/" if not stripped else "/" + stripped

    def _compose_saved_full_path(self, *, dest_relative_path: str, file_name: str) -> tuple[str, str]:
        base_save = self._norm_cloud_path(self.task_data.get("savepath") or "/") or "/"
        rel_clean = str(dest_relative_path or "").strip().strip("/")
        if rel_clean:
            dir_path = f"{base_save.rstrip('/')}/{rel_clean}" if base_save != "/" else f"/{rel_clean}"
        else:
            dir_path = base_save
        fn = str(file_name or "").strip().lstrip("/")
        full_path = f"{dir_path.rstrip('/')}/{fn}" if (dir_path != "/" and fn) else (f"/{fn}" if fn else dir_path)
        return dir_path, full_path

    def _would_collide_with_replace_target(
        self,
        *,
        target_name: str,
        dest_relative_path: str,
        replace_target: Any,
    ) -> bool:
        if replace_target is None or not target_name:
            return False
        old_full_path = self._norm_cloud_path(getattr(replace_target, "full_path", None))
        if not old_full_path:
            return False
        _dir_p, cand_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=target_name,
        )
        return cand_full_path.lower() == old_full_path.lower()

    def _handle_post_save_upgrade_replace(
        self,
        *,
        saved_fid: str,
        final_name: str,
        dest_relative_path: str,
        ep_key: str,
        new_quality_label: str,
        replace_target: Any,
    ) -> tuple[bool, str]:
        """v2.59.0 Stage 2: 先落地校验、再安全删旧闭环（防自删、暂存目录分流、跨账号保护、10盘安全回收、迅雷/光鸭物理强删前置阻断）。"""
        from app.db import session as _db_session
        from app.models.drive_account import DriveAccount
        from app.services import drive_trash
        from app.services.cache_freshness_coordinator import notify_mutation
        from app.services.dl302_strm import is_staging_path
        from app.services.dl302_strm_parts.delete_sync import apply_instant_cloud_delete_strm_sync
        from app.services.drama_quality_policy import record_upgraded_episode

        eff_fid = str(saved_fid or "").strip()
        if not eff_fid or replace_target is None:
            self._line(f"WARN: 洗版安全拦截：未拿到新文件有效 fid，保留旧文件不删 ep={ep_key}")
            return False, eff_fid

        old_fid = str(getattr(replace_target, "fid", "") or "").strip()
        old_full_path = self._norm_cloud_path(getattr(replace_target, "full_path", None))
        old_file_name = str(getattr(replace_target, "file_name", "") or "").strip()
        old_quality = str(getattr(replace_target, "quality_label", "") or "unknown")
        old_acc_id = getattr(replace_target, "account_id", None)
        old_acc_name = str(getattr(replace_target, "account_name", "") or "").strip()
        old_drive_type = str(getattr(replace_target, "drive_type", "") or "").strip().lower()
        if old_drive_type == "189":
            old_drive_type = "cloud189"

        savepath_raw = str(self.task_data.get("savepath") or "").strip()
        new_dir_path, new_full_path = self._compose_saved_full_path(
            dest_relative_path=dest_relative_path,
            file_name=final_name,
        )

        # 1. 防自删核验：必须存在有效旧定位，且新落地 fid 与路径均不得与旧文件相同
        if not old_fid and not old_full_path:
            self._line(f"WARN: 洗版安全拦截：旧文件缺少 fid 与路径信息，保留旧文件不删 ep={ep_key}")
            return False, eff_fid
        if (old_fid and eff_fid == old_fid) or (old_full_path and new_full_path.lower() == old_full_path.lower()):
            self._line(
                f"WARN: 洗版安全拦截：新落地文件与旧文件 fid/路径一致（防误删刚落盘新文件），已保留 fid={eff_fid} path={new_full_path}"
            )
            return False, eff_fid

        def _record_outcome(old_deleted: bool, skip_reason: str = "") -> None:
            record_upgraded_episode(
                self.quality_state,
                ep_key,
                from_quality=old_quality,
                to_quality=new_quality_label,
                old_name=old_file_name,
                new_name=final_name,
                old_deleted=old_deleted,
                now_utc=self.quality_now_utc,
            )
            self.quality_state_dirty = True
            self.quality_upgrade_count += 1
            self.quality_upgraded_details.append(
                {
                    "ep_key": ep_key,
                    "from_quality": old_quality,
                    "to_quality": new_quality_label,
                    "old_path": old_full_path,
                    "old_fid": old_fid,
                    "new_path": new_full_path,
                    "new_fid": eff_fid,
                    "old_deleted": bool(old_deleted),
                    "skip_delete_reason": skip_reason,
                }
            )

        # 2. 暂存目录分流：转存到暂存目录时，媒体库旧文件交由后续监控整理替换，不在此处提前删旧
        if is_staging_path(savepath_raw) or is_staging_path(new_dir_path):
            self._line(
                f"INFO: 洗版转存落点为暂存目录（{new_dir_path}），不在此处删除媒体库旧文件（{old_full_path or old_fid}），交由后续监控整理替换"
            )
            _record_outcome(False, "staging_path")
            return False, eff_fid

        # 3. 策略为保留旧文件（old_file_action == "keep"）
        if self.quality_policy is None or self.quality_policy.old_file_action != "recycle":
            self._line(
                f"INFO: 洗版升级完成（{ep_key}: {old_quality} → {new_quality_label}），策略为保留旧文件（keep）：{old_full_path or old_fid}"
            )
            _record_outcome(False, "keep_policy")
            return False, eff_fid

        # 4. 跨账号保护：严禁拿当前账号适配器去删其他账号的旧文件 fid
        cur_acc_name = str(
            self.task_data.get("_runtime_account_name")
            or getattr(self.adapter, "account_name", None)
            or self.task_data.get("account_name")
            or ""
        ).strip()
        cur_acc_id = self.task_data.get("_runtime_account_id")
        cur_drive_type = str(
            self.task_data.get("_runtime_drive_type")
            or getattr(self.adapter, "DRIVE_TYPE", None)
            or ""
        ).strip().lower()
        if cur_drive_type == "189":
            cur_drive_type = "cloud189"

        if (
            not cur_acc_name
            or not old_acc_name
            or cur_acc_name != old_acc_name
            or cur_acc_id is None
            or old_acc_id is None
            or int(cur_acc_id) <= 0
            or int(old_acc_id) <= 0
            or int(cur_acc_id) != int(old_acc_id)
            or (old_drive_type and cur_drive_type and old_drive_type != cur_drive_type)
        ):
            self._line(
                f"WARN: 洗版安全拦截（跨账号保护）：旧文件归属账号 {old_acc_name}(id={old_acc_id}) "
                f"与当前账号 {cur_acc_name}(id={cur_acc_id}) 不一致，保留旧文件不删"
            )
            _record_outcome(False, "cross_account")
            return False, eff_fid

        # 5. 10 盘安全回收能力校验：前置阻断迅雷/光鸭等无回收站且无软删隔离区的物理强删（AGENTS §8.4）
        eff_drive = old_drive_type or cur_drive_type
        can_safe, semantics, _supports_move = drive_trash.get_drive_safe_trash_capability(eff_drive)
        if not can_safe:
            self._line(
                f"WARN: 洗版安全拦截：网盘 {eff_drive or 'unknown'}（删除语义={semantics}）不支持回收站或 /_回收 软删隔离区，"
                f"严格阻断物理强删并保留旧文件：{old_full_path or old_fid}"
            )
            _record_outcome(False, "unsafe_drive_blocked")
            return False, eff_fid

        # 6. 执行可恢复删除（native 回收站或 /_回收 隔离区，永不物理强删）并联动缓存 + STRM/Emby 局部刷新
        try:
            with _db_session.SessionLocal() as db:
                trash_res = drive_trash.trash_drive_files(
                    db,
                    account_id=int(cur_acc_id),
                    fids=[old_fid] if old_fid else None,
                    paths=[old_full_path] if (not old_fid and old_full_path) else None,
                    dry_run=False,
                    confirm=True,
                    permanent=False,
                    deleted_by="drama_quality_upgrade",
                    reason=f"自动洗版升级 {ep_key}（{old_quality} → {new_quality_label}）",
                    trigger="drama_quality_upgrade",
                    adapter_override=self.adapter,
                    sync_strm_delete=False,
                    require_safe_trash=True,
                    path_hints={old_fid: old_full_path} if (old_fid and old_full_path) else None,
                )
                if not isinstance(trash_res, dict) or not bool(trash_res.get("ok")) or int(trash_res.get("trashed_count") or 0) <= 0:
                    msg = str((trash_res or {}).get("message") or "未删除任何文件") if isinstance(trash_res, dict) else "返回异常"
                    self._line(f"WARN: 洗版旧文件安全删除未生效（新文件已保留）：{msg}")
                    _record_outcome(False, "trash_noop")
                    return False, eff_fid

                acc_row = db.get(DriveAccount, int(cur_acc_id))
                parent_dir = posixpath.dirname(old_full_path) or "/" if old_full_path else new_dir_path
                try:
                    notify_mutation(
                        acc_row if acc_row is not None else {"id": int(cur_acc_id), "name": cur_acc_name, "drive_type": eff_drive},
                        [parent_dir],
                        write_through_done=True,
                        invalidate_adapter_cache=False,
                        source=f"drama_quality_upgrade:task_id={int(self.task_data.get('task_id') or 0)}",
                        wake_monitor=False,
                    )
                except Exception as mut_exc:
                    logger.warning("drama_quality_upgrade notify_mutation skipped: %s", mut_exc)

                if acc_row is not None and old_full_path:
                    res_targets = trash_res.get("targets") if isinstance(trash_res, dict) else None
                    synced_fid = (
                        str(res_targets[0].get("fid") or "").strip()
                        if isinstance(res_targets, list) and res_targets and isinstance(res_targets[0], dict)
                        else ""
                    ) or old_fid
                    try:
                        apply_instant_cloud_delete_strm_sync(
                            db,
                            account=acc_row,
                            deleted_items=[{"fid": synced_fid, "path": old_full_path, "is_dir": False}],
                            trigger="drama_quality_upgrade",
                        )
                    except Exception as strm_exc:
                        logger.warning("drama_quality_upgrade strm delete sync skipped: %s", strm_exc)

            self._line(
                f"OK: 洗版升级完成并安全移旧入回收站/隔离区 {ep_key}（{old_quality} → {new_quality_label}）：{old_full_path or old_fid}"
            )
            _record_outcome(True, "")
            return True, eff_fid
        except Exception as trash_exc:
            err_text = str(trash_exc).strip() or type(trash_exc).__name__
            self._line(f"WARN: 洗版旧文件安全删除失败（新文件已保留）：{err_text}")
            logger.warning("drama_quality_upgrade safe trash failed ep=%s old=%s err=%s", ep_key, old_full_path or old_fid, trash_exc)
            _record_outcome(False, f"trash_error:{err_text[:80]}")
            return False, eff_fid

    def _check_library_episode_dedup(
        self,
        origin_name: str,
        target_name: str | None = None,
        *,
        file_size: int | None = None,
        only_after_only: bool = False,
    ) -> tuple[bool, str | None]:
        """F-078 + R2-125: 按「作品 + 季/集/期号」及电影三级退化比对目标媒体库已有条目，并检查 extra.only_after_episode。"""
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        only_after_ep: int | None = None
        only_after_sn: int | None = None
        raw_ep = extra.get("only_after_episode")
        if raw_ep not in (None, "", 0, "0"):
            try:
                val = int(raw_ep)
                if val > 0:
                    only_after_ep = val
            except Exception as exc:
                logger.debug("解析 only_after_episode 失败: %s", exc)
        raw_sn = extra.get("only_after_season")
        if raw_sn not in (None, "", 0, "0"):
            try:
                val = int(raw_sn)
                if val > 0:
                    only_after_sn = val
            except Exception as exc:
                logger.debug("解析 only_after_season 失败: %s", exc)
        existing_keys = set() if only_after_only else self.task_data.get("library_existing_episodes")
        if not existing_keys and only_after_ep is None:
            return False, None
        from app.services.library_episode_dedup import should_skip_by_episode_dedup

        task_tmdb_id = self.task_data.get("tmdb_id")
        media_type = self.task_data.get("tmdb_media_type")
        taskname = str(self.task_data.get("taskname") or "")
        size_int: int | None = None
        if file_size is not None:
            try:
                size_int = int(file_size)
            except (TypeError, ValueError):
                size_int = None

        for cand in (origin_name, target_name):
            if not cand:
                continue
            skip, reason = should_skip_by_episode_dedup(
                cand,
                existing_keys=existing_keys,
                only_after_episode=only_after_ep,
                only_after_season=only_after_sn,
                file_size=size_int,
                task_tmdb_id=task_tmdb_id,
                media_type=media_type,
                taskname=taskname,
            )
            if skip:
                return True, reason
        return False, None

    def _retry(
        self,
        *,
        action: str,
        fn: Callable[[], T],
        validate: Callable[[T], RetryResult] | None = None,
    ) -> T:
        return retry_call(
            action=action,
            fn=fn,
            validate=validate,
            attempts=int(getattr(settings, "drama_runtime_retry_max_attempts", 3) or 3),
            backoff_seconds=float(getattr(settings, "drama_runtime_retry_backoff_seconds", 1.0) or 1.0),
            max_backoff_seconds=float(getattr(settings, "drama_runtime_retry_max_backoff_seconds", 8.0) or 8.0),
            jitter_ratio=float(getattr(settings, "drama_runtime_retry_jitter_ratio", 0.2) or 0.2),
            emit=self._line,
            log=logger,
        )

    def _ls_dir(self, pdir_fid: str) -> dict[str, Any]:
        listing = self._retry(
            action="ls_dir",
            fn=lambda: self.adapter.ls_dir(pdir_fid, max_items=0) or {},
            validate=lambda r: _validate_code_status("ls_dir", r),
        )
        self._record_risk_files_from_payload(listing)
        return listing

    def _mkdir(self, savepath: str) -> dict[str, Any]:
        return self._retry(
            action="mkdir",
            fn=lambda: self.adapter.mkdir(savepath),
            validate=lambda r: _validate_code_status("mkdir", r),
        )

    def _query_task(self, job_id: str) -> dict[str, Any]:
        return self._retry(
            action="query_task",
            fn=lambda: self.adapter.query_task(str(job_id)) or {},
            validate=lambda r: _validate_code_status("query_task", r),
        )

    def _try_get_dir_fid(self, dir_path: str) -> str | None:
        fids = self._retry(action="get_fids", fn=lambda: self.adapter.get_fids([dir_path]) or [])
        for item in fids:
            if (item.get("file_path") or item.get("path")) == dir_path and item.get("fid"):
                return str(item["fid"])
        if fids and fids[0].get("fid"):
            return str(fids[0]["fid"])
        return None

    def _ensure_dest_dir_fid(self, savepath: str) -> str:
        existing = self._try_get_dir_fid(savepath)
        if existing:
            return existing
        response = self._mkdir(savepath)
        if not response:
            raise RuntimeError("创建目录失败")
        created = self._try_get_dir_fid(savepath)
        if created:
            return created
        raise RuntimeError("创建目录失败")

    def _create_dest_subdir_fid(self, relative_path: str) -> str | None:
        """在保存目录下创建（或获取）子目录 fid，用于首次转存时按规则过滤子目录内容"""
        savepath = str(self.task_data.get("savepath") or "").rstrip("/")
        relative = self._normalize_relative_dir(relative_path)
        raw_path = f"/{savepath}/{relative}" if relative else f"/{savepath}"
        full_path = re.sub(r"/{2,}", "/", raw_path).rstrip("/") or "/"
        try:
            return self._ensure_dest_dir_fid(full_path)
        except Exception as exc:
            self._line(f"FAIL: 创建目录失败 {full_path} err={str(exc).strip() or type(exc).__name__}")
            return None

    def _list_dest_names(self, dest_fid: str, ignore_extension: bool) -> set[str]:
        listing = self._ls_dir(dest_fid)
        raw_items = (((listing or {}).get("data") or {}).get("list")) or []
        names: set[str] = set()
        for raw in raw_items:
            if _is_dir(raw):
                continue
            name = _get_name(raw)
            if not name:
                continue
            names.add(_normalize_name(name, ignore_extension))
        return names

    def _fetch_share_items(self, *, pwd_id: str, stoken: str, pdir_fid: str) -> list[dict[str, Any]]:
        def _validate(detail: dict[str, Any]) -> RetryResult:
            if not isinstance(detail, dict):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail invalid response: {summarize_payload(detail)}")
            status = detail.get("status")
            if status is not None and status not in (200, "200"):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail status={status} message={detail.get('message') or ''} resp={summarize_payload(detail)}")
            code = detail.get("code")
            if code is not None and code not in (0, "0"):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail code={code} message={detail.get('message') or ''} resp={summarize_payload(detail)}")
            data = detail.get("data")
            if not isinstance(data, dict) or data.get("list") is None:
                return RetryResult(value=detail, ok=False, error_message=f"get_detail missing list: {summarize_payload(detail)}")
            return RetryResult(value=detail, ok=True)

        detail = self._retry(action="get_detail", fn=lambda: self.adapter.get_detail(pwd_id, stoken, pdir_fid or ""), validate=_validate)
        self._record_risk_files_from_payload(detail)
        return (((detail or {}).get("data") or {}).get("list")) or []

    def _list_dest_dir_map(self, dest_fid: str) -> dict[str, str]:
        listing = self._ls_dir(dest_fid)
        raw_items = (((listing or {}).get("data") or {}).get("list")) or []
        result: dict[str, str] = {}
        for raw in raw_items:
            if not _is_dir(raw):
                continue
            name = _get_name(raw)
            fid = _get_fid(raw)
            if name and fid:
                result[name] = fid
        return result

    def _save_items(
        self,
        *,
        pwd_id: str,
        stoken: str,
        to_pdir_fid: str,
        items: list[dict[str, Any]],
        target_names: dict[str, str] | None = None,
    ) -> list[str]:
        plan: list[DramaPlanItem] = []
        all_dirs = True
        for raw in items:
            fid = str(_get_fid(raw)).strip()
            token = _get_fid_token(raw)
            name = _get_name(raw)
            if not _is_dir(raw):
                all_dirs = False
            if not fid:
                continue
            if not token:
                raise RuntimeError("分享列表缺少 fid_token，无法转存")
            target_name = str((target_names or {}).get(fid) or name)
            plan.append(
                DramaPlanItem(
                    fid=fid,
                    fid_token=str(token),
                    origin_name=str(name),
                    target_name=target_name,
                )
            )
        if not plan:
            return []
        saved_fids = self._save_with_saved_fids(
            pwd_id=pwd_id,
            stoken=stoken,
            dest_root_fid=to_pdir_fid,
            plan=plan,
            allow_empty_result=all_dirs,
        )
        self._remember_saved_history(saved_fids=saved_fids, plan=plan)
        return saved_fids

    def _save_items_tolerant(
        self,
        *,
        pwd_id: str,
        stoken: str,
        to_pdir_fid: str,
        items: list[dict[str, Any]],
        context: str,
        target_names: dict[str, str] | None = None,
    ) -> bool:
        """子目录同步中的容错转存：单项失败记日志并计数，不中断整个任务。"""
        self._last_saved_fids: list[str] = []
        try:
            self._last_saved_fids = (
                self._save_items(
                    pwd_id=pwd_id,
                    stoken=stoken,
                    to_pdir_fid=to_pdir_fid,
                    items=items,
                    target_names=target_names,
                )
                or []
            )
            return True
        except Exception as exc:
            self._subdir_sync_failures += 1
            self._line(f"FAIL: 转存失败 {context} err={str(exc).strip() or type(exc).__name__}")
            return False

    def _call_save_file(
        self,
        *,
        fid_list: list[str],
        fid_token_list: list[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: list[str],
    ) -> dict[str, Any]:
        try:
            params = inspect.signature(self.adapter.save_file).parameters
            if "file_names" in params:
                return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=file_names)
        except Exception as exc:
            logger.debug("drama_executor inspect save_file signature skipped: %s", exc)
        try:
            return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=file_names)
        except TypeError:
            return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken)

    def _extract_saved_fids(
        self,
        *,
        save_file_return: dict[str, Any] | None,
        query_task_return: dict[str, Any] | None,
    ) -> tuple[list[str], str]:
        def _normalize_saved_fids(values: Any) -> list[str]:
            if not isinstance(values, list):
                return []
            return [str(x).strip() for x in values]

        data = (save_file_return or {}).get("data") or {}
        if data.get("_sync") and data.get("save_as_top_fids") is not None:
            fids = _normalize_saved_fids(data.get("save_as_top_fids"))
            return fids, "save_file.data.save_as_top_fids"

        drive_type = str(getattr(self.adapter, "DRIVE_TYPE", "") or "")
        qdata = (query_task_return or {}).get("data") or {}
        save_as = (qdata.get("save_as") or {}) if isinstance(qdata, dict) else {}
        if drive_type == "uc":
            if save_as.get("save_as_select_top_fids") is not None:
                fids = _normalize_saved_fids(save_as.get("save_as_select_top_fids"))
                return fids, "query_task.data.save_as.save_as_select_top_fids"
        if save_as.get("save_as_top_fids") is not None:
            fids = _normalize_saved_fids(save_as.get("save_as_top_fids"))
            return fids, "query_task.data.save_as.save_as_top_fids"
        return [], "missing"

    def _recover_saved_fids_from_dir(
        self,
        *,
        dest_fid: str,
        file_names: list[str],
    ) -> tuple[list[str], str]:
        align = getattr(self.adapter, "align_saved_fids_from_dir", None)
        if not callable(align) or not file_names:
            return [], "missing"
        try:
            aligned = align(
                str(dest_fid),
                file_names,
                before_items={},
                max_items=1000,
                timeout_seconds=8,
                interval_seconds=0.5,
                accept_partial_best=True,
            )
        except Exception:
            return [], "missing"
        if not isinstance(aligned, list):
            return [], "missing"
        return [str(x).strip() for x in aligned], "adapter.align_saved_fids_from_dir"

    def _save_with_saved_fids(
        self,
        *,
        pwd_id: str,
        stoken: str,
        dest_root_fid: str,
        plan: list[DramaPlanItem],
        allow_empty_result: bool = False,
    ) -> list[str]:
        fid_list = [item.fid for item in plan]
        fid_token_list = [item.fid_token or "" for item in plan]
        file_names = [item.origin_name for item in plan]
        if any(not token for token in fid_token_list):
            raise RuntimeError("分享列表缺少 fid_token，无法转存")

        drive_type = str(getattr(self.adapter, "DRIVE_TYPE", "") or "")
        actual_save_fid = str(dest_root_fid)
        share_folder_fid = None
        if drive_type == "uc" and hasattr(self.adapter, "get_or_create_share_folder") and hasattr(self.adapter, "move_files_to_target"):
            share_folder_fid = self.adapter.get_or_create_share_folder()
            if share_folder_fid:
                actual_save_fid = str(share_folder_fid)
                self._line("使用中转目录: 来自：分享")
            else:
                self._line("获取中转目录失败，直接转存到目标目录")

        saved_fids: list[str] = []
        err_msg: str | None = None
        quota_hit = False
        idx = 0
        while idx < len(fid_list):
            batch_start = idx
            batch_fids = fid_list[idx : idx + 100]
            batch_tokens = fid_token_list[idx : idx + 100]
            batch_names = file_names[idx : idx + 100]
            idx += 100

            save_ret = self._call_save_file(
                fid_list=batch_fids,
                fid_token_list=batch_tokens,
                to_pdir_fid=actual_save_fid,
                pwd_id=str(pwd_id),
                stoken=str(stoken),
                file_names=batch_names,
            ) or {}
            save_code = save_ret.get("code")
            if save_code is not None and str(save_code).strip() == "410004":
                # Q2: 410004 文件已存在，按静默成功处理
                self._line("提示: 夸克返回 410004（文件已存在），按已存在静默继续")
                recovered, _ = self._recover_saved_fids_from_dir(dest_fid=actual_save_fid, file_names=batch_names)
                saved_fids.extend(recovered or ["" for _ in batch_names])
                continue
            if (save_code not in (0, "0", None)) or (save_ret.get("status") not in (200, "200", None)):
                err_msg = str(save_ret.get("message") or "转存失败")
                if self._is_quota_or_space_error(save_ret, err_msg):
                    quota_hit = True
                    self.partial_reason = "quota_exhausted"
                    self.partial_message = err_msg
                    for rem in plan[batch_start:]:
                        label = str(rem.target_name or rem.origin_name or "").strip()
                        if label and label not in self.missing_episodes:
                            self.missing_episodes.append(label)
                    self._line(
                        f"WARN: 命中空间/配额限制（reason=quota_exhausted）：{err_msg}，"
                        f"停止重试并保留已转存文件，未转存 {len(plan) - batch_start} 项"
                    )
                break

            qret = None
            is_sync_save = bool((save_ret.get("data") or {}).get("_sync") or save_ret.get("_sync"))
            job_id = str(
                (save_ret.get("data") or {}).get("task_id")
                or (save_ret.get("data") or {}).get("taskId")
                or save_ret.get("task_id")
                or save_ret.get("taskId")
                or ""
            ).strip()
            if job_id and not is_sync_save:
                self._line(f"转存任务 id: {job_id}")
                qret = self._query_task(str(job_id))
                status = ((qret.get("data") or {}).get("status"))
                if status not in (2, "2", None):
                    err_msg = str((qret.get("data") or {}).get("message") or qret.get("message") or "转存任务失败")
                    if self._is_quota_or_space_error(qret, err_msg):
                        quota_hit = True
                        self.partial_reason = "quota_exhausted"
                        self.partial_message = err_msg
                        for rem in plan[batch_start:]:
                            label = str(rem.target_name or rem.origin_name or "").strip()
                            if label and label not in self.missing_episodes:
                                self.missing_episodes.append(label)
                        self._line(
                            f"WARN: 转存任务命中空间/配额限制（reason=quota_exhausted）：{err_msg}，"
                            f"停止重试并保留已转存文件，未转存 {len(plan) - batch_start} 项"
                        )
                    break

            batch_saved, source = self._extract_saved_fids(save_file_return=save_ret, query_task_return=qret)
            matched_saved = sum(1 for fid in batch_saved if str(fid or "").strip())
            if matched_saved < len(batch_names):
                recovered, recovered_source = self._recover_saved_fids_from_dir(dest_fid=actual_save_fid, file_names=batch_names)
                recovered_matched = sum(1 for fid in recovered if str(fid or "").strip())
                if recovered_matched > matched_saved:
                    batch_saved = recovered
                    source = recovered_source
                    matched_saved = recovered_matched
            if batch_saved:
                self._line(f"saved_fids: {matched_saved}/{len(batch_saved)}（来源={source}）")
            else:
                self._line(f"saved_fids: 0（来源={source}）")
            saved_fids.extend(batch_saved)

        if err_msg and not quota_hit:
            raise RuntimeError(err_msg)
        matched_total = sum(1 for fid in saved_fids if str(fid or "").strip())
        if matched_total <= 0:
            if quota_hit:
                return []
            if allow_empty_result:
                self._line("提示: 转存任务完成但未返回转存后 fid 列表，当前按目录转存兜底继续")
                return []
            raise RuntimeError("转存任务完成但未返回转存后 fid 列表")

        if share_folder_fid and drive_type == "uc":
            self._set_stage("move_files")
            self._section("移动到目标目录")
            move_fids = [fid for fid in saved_fids if str(fid or "").strip()]
            self._line(f"移动文件数: {len(move_fids)}")
            move_ret = self.adapter.move_files_to_target(move_fids, str(dest_root_fid)) or {}
            if move_ret.get("code") not in (0, "0", None):
                raise RuntimeError(str(move_ret.get("message") or "移动失败"))

        if len(saved_fids) != len(plan):
            self._line(f"提示: saved_fids={len(saved_fids)} 与计划数={len(plan)} 不一致，将仅对齐前 {min(len(saved_fids), len(plan))} 项")
        elif matched_total != len(plan):
            self._line(f"提示: 已识别转存结果 {matched_total}/{len(plan)}，未识别项将跳过按 fid 后处理")
        self.transfer_count += matched_total
        return saved_fids

    def _allow_archives_for_task(self) -> bool:
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        addition = self.task_data.get("addition") if isinstance(self.task_data.get("addition"), dict) else {}
        unarchive_cfg = addition.get("auto_unarchive") if isinstance(addition.get("auto_unarchive"), dict) else {}
        return bool(extra.get("auto_unzip") or extra.get("include_archives") or unarchive_cfg.get("enable"))

    def _selected_fid_set(self) -> set[str] | None:
        """一次性「按勾选文件转存」白名单（来自预览弹窗 extra.selected_fids，不持久化到任务配置）。"""
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        raw = extra.get("selected_fids")
        if not isinstance(raw, (list, tuple, set)):
            return None
        fids = {str(x).strip() for x in raw if str(x or "").strip()}
        return fids or None

    def _task_exclude_keywords(self) -> list[str]:
        from app.services.monitor_organize.episode_seq import normalize_exclude_keywords

        if "exclude_keywords" in self.task_data and self.task_data.get("exclude_keywords") is not None:
            return normalize_exclude_keywords(self.task_data.get("exclude_keywords"))
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        return normalize_exclude_keywords(extra.get("exclude_keywords"))

    def _task_tmdb_season_skip_unmatched(self) -> bool:
        raw_top = self.task_data.get("tmdb_season_skip_unmatched")
        if isinstance(raw_top, bool):
            return raw_top
        extra = self.task_data.get("extra") if isinstance(self.task_data.get("extra"), dict) else {}
        raw_extra = extra.get("tmdb_season_skip_unmatched")
        return raw_extra if isinstance(raw_extra, bool) else False

    def _should_skip_tmdb_season_unmatched(
        self,
        file_name: str,
        *,
        parent_dir: str = "",
        variety_episode_mode: str | None = None,
        tmdb_media_type: str | None = None,
        tv_seasons_full: list[dict[str, Any]] | None = None,
        tmdb_title: str = "",
    ) -> bool:
        """v2.60.4: 仅当 tmdb_season 模式 + 上游非空季集表 + 0 候选未匹配时返回 True；
        有候选的 ambiguous/needs_confirm 正片与上游空数据均返回 False（绝不误扔正片）。"""
        if not self._task_tmdb_season_skip_unmatched():
            return False
        eff_mode = str(variety_episode_mode or self.task_data.get("variety_episode_mode") or "").strip().lower()
        if eff_mode != "tmdb_season":
            return False
        mt = str(tmdb_media_type or self.task_data.get("tmdb_media_type") or "").strip().lower()
        if mt == "movie":
            return False
        seasons_full = tv_seasons_full if tv_seasons_full is not None else self.task_data.get("tmdb_tv_seasons_full")
        if not isinstance(seasons_full, list) or not seasons_full:
            return False
        from app.services.monitor_organize.tmdb_season_matcher import TmdbEpisodeIndex, match_file_to_tmdb_episode

        cache_key = (id(seasons_full), str(tmdb_title or "").strip())
        idx_cache: dict[tuple[int, str], Any] = getattr(self, "_tmdb_season_idx_cache", None) or {}
        idx_obj = idx_cache.get(cache_key)
        if idx_obj is None:
            idx_obj = TmdbEpisodeIndex(seasons_full, show_title=str(tmdb_title or "").strip())
            idx_cache[cache_key] = idx_obj
            self._tmdb_season_idx_cache = idx_cache
        # 上游空数据 Fail-Safe：0 集时绝不跳过
        if not idx_obj.all_episodes:
            return False
        res = match_file_to_tmdb_episode(idx_obj, file_name, parent_dir=parent_dir)
        return (not res.matched) and (res.season is None or res.episode is None)

    def _build_subdir_rename_config(self) -> dict[str, Any]:
        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(str(self.task_data.get("taskname") or ""))
        conv_pattern, conv_replace = mr.magic_regex_conv(
            str(self.task_data.get("pattern") or ""),
            str(self.task_data.get("replace") or ""),
        )
        filter_only_mode = bool(conv_pattern.strip()) and not bool(conv_replace.strip())
        disable_guessit_fallback = bool(self.task_data.get("disable_guessit_tmdb_fallback_rename") or False)
        tmdb_series_title = str(self.task_data.get("tmdb_series_title") or "").strip() or None
        raw_year = self.task_data.get("tmdb_year")
        tmdb_year = int(raw_year) if isinstance(raw_year, int) else None
        return {
            "conv_pattern": conv_pattern,
            "can_tmdb_rename": (
                (not filter_only_mode)
                and (not disable_guessit_fallback)
                and (not conv_pattern.strip())
                and (not conv_replace.strip())
                and bool(tmdb_series_title)
            ),
            "tmdb_series_title": tmdb_series_title,
            "tmdb_media_type": str(self.task_data.get("tmdb_media_type") or "").strip().lower(),
            "tmdb_year": tmdb_year,
            "tmdb_tv_seasons": self.task_data.get("tmdb_tv_seasons") if isinstance(self.task_data.get("tmdb_tv_seasons"), list) else None,
            "tmdb_tv_seasons_full": (
                self.task_data.get("tmdb_tv_seasons_full")
                if isinstance(self.task_data.get("tmdb_tv_seasons_full"), list)
                else None
            ),
            "tv_tpl": str(self.task_data.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
            "movie_tpl": str(self.task_data.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
            "variety_episode_mode": str(self.task_data.get("variety_episode_mode") or "").strip() or None,
            "variety_extra_policy": str(self.task_data.get("variety_extra_policy") or "").strip().lower(),
            "variety_extra_keywords": (
                self.task_data.get("variety_extra_keywords")
                if isinstance(self.task_data.get("variety_extra_keywords"), (list, tuple))
                else None
            ),
            "global_identify_rules": (
                self.task_data.get("global_identify_rules")
                if isinstance(self.task_data.get("global_identify_rules"), list)
                else None
            ),
            "ai_fallback_enabled": bool((self.task_data.get("extra") or {}).get("ai_fallback_enabled")),
        }

    def _resolve_subdir_target_name(
        self,
        origin_name: str,
        *,
        cfg: dict[str, Any],
        sibling_names: list[str],
    ) -> str:
        if not cfg.get("can_tmdb_rename"):
            return origin_name
        try:
            from app.extensions.runtime.guessit_fallback import (
                guessit_media_target,
                resolve_drama_ai_fallback_target,
            )

            target = guessit_media_target(
                origin_name,
                media_type=cfg["tmdb_media_type"],
                tmdb_title=cfg["tmdb_series_title"],
                tmdb_year=cfg["tmdb_year"],
                tv_seasons=cfg["tmdb_tv_seasons"],
                tv_seasons_full=cfg["tmdb_tv_seasons_full"],
                tv_rename_template=cfg["tv_tpl"],
                movie_rename_template=cfg["movie_tpl"],
                variety_episode_mode=cfg["variety_episode_mode"],
                variety_extra_policy=cfg["variety_extra_policy"] or None,
                variety_extra_keywords=cfg["variety_extra_keywords"],
                global_identify_rules=cfg["global_identify_rules"],
                trace_tag="drama_subdir",
            )
            if not target and cfg.get("ai_fallback_enabled"):
                ai_circuit = self.task_data.setdefault("_drama_ai_circuit", {"failures": 0})
                target = resolve_drama_ai_fallback_target(
                    origin_name,
                    media_type=cfg["tmdb_media_type"],
                    tmdb_id=self.task_data.get("tmdb_id"),
                    tmdb_title=cfg["tmdb_series_title"],
                    tmdb_year=cfg["tmdb_year"],
                    parent_dir=str(self.task_data.get("taskname") or ""),
                    tv_rename_template=cfg["tv_tpl"],
                    movie_rename_template=cfg["movie_tpl"],
                    sibling_names=sibling_names[:8],
                    circuit_state=ai_circuit,
                )
                if target:
                    self._line(f"AI 兜底识别: {origin_name} → {target}")
            return target or origin_name
        except Exception as exc:
            logger.debug("drama subdir guessit/AI target skipped %s: %s", origin_name, exc)
            return origin_name

    def _sync_share_dir(
        self,
        *,
        pwd_id: str,
        stoken: str,
        share_dir_fid: str,
        share_dir_name: str,
        dest_dir_fid: str | None,
        dest_dir_name: str,
        ignore_extension: bool,
        tree: Tree,
        parent_node: str,
        depth: int,
        dest_relative_path: str,
        file_pattern: re.Pattern[str] | None = None,
        subdir_pattern: re.Pattern[str] | None = None,
        dir_label: str | None = None,
        dir_node_id: str | None = None,
        bypass_library_dedup: bool = False,
    ) -> None:
        if depth > 3:
            return
        # R2-132: 防止子目录全失败/网络卡死导致任务挂住 >10 分钟不落执行记录
        deadline_mono = getattr(self, "_run_deadline_mono", None)
        if deadline_mono is not None and time.monotonic() > float(deadline_mono):
            raise RuntimeError("子目录转存超时（已达单次执行上限），已提前中止并记录执行结果")
        if self._subdir_sync_failures >= 10 and self.transfer_count == 0:
            raise RuntimeError(f"子目录转存连续失败 {self._subdir_sync_failures} 项且 0 成功，已触发熔断中止")
        from app.services.library_episode_dedup import is_transfer_junk

        allow_archives = self._allow_archives_for_task()
        share_items = self._fetch_share_items(pwd_id=pwd_id, stoken=stoken, pdir_fid=share_dir_fid)
        dest_dir_map = self._list_dest_dir_map(dest_dir_fid) if dest_dir_fid else {}
        dest_file_names = self._list_dest_names(dest_dir_fid, ignore_extension) if dest_dir_fid else set()
        rename_cfg = self._build_subdir_rename_config()
        sibling_video_names = [
            _get_name(x) for x in share_items if not _is_dir(x) and _is_video_name(_get_name(x))
        ][:8]

        cur_dest_fid = dest_dir_fid
        cur_node_id = parent_node
        dir_node_attached = dir_node_id is None

        def _ensure_dir_node() -> str:
            nonlocal cur_node_id, dir_node_attached
            if not dir_node_attached and dir_node_id is not None:
                if not tree.contains(dir_node_id):
                    tree.create_node(dir_label or f"📁{dest_dir_name}", dir_node_id, parent=parent_node)
                cur_node_id = dir_node_id
                dir_node_attached = True
            return cur_node_id

        sorted_items = natsorted(share_items, key=lambda x: _get_name(x))
        dir_raws: list[dict[str, Any]] = []
        staged_files: list[dict[str, Any]] = []
        selected_fids = self._selected_fid_set()
        task_exclude_kws = self._task_exclude_keywords()

        for raw in sorted_items:
            name = _get_name(raw)
            fid = _get_fid(raw)
            if not name or not fid:
                continue
            if _is_dir(raw):
                dir_raws.append(raw)
                continue
            # 子目录内文件按 pattern 过滤，若绑定了 TMDB 且未禁用 guessit 兜底则同步按 TMDB 标题规范重命名
            if file_pattern and not file_pattern.search(name):
                self._line(f"跳过: 未命中过滤规则 {share_dir_name}/{name}")
                continue
            # R2-108: 默认跳过归档压缩包、下载临时文件与广告说明杂文件，防止镜像目录重复转存
            if is_transfer_junk(name, allow_archives=allow_archives):
                self._line(f"跳过: 过滤非媒体/归档文件 {share_dir_name}/{name}")
                continue
            if not _has_file_extension(name):
                self._line(f"跳过: 无扩展名文件 {name}")
                continue
            is_video_or_archive = _is_video_name(name) or (allow_archives and _is_archive_name(name))
            # v2.60.4: 单独排除关键词（独立于 variety_extra_policy 与 conv_pattern；尊重手动勾选 selected_fids）
            if selected_fids is None and task_exclude_kws:
                from app.services.monitor_organize.episode_seq import match_exclude_keyword

                hit_ex_kw = match_exclude_keyword(name, task_exclude_kws)
                if hit_ex_kw:
                    self._line(f"跳过: 命中任务排除关键词「{hit_ex_kw}」 {share_dir_name}/{name}")
                    continue
            if (
                rename_cfg["variety_extra_policy"] == "exclude"
                and not rename_cfg["conv_pattern"].strip()
                and is_video_or_archive
            ):
                from app.extensions.runtime.guessit_fallback import check_variety_extra_excluded

                ex_hit, ex_kw = check_variety_extra_excluded(
                    name,
                    variety_extra_policy=rename_cfg["variety_extra_policy"],
                    variety_extra_keywords=rename_cfg["variety_extra_keywords"],
                )
                if ex_hit:
                    self._line(f"跳过: 已按同步综艺加更排除策略跳过（命中 {ex_kw}） {share_dir_name}/{name}")
                    continue
            if (
                selected_fids is None
                and _is_video_name(name)
                and self._should_skip_tmdb_season_unmatched(
                    name,
                    parent_dir=str(share_dir_name or self.task_data.get("taskname") or ""),
                    variety_episode_mode=rename_cfg.get("variety_episode_mode"),
                    tmdb_media_type=rename_cfg.get("tmdb_media_type"),
                    tv_seasons_full=rename_cfg.get("tmdb_tv_seasons_full"),
                    tmdb_title=str(rename_cfg.get("tmdb_series_title") or ""),
                )
            ):
                self._line(f"跳过: TMDB 全季未匹配到任何候选剧集（已开启跳过未匹配） {share_dir_name}/{name}")
                continue
            target_name = (
                self._resolve_subdir_target_name(name, cfg=rename_cfg, sibling_names=sibling_video_names)
                if is_video_or_archive
                else name
            )
            existing_metas = [] if bypass_library_dedup else self._lookup_library_existing_metas(name)
            if existing_metas:
                if _normalize_name(name, ignore_extension) in dest_file_names:
                    continue
                if self._is_history_transferred(origin_name=name, target_name=""):
                    self._line(f"跳过: 历史已转存 origin={name}")
                    continue
                skip_after, after_reason = self._check_library_episode_dedup(
                    name, target_name, file_size=raw.get("size"), only_after_only=True
                )
                if skip_after:
                    self._line(f"跳过: {after_reason} file={share_dir_name}/{name}")
                    continue
            else:
                if (
                    _normalize_name(name, ignore_extension) in dest_file_names
                    or _normalize_name(target_name, ignore_extension) in dest_file_names
                ):
                    continue
                if not bypass_library_dedup:
                    if self._is_history_transferred(origin_name=name, target_name=target_name):
                        self._line(f"跳过: 历史已转存 origin={name} target={target_name}")
                        continue
                    skip_ep, skip_ep_reason = self._check_library_episode_dedup(
                        name, target_name, file_size=raw.get("size")
                    )
                    if skip_ep:
                        self._line(f"跳过: {skip_ep_reason} file={share_dir_name}/{name}")
                        continue
            q_decision = self._precheck_quality_gate(
                origin_name=name,
                file_size=raw.get("size"),
                context_label=f"{share_dir_name}/{name}",
                existing_metas=existing_metas or None,
            )
            if q_decision is not None and q_decision.action in (
                "skip_cam_blocked",
                "skip_oversize",
                "skip_dv_excluded",
                "skip_already_saved_ep",
                "skip_existing",
                "skip_existing_quality_ok",
            ):
                continue
            staged_files.append(
                {
                    "raw": raw,
                    "name": name,
                    "fid": fid,
                    "target_name": target_name,
                    "q_decision": q_decision,
                }
            )

        selected_files = self._select_best_quality_entries(
            staged_files,
            label_fn=lambda e: f"{share_dir_name}/{e['name']}",
        )

        for entry in selected_files:
            raw = entry["raw"]
            name = entry["name"]
            fid = entry["fid"]
            target_name = entry["target_name"]
            q_decision = entry["q_decision"]
            is_upgrade_replace = bool(
                q_decision is not None
                and q_decision.action == "upgrade_replace"
                and q_decision.replace_target is not None
            )
            if _normalize_name(name, ignore_extension) in dest_file_names or (
                not is_upgrade_replace and _normalize_name(target_name, ignore_extension) in dest_file_names
            ):
                continue
            if not self._commit_quality_decision(
                q_decision,
                origin_name=name,
                file_size=raw.get("size"),
                context_label=f"{share_dir_name}/{name}",
            ):
                continue
            if self.partial_reason == "quota_exhausted":
                label = str(target_name or name or "").strip()
                if label and label not in self.missing_episodes:
                    self.missing_episodes.append(label)
                continue
            if not cur_dest_fid:
                cur_dest_fid = self._create_dest_subdir_fid(dest_relative_path)
                if not cur_dest_fid:
                    self._subdir_sync_failures += 1
                    self._line(f"FAIL: 目标子目录创建失败，跳过转存 {share_dir_name}/{name}")
                    continue
            self._mark_changed_dir(dest_relative_path)
            if not self._save_items_tolerant(
                pwd_id=pwd_id,
                stoken=stoken,
                to_pdir_fid=cur_dest_fid,
                items=[raw],
                context=f"{share_dir_name}/{name}",
                target_names={fid: target_name},
            ):
                continue
            if self.partial_reason == "quota_exhausted":
                continue
            if q_decision is not None and q_decision.ep_key:
                self._record_quality_saved_episode(
                    q_decision.ep_key,
                    was_fallback=(q_decision.action == "save_wait_fallback"),
                )
            saved_fid = str(self._last_saved_fids[0] or "").strip() if getattr(self, "_last_saved_fids", None) else ""
            final_name = name
            deferred_collision = bool(
                is_upgrade_replace
                and target_name != name
                and self._would_collide_with_replace_target(
                    target_name=target_name,
                    dest_relative_path=dest_relative_path,
                    replace_target=q_decision.replace_target,
                )
            )
            if not deferred_collision and target_name != name and saved_fid:
                if self._rename_one(fid=saved_fid, origin=name, target=target_name):
                    if self._last_renamed_fid:
                        saved_fid = self._last_renamed_fid
                    final_name = target_name
                    self._line(f"重命名: {name} → {target_name}")
            if is_upgrade_replace and saved_fid:
                old_deleted, saved_fid = self._handle_post_save_upgrade_replace(
                    saved_fid=saved_fid,
                    final_name=final_name,
                    dest_relative_path=dest_relative_path,
                    ep_key=str(q_decision.ep_key or ""),
                    new_quality_label=str(q_decision.quality.label if q_decision.quality else "unknown"),
                    replace_target=q_decision.replace_target,
                )
                if deferred_collision and old_deleted and saved_fid:
                    if self._rename_one(fid=saved_fid, origin=name, target=target_name):
                        if self._last_renamed_fid:
                            saved_fid = self._last_renamed_fid
                        final_name = target_name
                        self._line(f"重命名: {name} → {target_name}")
            dest_file_names.add(_normalize_name(final_name, ignore_extension))
            self._line(
                f"转存: {share_dir_name}/{name}" + (f" → {final_name}" if final_name != name else "")
            )
            target_parent = _ensure_dir_node()
            node_data = {
                "fid": saved_fid,
                "pdir_fid": str(cur_dest_fid or ""),
                "file_name": name,
                "file_name_re": final_name,
                "is_dir": False,
                "relative_dir": dest_relative_path,
            }
            tree.create_node(
                f"{name} -> {final_name}",
                f"file-{dest_dir_name or 'root'}-{fid}",
                parent=target_parent,
                data=node_data,
            )

        for raw in dir_raws:
            name = _get_name(raw)
            fid = _get_fid(raw)
            # 嵌套目录需命中 update_subdir 才继续递归/转存
            if subdir_pattern and not subdir_pattern.search(name):
                self._line(f"跳过: 子目录未命中 update_subdir {share_dir_name}/{name}")
                continue
            existing_dest_fid = dest_dir_map.get(name)
            child_relative = self._join_relative_dir(dest_relative_path, name)
            child_node_id = f"dir-{'exist' if existing_dest_fid else 'new'}-{dest_dir_name}-{fid}"
            # R2-108: 始终按文件递归筛选（过滤归档/广告杂文件并走按集判重），且仅在真有文件转存时延迟创建目标子目录
            self._sync_share_dir(
                pwd_id=pwd_id,
                stoken=stoken,
                share_dir_fid=fid,
                share_dir_name=name,
                dest_dir_fid=existing_dest_fid,
                dest_dir_name=name,
                ignore_extension=ignore_extension,
                tree=tree,
                parent_node=cur_node_id if dir_node_attached else parent_node,
                depth=depth + 1,
                dest_relative_path=child_relative,
                file_pattern=file_pattern,
                subdir_pattern=subdir_pattern,
                dir_label=f"📁{name}",
                dir_node_id=child_node_id,
                bypass_library_dedup=bypass_library_dedup,
            )

    def _compile_subdir_file_pattern(self) -> re.Pattern[str] | None:
        """子目录内容过滤规则：子目录内文件沿用任务 pattern（含魔法正则转换）过滤"""
        pattern = str(self.task_data.get("pattern") or "")
        replace = str(self.task_data.get("replace") or "")
        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(str(self.task_data.get("taskname") or ""))
        pattern, _replace = mr.magic_regex_conv(pattern, replace)
        if not str(pattern or "").strip():
            return None
        from app.core.net_safety import safe_compile_regex

        try:
            return safe_compile_regex(pattern, max_length=512)
        except (re.error, ValueError) as exc:
            self._line(f"提示: pattern 正则不合法或不安全，子目录内容不做过滤 pattern={pattern} ({exc})")
            return None

    def _iter_files(self, items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for raw in items:
            if _is_dir(raw):
                continue
            fid = _get_fid(raw)
            name = _get_name(raw)
            if not fid or not name:
                continue
            if not _has_file_extension(name):
                self._line(f"跳过: 无扩展名文件 {name}")
                continue
            result.append(raw)
        return result

    def _plan_transfer(self, *, share_files: list[dict[str, Any]], dest_file_list: list[dict[str, Any]]) -> list[DramaPlanItem]:
        taskname = str(self.task_data.get("taskname") or "")
        pattern = str(self.task_data.get("pattern") or "")
        replace = str(self.task_data.get("replace") or "")
        ignore_extension = bool(self.task_data.get("ignore_extension"))
        update_subdir = str(self.task_data.get("update_subdir") or "").strip()
        startfid = str(self.task_data.get("startfid") or "").strip()
        try:
            start_index = int(self.task_data.get("sort_index") or 1)
        except (TypeError, ValueError):
            start_index = 1

        mr = MagicRename(magic_regex=(self.task_data.get("magic_regex") if isinstance(self.task_data.get("magic_regex"), dict) else None))
        mr.set_taskname(taskname)
        pattern, replace = mr.magic_regex_conv(pattern, replace)
        from app.core.net_safety import safe_compile_regex

        filter_only_mode = bool(pattern.strip()) and not bool(replace.strip())
        compiled_search = safe_compile_regex(pattern, max_length=512) if pattern else None
        compiled_subdir = safe_compile_regex(update_subdir, max_length=512) if update_subdir else None
        disable_guessit_fallback = bool(self.task_data.get("disable_guessit_tmdb_fallback_rename") or False)
        tmdb_series_title = str(self.task_data.get("tmdb_series_title") or "").strip() or None
        tmdb_tv_seasons = self.task_data.get("tmdb_tv_seasons") if isinstance(self.task_data.get("tmdb_tv_seasons"), list) else None
        tmdb_tv_seasons_full = (
            self.task_data.get("tmdb_tv_seasons_full")
            if isinstance(self.task_data.get("tmdb_tv_seasons_full"), list)
            else None
        )
        tmdb_year = int(self.task_data.get("tmdb_year")) if isinstance(self.task_data.get("tmdb_year"), int) else None
        tmdb_media_type = str(self.task_data.get("tmdb_media_type") or "").strip().lower()

        def _to_ts(v):
            try:
                return float(v)
            except Exception as exc:
                logger.debug("解析文件时间戳失败 %r: %s", v, exc)
                return None

        start_ts = None
        fid_keep = None
        if startfid:
            start_item = next((f for f in share_files if str(_get_fid(f)).strip() == startfid), None)
            if start_item:
                start_ts = _to_ts(_get_updated_at(start_item))
                if start_ts is None:
                    sorted_list = sorted(share_files, key=lambda x: _to_ts(_get_updated_at(x)) or 0, reverse=True)
                    kept: list[str] = []
                    for f in sorted_list:
                        fid = str(_get_fid(f)).strip()
                        if fid == startfid:
                            break
                        if fid:
                            kept.append(fid)
                    fid_keep = set(kept)

        dest_filename_list = []
        for raw in dest_file_list:
            if _is_dir(raw):
                continue
            name = _get_name(raw)
            if name:
                dest_filename_list.append(name)

        selected_fids = self._selected_fid_set()
        if selected_fids is not None:
            matched_files = [raw for raw in share_files if str(_get_fid(raw)).strip() in selected_fids]
            self._line(f"按勾选文件筛选：已勾选 {len(selected_fids)} 项，当前目录命中 {len(matched_files)} 项")
            share_files = matched_files

        # P2-6: 明确输出本次追剧命中的重命名策略，避免用户困惑 Guessit/TMDB 兜底为何未生效
        v_mode_log = str(self.task_data.get("variety_episode_mode") or "per_period").strip()
        if filter_only_mode:
            self._line(f"命名策略: 仅正则过滤不改名（pattern={pattern!r}，replace 为空；已跳过 TMDB/Guessit 兜底重命名）")
        elif (not disable_guessit_fallback) and (not pattern.strip()) and (not replace.strip()) and bool(tmdb_series_title):
            self._line(f"命名策略: TMDB/Guessit 自动重命名（片名={tmdb_series_title}，综艺模式={v_mode_log}）")
        elif (not pattern.strip()) and (not replace.strip()) and not tmdb_series_title:
            self._line("命名策略: 原名转存（任务未关联 TMDB，不触发 Guessit 兜底重命名）")
        elif disable_guessit_fallback and (not pattern.strip()) and (not replace.strip()):
            self._line("命名策略: 原名转存（全站已关闭 Guessit 兜底重命名开关）")

        task_exclude_kws = self._task_exclude_keywords()
        candidates: list[dict[str, Any]] = []
        for raw in share_files:
            fid = _get_fid(raw)
            origin_name = _get_name(raw)
            fid_token = _get_fid_token(raw)
            updated_at = _get_updated_at(raw)
            if not fid or not origin_name:
                continue
            if selected_fids is None and startfid:
                if start_ts is not None:
                    if (_to_ts(updated_at) or 0) <= start_ts:
                        continue
                elif fid_keep is not None and fid not in fid_keep:
                    continue
            search_re = compiled_subdir if (compiled_subdir and _is_dir(raw)) else compiled_search
            if selected_fids is None and search_re and not search_re.search(origin_name):
                continue
            file_name_re = origin_name
            if not _is_dir(raw):
                from app.services.library_episode_dedup import is_transfer_junk

                allow_archives = self._allow_archives_for_task()
                if selected_fids is None and is_transfer_junk(origin_name, allow_archives=allow_archives):
                    self._line(f"跳过: 过滤非媒体/归档文件 {origin_name}")
                    continue
                is_archive = _is_archive_name(origin_name)
                # v2.60.4: 单独排除关键词（独立于 variety_extra_policy 与 pattern；尊重手动勾选 selected_fids）
                if selected_fids is None and task_exclude_kws:
                    from app.services.monitor_organize.episode_seq import match_exclude_keyword

                    hit_ex_kw = match_exclude_keyword(origin_name, task_exclude_kws)
                    if hit_ex_kw:
                        self._line(f"跳过: 命中任务排除关键词「{hit_ex_kw}」 {origin_name}")
                        continue
                v_extra_pol = str(self.task_data.get("variety_extra_policy") or "").strip().lower()
                v_extra_kws = self.task_data.get("variety_extra_keywords")
                if selected_fids is None and v_extra_pol == "exclude" and not pattern.strip():
                    from app.extensions.runtime.guessit_fallback import check_variety_extra_excluded

                    ex_hit, ex_kw = check_variety_extra_excluded(
                        origin_name,
                        variety_extra_policy=v_extra_pol,
                        variety_extra_keywords=v_extra_kws if isinstance(v_extra_kws, (list, tuple)) else None,
                    )
                    if ex_hit:
                        self._line(f"跳过: 已按同步综艺加更排除策略跳过（命中 {ex_kw}） {origin_name}")
                        continue
                if (
                    selected_fids is None
                    and _is_video_name(origin_name)
                    and self._should_skip_tmdb_season_unmatched(
                        origin_name,
                        parent_dir=str(self.task_data.get("taskname") or ""),
                        variety_episode_mode=str(self.task_data.get("variety_episode_mode") or "").strip() or None,
                        tmdb_media_type=tmdb_media_type,
                        tv_seasons_full=tmdb_tv_seasons_full,
                        tmdb_title=str(tmdb_series_title or ""),
                    )
                ):
                    self._line(f"跳过: TMDB 全季未匹配到任何候选剧集（已开启跳过未匹配） {origin_name}")
                    continue
                if filter_only_mode:
                    file_name_re = origin_name
                elif (not disable_guessit_fallback) and (not pattern.strip()) and (not replace.strip()) and bool(tmdb_series_title):
                    if selected_fids is None and not _is_video_name(origin_name) and not (allow_archives and is_archive):
                        self._line(f"跳过: guessit 兜底仅处理视频文件 {origin_name}")
                        continue
                    try:
                        from app.extensions.runtime.guessit_fallback import guessit_media_target

                        target = guessit_media_target(
                            origin_name,
                            media_type=tmdb_media_type,
                            tmdb_title=tmdb_series_title,
                            tmdb_year=tmdb_year,
                            tv_seasons=tmdb_tv_seasons,
                            tv_seasons_full=tmdb_tv_seasons_full,
                            tv_rename_template=str(self.task_data.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
                            movie_rename_template=str(self.task_data.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
                            variety_episode_mode=str(self.task_data.get("variety_episode_mode") or "").strip() or None,
                            variety_extra_policy=v_extra_pol or None,
                            variety_extra_keywords=v_extra_kws if isinstance(v_extra_kws, (list, tuple)) else None,
                            global_identify_rules=self.task_data.get("global_identify_rules") if isinstance(self.task_data.get("global_identify_rules"), list) else None,
                            trace_tag="drama_plan",
                        )
                        if not target and bool((self.task_data.get("extra") or {}).get("ai_fallback_enabled")):
                            from app.extensions.runtime.guessit_fallback import resolve_drama_ai_fallback_target

                            ai_circuit = self.task_data.setdefault("_drama_ai_circuit", {"failures": 0})
                            target = resolve_drama_ai_fallback_target(
                                origin_name,
                                media_type=tmdb_media_type,
                                tmdb_id=self.task_data.get("tmdb_id"),
                                tmdb_title=tmdb_series_title,
                                tmdb_year=tmdb_year,
                                parent_dir=str(self.task_data.get("taskname") or ""),
                                tv_rename_template=str(self.task_data.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
                                movie_rename_template=str(self.task_data.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
                                sibling_names=[_get_name(x) for x in share_files[:8] if _get_name(x)],
                                circuit_state=ai_circuit,
                            )
                            if target:
                                self._line(f"AI 兜底识别: {origin_name} → {target}")
                        if not target:
                            self._line(f"Guessit 未命中规范季集，保持原名: {origin_name}")
                        file_name_re = target or mr.sub(pattern, replace, origin_name)
                    except Exception as exc:
                        logger.debug("drama guessit/AI target skipped %s: %s", origin_name, exc)
                        file_name_re = mr.sub(pattern, replace, origin_name)
                else:
                    file_name_re = mr.sub(pattern, replace, origin_name)
            existing_metas = (
                self._lookup_library_existing_metas(origin_name)
                if selected_fids is None and not _is_dir(raw)
                else []
            )
            if selected_fids is None:
                if existing_metas:
                    if self._is_history_transferred(origin_name=origin_name, target_name=""):
                        self._line(f"跳过: 历史已转存 origin={origin_name}")
                        continue
                    skip_after, after_reason = self._check_library_episode_dedup(
                        origin_name, file_name_re, file_size=raw.get("size"), only_after_only=True
                    )
                    if skip_after:
                        self._line(f"跳过: {after_reason} origin={origin_name}")
                        continue
                    if mr.is_exists(origin_name, dest_filename_list, ignore_extension and not _is_dir(raw)):
                        continue
                else:
                    if self._is_history_transferred(origin_name=origin_name, target_name=file_name_re):
                        self._line(f"跳过: 历史已转存 origin={origin_name} target={file_name_re}")
                        continue
                    skip_ep, skip_ep_reason = self._check_library_episode_dedup(origin_name, file_name_re, file_size=raw.get("size"))
                    if skip_ep:
                        self._line(f"跳过: {skip_ep_reason} origin={origin_name}")
                        continue
                    if mr.is_exists(file_name_re, dest_filename_list, ignore_extension and not _is_dir(raw)):
                        continue
            else:
                if mr.is_exists(file_name_re, dest_filename_list, ignore_extension and not _is_dir(raw)):
                    self._line(f"跳过: 目标目录已存在同名文件 {file_name_re}")
                    continue
            q_decision = (
                self._precheck_quality_gate(
                    origin_name=origin_name,
                    file_size=raw.get("size"),
                    context_label=origin_name,
                    existing_metas=existing_metas or None,
                )
                if selected_fids is None and not _is_dir(raw)
                else None
            )
            if q_decision is not None and q_decision.action in (
                "skip_cam_blocked",
                "skip_oversize",
                "skip_dv_excluded",
                "skip_already_saved_ep",
                "skip_existing",
                "skip_existing_quality_ok",
            ):
                continue
            candidates.append(
                {
                    "fid": fid,
                    "fid_token": fid_token,
                    "file_name": origin_name,
                    "file_name_re": file_name_re,
                    "updated_at": updated_at,
                    "size": raw.get("size"),
                    "dir": False,
                    "q_decision": q_decision,
                    "ep_key": q_decision.ep_key if q_decision is not None else None,
                    "quality_fallback": bool(q_decision is not None and q_decision.action == "save_wait_fallback"),
                    "replace_target": (
                        q_decision.replace_target
                        if (q_decision is not None and q_decision.action == "upgrade_replace")
                        else None
                    ),
                    "quality_label": (
                        str(q_decision.quality.label)
                        if (q_decision is not None and q_decision.quality is not None)
                        else ""
                    ),
                }
            )

        if selected_fids is None and self.quality_policy is not None and self.quality_policy.enabled and candidates:
            candidates = self._select_best_quality_entries(
                candidates,
                label_fn=lambda item: str(item.get("file_name") or ""),
            )
            committed_candidates: list[dict[str, Any]] = []
            for item in candidates:
                if self._commit_quality_decision(
                    item.get("q_decision"),
                    origin_name=str(item.get("file_name") or ""),
                    file_size=item.get("size"),
                    context_label=str(item.get("file_name") or ""),
                ):
                    committed_candidates.append(item)
            candidates = committed_candidates

        def _to_size(v):
            try:
                return int(v)
            except Exception as exc:
                logger.debug("解析文件大小失败 %r: %s", v, exc)
                return None

        best: dict[str, tuple[tuple[float, float], int]] = {}
        for idx, f in enumerate(candidates):
            target = str(f.get("file_name_re") or "")
            if not target:
                continue
            key = os.path.splitext(target)[0] if ignore_extension else target
            sz = _to_size(f.get("size"))
            ts = _to_ts(f.get("updated_at"))
            score = (float(sz) if sz is not None else float("-inf"), ts if ts is not None else float("-inf"))
            prev = best.get(key)
            if prev is None or score > prev[0] or (score == prev[0] and idx > prev[1]):
                best[key] = (score, idx)
        keep_idx = set(v[1] for v in best.values())
        candidates = [f for idx, f in enumerate(candidates) if idx in keep_idx]

        if re.search(r"\{I+\}", replace or ""):
            dest_for_index = [{"file_name": _get_name(raw), "dir": _is_dir(raw)} for raw in dest_file_list if _get_name(raw)]
            mr.set_dir_file_list(dest_for_index, replace, start_index=start_index)
            mr.sort_file_list(candidates, start_index=start_index)

        plan: list[DramaPlanItem] = []
        for f in candidates:
            plan.append(
                DramaPlanItem(
                    fid=str(f["fid"]),
                    fid_token=(str(f.get("fid_token")) if f.get("fid_token") is not None else None),
                    origin_name=str(f["file_name"]),
                    target_name=str(f["file_name_re"]),
                    ep_key=f.get("ep_key"),
                    quality_fallback=bool(f.get("quality_fallback") or False),
                    replace_target=f.get("replace_target"),
                    quality_label=str(f.get("quality_label") or ""),
                )
            )
        return plan

    def _rename_one(self, *, fid: str, origin: str, target: str) -> bool:
        fid = str(fid or "").strip()
        origin = str(origin or "")
        target = str(target or "")
        self._last_renamed_fid = fid
        if not fid or not origin or not target or origin == target:
            return True
        try:
            resp = self._retry(
                action="rename",
                fn=lambda: self.adapter.rename(fid, target),
                validate=lambda r: _validate_code_status("rename", r),
            )
            if isinstance(resp, dict):
                data_obj = resp.get("data")
                if isinstance(data_obj, dict):
                    new_fid = str(data_obj.get("fid") or data_obj.get("file_id") or "").strip()
                    if new_fid:
                        self._last_renamed_fid = new_fid
                        self._renamed_fids_map[fid] = new_fid
            return True
        except Exception as exc:
            self._line(f"FAIL: 重命名失败 {origin} → {target} err={str(exc).strip() or type(exc).__name__}")
            return False

    def _rename_by_fids(self, *, saved_fids: list[str], plan: list[DramaPlanItem], dest_root_fid: str) -> None:
        dest_root_fid = str(dest_root_fid or "").strip()
        attempted: list[tuple[str, str, str]] = []
        failed: set[str] = set()

        limit = min(len(saved_fids), len(plan))
        for i in range(limit):
            fid = str(saved_fids[i] or "").strip()
            if not fid:
                continue
            origin = str(plan[i].origin_name or "")
            target = str(plan[i].target_name or "")
            if not origin or not target or origin == target:
                continue
            attempted.append((fid, origin, target))
            self._line(f"重命名：{origin} → {target}")
            if not self._rename_one(fid=fid, origin=origin, target=target):
                failed.add(fid)

        if not attempted or not dest_root_fid:
            return

        def _snapshot_dest() -> tuple[dict[str, str], dict[str, str]]:
            by_fid: dict[str, str] = {}
            by_name: dict[str, str] = {}
            listing = self._ls_dir(dest_root_fid)
            items = (((listing or {}).get("data") or {}).get("list")) or []
            for raw in items:
                if _is_dir(raw):
                    continue
                fid = str(_get_fid(raw) or "").strip()
                if not fid:
                    continue
                name = str(_get_name(raw) or "")
                by_fid[fid] = name
                if name:
                    by_name.setdefault(name, fid)
            return by_fid, by_name

        def _is_renamed(fid: str, origin: str, target: str, by_fid: dict[str, str], by_name: dict[str, str]) -> bool:
            if by_fid.get(fid) == target:
                return True
            if fid not in by_fid and target in by_name and origin not in by_name:
                return True
            return False

        fid_name: dict[str, str] = {}
        name_fid: dict[str, str] = {}
        try:
            fid_name, name_fid = _snapshot_dest()
        except Exception as exc:
            self._line(f"INFO: 重命名校验失败，无法读取目标目录 err={str(exc).strip() or type(exc).__name__}")
            fid_name = {}
            name_fid = {}

        need_retry: list[tuple[str, str, str]] = []
        for fid, origin, target in attempted:
            if _is_renamed(fid, origin, target, fid_name, name_fid):
                continue
            need_retry.append((fid, origin, target))

        retry_success = 0
        retry_failed = 0
        if need_retry:
            self._line(f"二次校验：待重试 {len(need_retry)}/{len(attempted)}")
            for fid, origin, target in need_retry:
                self._line(f"重试重命名：{origin} → {target}")
                # 优先用当前目录中按原始名查到的 fid（path 型 fid 重命名失败后仍有效）
                retry_fid = name_fid.get(origin) or fid
                if self._rename_one(fid=retry_fid, origin=origin, target=target):
                    retry_success += 1
                else:
                    retry_failed += 1

        final_ok = 0
        final_failed = 0
        try:
            fid_name, name_fid = _snapshot_dest()
            for fid, origin, target in attempted:
                if _is_renamed(fid, origin, target, fid_name, name_fid):
                    final_ok += 1
                else:
                    final_failed += 1
        except Exception:
            final_ok = len(attempted) - len(failed)
            final_failed = len(failed)

        self._line(
            f"重命名摘要: total={len(attempted)} ok={final_ok} failed={final_failed} retry_ok={retry_success} retry_failed={retry_failed}"
        )



    def execute(self) -> Tree:
        self._set_stage("validate_schedule")
        self._section("验证调度条件")
        if bool(self.task_data.get("schedule_prechecked")):
            self._line("已通过前置调度检查")
        else:
            skip_reason = evaluate_drama_schedule_skip_reason(self.task_data, line=self._line)
            if skip_reason:
                raise SkipTask(skip_reason)

        self._set_stage("share_parse")
        self._section("解析分享链接")
        pwd_id, passcode, extracted_pdir_fid, _ = self.adapter.extract_url(self.task_data.get("shareurl") or "")
        if not pwd_id:
            raise bad_request("TASK_SHAREURL_INVALID", "无法解析分享链接")
        self._line(f"pwd_id: {pwd_id}")
        self._line(f"pdir_fid: {extracted_pdir_fid or ''}")

        self._set_stage("get_stoken")
        self._section("获取分享 token")
        _PERM_SHARE_ERR_KEYWORDS = ("失效", "不存在", "无权限", "提取码", "封禁", "已取消", "删除", "违规", "404", "403")
        permanent_stoken_error: list[str] = []

        def _validate_stoken(resp: dict[str, Any]) -> RetryResult:
            st = ((resp or {}).get("data") or {}).get("stoken")
            if st:
                return RetryResult(value=resp, ok=True)
            msg = str((resp or {}).get("message") or "获取分享 token 失败")
            st_code = (resp or {}).get("status")
            # R2-132: 分享失效/无权限/提取码错等确定性错误立刻熔断，不再无效退避重试
            if st_code in (400, 403, 404, "400", "403", "404") or any(kw in msg for kw in _PERM_SHARE_ERR_KEYWORDS):
                permanent_stoken_error.append(msg)
                return RetryResult(value=resp, ok=True)
            return RetryResult(value=resp, ok=False, error_message=f"{msg} resp={summarize_payload(resp)}")

        token_response = self._retry(action="get_stoken", fn=lambda: self.adapter.get_stoken(pwd_id, passcode or ""), validate=_validate_stoken)
        if permanent_stoken_error:
            raise RuntimeError(permanent_stoken_error[0])
        stoken = ((token_response or {}).get("data") or {}).get("stoken")
        if not stoken:
            message = (token_response or {}).get("message") or "获取分享 token 失败"
            raise RuntimeError(str(message))
        self._line("OK: stoken 获取成功")
        self._run_deadline_mono = time.monotonic() + float(getattr(settings, "drama_task_max_run_seconds", 300.0) or 300.0)

        pdir_fid = str(extracted_pdir_fid or "")

        savepath = str(self.task_data.get("savepath") or "").rstrip("/")
        self._set_stage("ensure_dest_dir")
        self._section("准备保存目录")
        self._line(f"保存路径: {savepath}")
        # R2-129: 执行前清空适配器上残留的旧 savepath_fid 缓存，强制按最新 savepath 实时解析目标 fid
        normalized_savepath = re.sub(r"/{2,}", "/", f"/{savepath}")
        if hasattr(self.adapter, "savepath_fid") and isinstance(getattr(self.adapter, "savepath_fid"), dict):
            self.adapter.savepath_fid.clear()
            self.adapter.savepath_fid["/"] = "0"
        # R2-108: 先只读查询保存目录，若不存在则延迟到真有文件转存时再创建，避免 0 新增时留下空目录
        dest_root_fid = self._try_get_dir_fid(savepath)
        if dest_root_fid:
            self._line(f"目标目录 fid: {dest_root_fid}")
            try:
                normalized_savepath = re.sub(r"/{2,}", "/", f"/{savepath}")
                if not hasattr(self.adapter, "savepath_fid") or not isinstance(getattr(self.adapter, "savepath_fid"), dict):
                    setattr(self.adapter, "savepath_fid", {"/": "0"})
                self.adapter.savepath_fid[normalized_savepath] = str(dest_root_fid)
                if str(savepath).strip() and savepath != normalized_savepath:
                    self.adapter.savepath_fid[str(savepath)] = str(dest_root_fid)
            except Exception as exc:
                logger.debug("写回 savepath_fid 缓存失败: %s", exc)
        else:
            self._line("目标目录尚不存在，将在实际有文件转存时按需创建")
        ignore_extension = bool(self.task_data.get("ignore_extension"))
        dest_listing = self._ls_dir(dest_root_fid) if dest_root_fid else {}
        dest_file_list = (((dest_listing or {}).get("data") or {}).get("list")) or []
        dest_dir_map = {}
        dest_names = set()
        for raw in dest_file_list:
            name = _get_name(raw)
            if not name:
                continue
            if _is_dir(raw):
                fid = _get_fid(raw)
                if fid:
                    dest_dir_map[name] = fid
                continue
            dest_names.add(_normalize_name(name, ignore_extension))

        self._set_stage("fetch_share_items")
        self._section("读取分享列表")
        share_items = self._fetch_share_items(pwd_id=str(pwd_id), stoken=str(stoken), pdir_fid=pdir_fid)
        self._line(f"分享列表项数: {len(share_items)}")

        tree = Tree()
        tree.create_node(str(self.task_data.get("taskname") or ""), "root")

        update_subdir = (self.task_data.get("update_subdir") or "").strip()
        extra = self.task_data.get("extra") or {}
        mode = str((extra.get("update_subdir_resave_mode") or "none")).strip()
        from app.core.net_safety import safe_compile_regex

        compiled_subdir = safe_compile_regex(update_subdir, max_length=512) if update_subdir else None

        root_files = [raw for raw in share_items if not _is_dir(raw)]
        root_dirs = [raw for raw in share_items if _is_dir(raw)]

        # R2-19: 主流网盘（夸克/115/阿里等）分享链接根路径往往直接是一个或多个文件夹（或仅夹带 .txt/.jpg 说明图），
        # 未配置 update_subdir 时不能静默跳过全部子目录导致「转存 0 个文件却报 success」；
        # 若分享根无任何媒体视频文件且存在子目录，自动启用默认全子目录递归转存。
        _MEDIA_EXTS = {
            ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
            ".rmvb", ".rm", ".webm", ".mpg", ".mpeg", ".iso", ".m4v", ".strm",
        }
        if self._allow_archives_for_task():
            _MEDIA_EXTS = _MEDIA_EXTS | _ARCHIVE_EXTS
        has_root_media = any(
            os.path.splitext(_get_name(raw))[1].lower() in _MEDIA_EXTS
            for raw in root_files
        )
        selected_fids = self._selected_fid_set()
        unwrap_single_wrapper = False
        if selected_fids is None and compiled_subdir is None and root_dirs and not has_root_media:
            compiled_subdir = re.compile(r".*")
            if len(root_dirs) == 1:
                from app.services.monitor_organize.identify_normalizers import should_unwrap_single_wrapper_dir

                unwrap_single_wrapper = should_unwrap_single_wrapper_dir(_get_name(root_dirs[0]), savepath=savepath)
            if unwrap_single_wrapper:
                self._line(
                    f"提示: 分享根目录无媒体文件且仅含单壳子目录「{_get_name(root_dirs[0])}」，"
                    f"自动递归转存子目录（脱壳直存至 {savepath or '/'}）"
                )
            else:
                self._line(
                    f"提示: 分享根目录无媒体文件且包含 {len(root_dirs)} 个子目录（未配置 update_subdir），自动递归转存子目录"
                )
        if selected_fids is not None:
            # 一次性按选转存仅处理当前目录已勾选文件，不递归无关子目录
            compiled_subdir = None
        self._set_stage("plan_transfer")
        self._section("生成转存计划")
        plan = self._plan_transfer(share_files=self._iter_files(root_files), dest_file_list=dest_file_list)
        self._line(f"待转存文件数: {len(plan)}")
        if plan:
            if not dest_root_fid:
                dest_root_fid = self._ensure_dest_dir_fid(savepath)
                self._line(f"已创建目标目录 fid: {dest_root_fid}")
                try:
                    normalized_savepath = re.sub(r"/{2,}", "/", f"/{savepath}")
                    if not hasattr(self.adapter, "savepath_fid") or not isinstance(getattr(self.adapter, "savepath_fid"), dict):
                        setattr(self.adapter, "savepath_fid", {"/": "0"})
                    self.adapter.savepath_fid[normalized_savepath] = str(dest_root_fid)
                    if str(savepath).strip() and savepath != normalized_savepath:
                        self.adapter.savepath_fid[str(savepath)] = str(dest_root_fid)
                except Exception as exc:
                    logger.debug("写回新建 savepath_fid 缓存失败: %s", exc)
            self._line_file_details([(item.origin_name, item.target_name) for item in plan])
            self._mark_changed_dir("")
            self._set_stage("save_file")
            self._section("执行转存")
            saved_fids = self._save_with_saved_fids(pwd_id=str(pwd_id), stoken=str(stoken), dest_root_fid=dest_root_fid, plan=plan)
            self._remember_saved_history(saved_fids=saved_fids, plan=plan)
            self._set_stage("rename")
            self._section("重命名")
            limit = min(len(plan), len(saved_fids))
            normal_fids: list[str] = []
            normal_plan: list[DramaPlanItem] = []
            deferred_indices: set[int] = set()
            for i in range(limit):
                item = plan[i]
                sfid = str(saved_fids[i] or "").strip()
                if (
                    item.replace_target is not None
                    and item.origin_name != item.target_name
                    and self._would_collide_with_replace_target(
                        target_name=item.target_name,
                        dest_relative_path="",
                        replace_target=item.replace_target,
                    )
                ):
                    deferred_indices.add(i)
                else:
                    normal_fids.append(sfid)
                    normal_plan.append(item)
            self._renamed_fids_map.clear()
            if normal_plan:
                self._rename_by_fids(saved_fids=normal_fids, plan=normal_plan, dest_root_fid=dest_root_fid)
            for i in range(limit):
                item = plan[i]
                saved_fid = str(saved_fids[i] or "").strip()
                eff_fid = self._renamed_fids_map.get(saved_fid, saved_fid)
                final_name = item.origin_name if i in deferred_indices else item.target_name
                if item.replace_target is not None and eff_fid:
                    old_deleted, eff_fid = self._handle_post_save_upgrade_replace(
                        saved_fid=eff_fid,
                        final_name=final_name,
                        dest_relative_path="",
                        ep_key=str(item.ep_key or ""),
                        new_quality_label=str(item.quality_label or "unknown"),
                        replace_target=item.replace_target,
                    )
                    if i in deferred_indices and old_deleted and eff_fid:
                        if self._rename_one(fid=eff_fid, origin=item.origin_name, target=item.target_name):
                            if self._last_renamed_fid:
                                eff_fid = self._last_renamed_fid
                            final_name = item.target_name
                            self._line(f"重命名: {item.origin_name} → {item.target_name}")
                data = {
                    "fid": eff_fid,
                    "pdir_fid": str(dest_root_fid or ""),
                    "file_name": item.origin_name,
                    "file_name_re": final_name,
                    "is_dir": False,
                    "relative_dir": "",
                }
                tree.create_node(f"{i + 1}. {item.origin_name} -> {final_name}", f"item-{i + 1}", parent="root", data=data)

        if compiled_subdir:
            self._set_stage("subdir_sync")
            self._section("子目录转存")
            subdir_file_pattern = self._compile_subdir_file_pattern()
            if subdir_file_pattern is not None:
                self._line(f"子目录内容过滤规则: {subdir_file_pattern.pattern}")
            for raw in natsorted(share_items, key=lambda x: _get_name(x)):
                if not _is_dir(raw):
                    continue
                name = _get_name(raw)
                fid = _get_fid(raw)
                if not name or not fid:
                    continue
                if not compiled_subdir.search(name):
                    continue
                if unwrap_single_wrapper:
                    if mode == "delete_then_resave":
                        probe_share_items = self._fetch_share_items(
                            pwd_id=str(pwd_id), stoken=str(stoken), pdir_fid=fid
                        )
                        if not probe_share_items:
                            self._line(f"跳过重存: 分享子目录 {name} 为空或读取失败，已保留本地旧目录")
                            continue
                    self._sync_share_dir(
                        pwd_id=str(pwd_id),
                        stoken=str(stoken),
                        share_dir_fid=fid,
                        share_dir_name=name,
                        dest_dir_fid=dest_root_fid,
                        dest_dir_name="",
                        ignore_extension=ignore_extension,
                        tree=tree,
                        parent_node="root",
                        depth=0,
                        dest_relative_path="",
                        file_pattern=subdir_file_pattern,
                        subdir_pattern=re.compile(r".*"),
                        dir_label=None,
                        dir_node_id=None,
                        bypass_library_dedup=(mode == "delete_then_resave"),
                    )
                    continue
                if mode == "delete_then_resave":
                    # P2-2 (M-24): delete_then_resave 先验证分享子目录可读且非空后再删旧目录，
                    # 并设置 bypass_library_dedup=True 防止旧缓存/历史记录拦截重存导致整季清零
                    probe_share_items = self._fetch_share_items(
                        pwd_id=str(pwd_id), stoken=str(stoken), pdir_fid=fid
                    )
                    if not probe_share_items:
                        self._line(f"跳过重存: 分享子目录 {name} 为空或读取失败，已保留本地旧目录")
                        continue
                    existing_dest_fid = dest_dir_map.get(name)
                    if existing_dest_fid:
                        self.adapter.delete([existing_dest_fid])
                    self._sync_share_dir(
                        pwd_id=str(pwd_id),
                        stoken=str(stoken),
                        share_dir_fid=fid,
                        share_dir_name=name,
                        dest_dir_fid=None,
                        dest_dir_name=name,
                        ignore_extension=ignore_extension,
                        tree=tree,
                        parent_node="root",
                        depth=0,
                        dest_relative_path=name,
                        file_pattern=subdir_file_pattern,
                        subdir_pattern=compiled_subdir,
                        dir_label=f"📁{name}（重存）",
                        dir_node_id=f"dir-resave-{fid}",
                        bypass_library_dedup=True,
                    )
                    continue
                existing_dest_fid = dest_dir_map.get(name)
                # R2-108: 无论目标子目录是否已存在，均延迟建目录并按文件级过滤/判重递归检查
                self._sync_share_dir(
                    pwd_id=str(pwd_id),
                    stoken=str(stoken),
                    share_dir_fid=fid,
                    share_dir_name=name,
                    dest_dir_fid=existing_dest_fid,
                    dest_dir_name=name,
                    ignore_extension=ignore_extension,
                    tree=tree,
                    parent_node="root",
                    depth=0,
                    dest_relative_path=name,
                    file_pattern=subdir_file_pattern,
                    subdir_pattern=compiled_subdir,
                    dir_label=f"📁{name}（检查）" if existing_dest_fid else f"📁{name}",
                    dir_node_id=f"dir-{'sync' if existing_dest_fid else 'new'}-{fid}",
                )

            if self._subdir_sync_failures:
                self._line(f"提示: 子目录转存存在 {self._subdir_sync_failures} 项失败，已跳过，下次运行将自动重试")
                if self.transfer_count == 0 and tree.size() <= 1:
                    raise RuntimeError(f"子目录转存全部失败（失败 {self._subdir_sync_failures} 项，详见日志）")

        effective_waiting_eps = self.quality_waiting_ep_keys - self.quality_saved_ep_keys
        self.quality_waiting_count = len(effective_waiting_eps)

        if tree.size() <= 1:
            if self.partial_reason == "quota_exhausted":
                empty_msg = f"空间/配额不足（quota_exhausted）：{self.partial_message or '已停止后续转存'}"
            elif self.quality_waiting_count > 0:
                empty_msg = f"已挂起 {self.quality_waiting_count} 项等待高画质"
            elif plan:
                empty_msg = "落点目录不可写/未创建"
            else:
                empty_msg = "无可转存文件"
            tree.create_node(empty_msg, "empty", parent="root")
            self._line(empty_msg)
        else:
            self._section("转存结果")
            self._line(f"本次新增文件数: {self.transfer_count}")
            if self.saved_history_entries:
                self._line_file_details(
                    [
                        (str(entry.get("origin_name") or ""), str(entry.get("target_name") or ""))
                        for entry in self.saved_history_entries
                    ]
                )
        if self.partial_reason == "quota_exhausted" and self.missing_episodes:
            self._line(f"未转存缺失项（missing_episodes={len(self.missing_episodes)}）: {', '.join(self.missing_episodes[:20])}")
        from app.services.drama_quality_policy import prune_quality_state

        pruned_q_state = prune_quality_state(
            self.quality_state,
            saved_ep_keys=self.quality_saved_ep_keys,
            now_utc=self.quality_now_utc,
        )
        setattr(tree, "_changed_relative_dirs", sorted(self.changed_relative_dirs))
        setattr(tree, "_transferred_history_entries", list(self.saved_history_entries))
        setattr(tree, "_partial_reason", self.partial_reason)
        setattr(tree, "_partial_message", self.partial_message)
        setattr(tree, "_missing_episodes", list(self.missing_episodes))
        setattr(tree, "_risk_file_count", int(self.risk_file_count))
        setattr(tree, "_risk_file_names", list(self.risk_file_names))
        setattr(tree, "_quality_state", pruned_q_state)
        setattr(tree, "_quality_state_dirty", bool(self.quality_state_dirty or self.quality_saved_ep_keys))
        setattr(tree, "_quality_waiting_count", int(self.quality_waiting_count))
        setattr(tree, "_quality_waiting_ep_keys", sorted(effective_waiting_eps))
        setattr(tree, "_quality_saved_ep_keys", sorted(self.quality_saved_ep_keys))
        setattr(tree, "_quality_upgrade_count", int(self.quality_upgrade_count))
        setattr(tree, "_quality_upgraded_details", list(self.quality_upgraded_details))
        self._set_stage("end")
        return tree
