"""Phase 5-2: 追剧保存路径双策略（「落转存目录 / 直达媒体库」，语义：首选而非保证直达）。

核心不变量：
1. 优先级：本次手选 > 后端用户偏好（user_ui_preferences.drama_savepath_mode）> 智能初值
   （未设过偏好时：已启用监控整理→默认 transfer，未启用→默认 library；智能初值绝不写入持久化偏好）。
2. 执行时二次把关：直达媒体库必须同时满足
   (a) TMDB 已匹配（tmdb_id > 0 且 media_type 为 movie/tv）
   (b) 分类规则命中有效目标
   (c) 目标目录合法且落在受管媒体库根内、不与活跃监控源重叠
   任意一项不满足则安全回退至受管转存目录并给大白话原因，且绝不修改用户的持久化偏好。
3. 一笔任务只走一条链：直达校验通过时归属 `drama_direct`（不进监控整理队列）；回退到受监控转存目录时归属 `monitor_organize`。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.ingest_ownership import resolve_ingest_ownership
from app.services.monitor_organize import classify
from app.services.savepath_reanchor import (
    find_account_managed_root,
    is_cloud_path_within,
    normalize_cloud_path,
)
from app.services.tmdb_cache import get_tmdb_detail_cached
from app.services.user_ui_preferences import get_user_ui_preferences

logger = logging.getLogger(__name__)

_VALID_MODES = frozenset({"transfer", "library"})


def has_active_monitor_organize(db: Session, *, account_name: str | None = None) -> bool:
    """检查是否存在已启用的云盘监控整理（用于推导未设偏好时的智能初值，只读零写入）。"""
    clean_acc = str(account_name or "").strip()
    sources = list(
        db.execute(
            select(MonitorSource).where(
                MonitorSource.enabled.is_(True),
                MonitorSource.source_type != "local",
            )
        )
        .scalars()
        .all()
    )
    if clean_acc:
        matching_src_ids = {
            int(s.id)
            for s in sources
            if str(getattr(s, "account_name", "") or "").strip() == clean_acc
        }
        if matching_src_ids:
            return True
    if sources:
        return True
    active_task = db.execute(
        select(MonitorOrganizeTask.id).where(MonitorOrganizeTask.enabled.is_(True)).limit(1)
    ).scalar_one_or_none()
    return active_task is not None


def resolve_drama_savepath_mode_priority(
    db: Session,
    *,
    user_id: int | None,
    manual_choice: str | None = None,
    account_name: str | None = None,
) -> dict[str, Any]:
    """严格按 `本次手选 > 后端用户偏好 > 智能初值` 解析保存策略（纯只读，绝不回写智能初值）。"""
    clean_manual = str(manual_choice or "").strip().lower()
    if clean_manual in _VALID_MODES:
        return {"mode": clean_manual, "source": "manual", "user_pref": None}

    user_pref: str | None = None
    if user_id is not None and int(user_id) > 0:
        prefs = get_user_ui_preferences(db, user_id=int(user_id))
        raw_pref = str(prefs.get("drama_savepath_mode") or "").strip().lower()
        if raw_pref in _VALID_MODES:
            user_pref = raw_pref
            return {"mode": user_pref, "source": "user_pref", "user_pref": user_pref}

    smart_mode = "transfer" if has_active_monitor_organize(db, account_name=account_name) else "library"
    return {"mode": smart_mode, "source": "smart_default", "user_pref": None}


def _has_matching_category_rule(db: Session, *, media_type: str, tmdb_id: int) -> bool:
    """检查当前 TMDB 作品是否命中分类规则（纯只读：查 DB 启用规则，库为空时回退内置默认规则，零隐式写入）。"""
    import json

    mt = "movie" if str(media_type or "").strip().lower() == "movie" else "tv"
    grouped = classify.load_rules(db, media_type=mt, create_defaults=False)
    bucket = list(grouped.get(mt) or [])
    if not bucket:
        bucket = [
            classify.CategoryRuleSnapshot(
                id=None,
                media_type=mt,
                name=str(item.get("name") or ""),
                target=str(item.get("target") or ""),
                match_json=json.dumps(item.get("match") or {}, ensure_ascii=False),
                sort_order=idx,
                enabled=True,
            )
            for idx, item in enumerate(classify.DEFAULT_CATEGORY_RULES.get(mt, ()))
        ]
    if not bucket:
        return False

    detail: dict[str, Any] = {}
    try:
        configured, cached_detail, _, _, _ = get_tmdb_detail_cached(db, media_type=mt, tmdb_id=int(tmdb_id))
        if configured and isinstance(cached_detail, dict):
            detail = cached_detail
    except Exception as exc:
        logger.debug("drama_savepath_policy load tmdb detail fallback tmdb_id=%s: %s", tmdb_id, exc)

    matched_rule, _reason = classify.match_rule(bucket, classify.match_details(detail))
    return matched_rule is not None and bool(str(matched_rule.target or "").strip())


def evaluate_direct_library_execution_gate(
    db: Session,
    *,
    task: Any,
    task_data: dict[str, Any],
) -> dict[str, Any]:
    """执行时二次把关：直达媒体库不满足三条件时安全回退至转存目录并给大白话原因（绝不改用户偏好）。"""
    from app.services.drama_writer_scope import bind_runtime_destination

    result = _evaluate_destination(db, task, task_data)
    path = result.get("savepath") or task_data.get("savepath") or getattr(task, "savepath", None)
    bind_runtime_destination(task, task_data, path)
    if result["fell_back"]:
        task_data["savepath"] = path
    if result["reason"]:
        task_data["_savepath_fallback_reason"] = result["reason"]
    return result


def _evaluate_destination(db, task, task_data):
    extra = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
    auto_meta = extra.get("savepath_auto") if isinstance(extra.get("savepath_auto"), dict) else {}
    requested_mode = str(auto_meta.get("preferred_mode") or auto_meta.get("mode") or "").strip().lower()
    if requested_mode != "library":
        return {"checked": False, "allowed_direct": False, "fell_back": False, "reason": ""}
    if auto_meta.get("user_customized") is True:
        return {"checked": False, "allowed_direct": True, "fell_back": False, "reason": ""}

    cur_savepath = normalize_cloud_path(str(task_data.get("savepath") or getattr(task, "savepath", "") or ""))
    account_name = str(task_data.get("account_name") or getattr(task, "account_name", "") or "").strip()
    drive_type = str(auto_meta.get("drive_type") or "").strip().lower()
    tmdb_id = int(task_data.get("tmdb_id") or getattr(task, "tmdb_id", 0) or 0)
    tmdb_media_type = str(task_data.get("tmdb_media_type") or getattr(task, "tmdb_media_type", "") or "").strip().lower()

    fail_reason = ""
    if tmdb_id <= 0 or tmdb_media_type not in ("movie", "tv"):
        fail_reason = "未匹配 TMDB 影片信息，为防误放已自动回退到转存目录"
    elif not _has_matching_category_rule(db, media_type=tmdb_media_type, tmdb_id=tmdb_id):
        fail_reason = "未命中有效分类规则，已自动回退到转存目录等待整理"
    else:
        lib_root, _ = find_account_managed_root(
            db, account_name=account_name or None, drive_type=drive_type, mode="library"
        )
        eff_lib_root = normalize_cloud_path(lib_root or str(auto_meta.get("managed_root") or ""))
        ownership = resolve_ingest_ownership(db, account_name=account_name or None, savepath=cur_savepath)
        if not cur_savepath or cur_savepath == "/" or ".." in cur_savepath.split("/"):
            fail_reason = "目标媒体库路径不合法，已自动回退到转存目录"
        elif eff_lib_root and eff_lib_root != "/" and not is_cloud_path_within(cur_savepath, eff_lib_root):
            fail_reason = "目标目录未落在已配置的媒体库根目录下，已自动回退到转存目录"
        elif ownership.is_monitor_owned:
            fail_reason = "目标目录处于监控整理收件范围内，自动按转存整理链路处理以避免重复入库"

    if not fail_reason:
        return {
            "checked": True,
            "allowed_direct": True,
            "fell_back": False,
            "savepath": cur_savepath,
            "reason": "",
        }

    # 安全回退到受管转存目录（绝不猜目录，无受管转存目录则保持原路径并记录提示）
    transfer_root, _ = find_account_managed_root(
        db, account_name=account_name or None, drive_type=drive_type, mode="transfer"
    )
    if transfer_root and transfer_root != "/":
        leaf = cur_savepath.rsplit("/", 1)[-1].strip() if cur_savepath and cur_savepath != "/" else ""
        if not leaf:
            leaf = str(task_data.get("taskname") or getattr(task, "taskname", "") or "").strip()
        fallback_path = normalize_cloud_path(f"{transfer_root}/{leaf}" if leaf else transfer_root)
        return {
            "checked": True,
            "allowed_direct": False,
            "fell_back": True,
            "savepath": fallback_path,
            "reason": fail_reason,
        }

    return {
        "checked": True,
        "allowed_direct": False,
        "fell_back": False,
        "savepath": cur_savepath,
        "reason": fail_reason,
    }
