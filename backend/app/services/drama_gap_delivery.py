"""单次缺集投递。调用者完成身份、质量和槽位锁核验，投递器不扩展写权限。"""
from dataclasses import dataclass
from typing import Any, Callable

from app.services.drama_cross_drive import json_object
from app.services.resource_share_identity import extract_explicit_seasons_from_texts, extract_explicit_target_season


@dataclass(frozen=True)
class GapDeliveryRequest:
    task: Any
    missing_slots: frozenset[tuple[int, int]]
    target_season: int | None
    preferred_channels: tuple[str, ...]
    tmdb_details: dict | None = None


def excluded_delivery_text(text: str) -> bool:
    """磁力没有网盘预览，任务名、资源标题和附带文件名均执行分享补集的正片限制。"""
    from app.services import drama_gap_fill_policy as policy, drama_variety as variety
    from app.services.task_savepath_snapshot import is_whole_episode

    return bool(text and (policy._VARIETY_TITLE_RE.search(text) or policy.excluded_gap_content(None, text)
                          or not is_whole_episode(text) or policy._MULTI_SEASON_RE.search(text)
                          or variety.season_pack(text)))


def delivery_eligibility(task, *, tmdb_details=None, target_season=None, missing_slots=()) -> tuple[int | None, str]:
    """返回单季约束和拒绝原因。已追到的最新季不能代替多季任务的明确选择。"""
    from app.services import drama_gap_fill_policy as policy
    from app.services.drama_share_repair_gates import resolve_effective_target_season

    extra = json_object(getattr(task, "extra_json", None))
    details = tmdb_details if isinstance(tmdb_details, dict) else {}
    name = str(getattr(task, "taskname", "") or "")
    if (getattr(task, "is_variety", False) or details.get("is_variety")
            or policy._is_variety_tmdb_or_name(task, extra, details)
            or policy.resolve_task_content_profile(task, tmdb_genres=details.get("genres")) == "variety"
            or excluded_delivery_text(name)):
        return None, "reject_variety_or_non_main"
    if extra.get("allow_multi_season") or len(extract_explicit_seasons_from_texts([name])) > 1:
        return None, "reject_multi_season_pack"
    locked = resolve_effective_target_season(task, extract_explicit_target_season(task))
    regular = policy._count_tmdb_regular_seasons(details)
    slots = {sn for sn, _ in missing_slots or ()}
    if locked is None:
        if (len(regular) > 1 or (policy._positive_int(details.get("number_of_seasons")) or 0) > 1
                or (target_season is None and len(slots) > 1)):
            return None, "reject_ambiguous_season"
        locked = regular[0] if regular else target_season
        if locked is None and slots:
            locked = next(iter(slots))
    if locked is not None and (locked <= 0 or (slots and locked not in slots)
                               or (target_season is not None and locked != target_season)):
        return None, "reject_season_mismatch"
    return locked, ""


def blocked_slots(extra, slots):
    if "selected_fids" in extra:
        return True
    config = json_object(extra.get("auto_search"))
    state = json_object(config.get("repair_state"))
    pending = json_object(state.get("pending_transfer"))
    if pending.get("status") not in {"dispatched", "receipt_timeout", "pending_reconcile"}:
        return False
    expected = json_object(pending.get("operation")).get("expected_slots")
    if not isinstance(expected, list) or not expected:
        return True
    for pair in expected:
        if not isinstance(pair, list) or len(pair) != 2 or any(type(v) is not int for v in pair):
            return True
        if tuple(pair) in slots:
            return True
    return False


class GapDeliveryDispatcher:
    def __init__(self, *, share: Callable | None = None, offline_115: Callable | None = None):
        self.handlers = {"share": share, "offline_115": offline_115}

    def dispatch(self, request: GapDeliveryRequest):
        extra = json_object(getattr(request.task, "extra_json", None))
        if blocked_slots(extra, request.missing_slots):
            return None
        _, reason = delivery_eligibility(request.task, tmdb_details=request.tmdb_details,
                                        target_season=request.target_season, missing_slots=request.missing_slots)
        if reason:
            return None
        for channel in request.preferred_channels:
            if channel == "pt_qb":
                subscription = extra.get("pt_qb_subscription_id")
                if (extra.get("pt_qb_enabled") is not True or not subscription or not request.missing_slots
                        or not request.target_season or not getattr(request.task, "tmdb_id", None)):
                    continue
                from app.services.pt_qb.orchestrator import deliver_subscription_gaps
                return deliver_subscription_gaps(request, subscription)
            if channel == "offline_115" and extra.get("magnet_fallback_enabled") is not True:
                continue
            handler = self.handlers.get(channel)
            if handler:
                # 外部写入后不自动尝试第二个通道，避免回执丢失时重复投递。
                return handler(request)
        return None
