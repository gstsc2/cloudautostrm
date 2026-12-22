"""订阅 / 求片自动派生追剧任务（`tasks`）联动服务。"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.services.drama_cross_drive import restricted_role
from app.services._parts_b7_fix2.binding import PreparedShare, PreviewUnavailable, preview_candidate
from app.services.invalid_share_links import list_invalid_shareurls
from app.services.savepath_reanchor import find_account_managed_root, normalize_cloud_path

logger = logging.getLogger(__name__)


def _sanitize_dirname(title: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", str(title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:120] or "未命名"


def _is_writable_account(account: DriveAccount | None) -> bool:
    """过滤禁用账号、115 sub_player 只读子号及不可写异常账号。"""
    if account is None or not bool(getattr(account, "enabled", False)):
        return False
    if restricted_role(account):
        return False
    status = str(getattr(account, "runtime_status", "") or "").strip().lower()
    if status in {"error", "invalid", "expired", "inactive", "disabled", "frozen", "offline", "unauthorized"}:
        return False
    return True


def _pick_writable_account(
    db: Session,
    *,
    preferred: str | None = None,
    drive_type: str | None = None,
) -> DriveAccount | None:
    """v3.5.0 止血：先选可写账号（避开 115 只读 sub_player 与不匹配网盘）。"""
    wanted_drive = str(drive_type or "").strip().lower() or None
    if preferred and preferred.strip():
        acc = db.scalars(
            select(DriveAccount).where(DriveAccount.name == preferred.strip(), DriveAccount.enabled.is_(True))
        ).first()
        if _is_writable_account(acc) and (not wanted_drive or str(acc.drive_type or "").strip().lower() == wanted_drive):
            return acc
        return None
    stmt = (
        select(DriveAccount)
        .where(DriveAccount.enabled.is_(True))
        .order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
    )
    if wanted_drive:
        stmt = stmt.where(DriveAccount.drive_type == wanted_drive)
    for acc in db.scalars(stmt):
        if _is_writable_account(acc):
            return acc
    return None


def _pick_default_account_name(db: Session, preferred: str | None = None, *, drive_type: str | None = None) -> str | None:
    acc = _pick_writable_account(db, preferred=preferred, drive_type=drive_type)
    return acc.name if acc is not None else None


def _resolve_account_staging_root(
    db: Session,
    account: DriveAccount | None,
    *,
    explicit_staging_root: str | None = None,
) -> str | None:
    """查找已配置的安全暂存根目录（绝不猜 /媒体库）。"""
    cand = normalize_cloud_path(explicit_staging_root) if explicit_staging_root else ""
    if cand and cand != "/":
        return cand
    if account is None:
        return None
    raw_cfg = getattr(account, "config_json", None)
    if raw_cfg:
        try:
            cfg = json.loads(raw_cfg) if isinstance(raw_cfg, str) else raw_cfg
            if isinstance(cfg, dict):
                for key in ("staging_root", "incoming_dir", "default_transfer_dir", "transfer_root", "offline_dir"):
                    val = normalize_cloud_path(cfg.get(key))
                    if val and val != "/":
                        return val
        except (TypeError, ValueError) as exc:
            logger.debug("parse account config_json staging root skipped: %s", type(exc).__name__)
    root, _src = find_account_managed_root(
        db,
        account_name=account.name,
        drive_type=account.drive_type,
        mode="transfer",
        strict_account=True,
    )
    norm_root = normalize_cloud_path(root) if root else ""
    return norm_root if norm_root and norm_root != "/" else None


def _resolve_backend_savepath(
    db: Session,
    *,
    account: DriveAccount | None,
    norm_title: str,
    norm_type: str,
    tmdb_id: int | None,
    explicit_savepath: str | None,
    preferred_delivery_mode: str | None,
    staging_root: str | None,
    category_matched: bool | None,
    library_root: str | None,
) -> tuple[str | None, dict[str, Any], str]:
    """后端统一定落点：
    - 若调用方未显式传 savepath：
      * 仅当 preferred_delivery_mode=='direct' 且 TMDB 已匹配且分类规则命中且目标媒体库根存在时才直达；
      * 否则绝不猜 `/媒体库`，回退已配置安全暂存目录（如 `/incoming`），并保留原偏好 `preferred_mode`、不发直达刷新；
      * 无安全暂存目录即暂停说明（返回 None + `paused_no_safe_staging_root`）。
    """
    safe_dir = _sanitize_dirname(norm_title)
    pref_mode = str(preferred_delivery_mode or "").strip().lower()
    direct_path = str(explicit_savepath or "").strip()
    norm_direct = normalize_cloud_path(direct_path) if direct_path else ""
    looks_like_library_direct = bool(
        norm_direct and (
            norm_direct == "/媒体库"
            or norm_direct.startswith("/媒体库/")
            or (library_root and norm_direct.startswith(normalize_cloud_path(library_root).rstrip("/") + "/"))
        )
    )
    if direct_path and pref_mode != "direct" and not (not tmdb_id and (category_matched is False or looks_like_library_direct)):
        return direct_path[:255], {"preferred_mode": pref_mode or "explicit", "actual_mode": "explicit", "direct_refresh": False}, "ok"

    can_direct = bool(
        pref_mode == "direct"
        and tmdb_id
        and category_matched is True
        and (direct_path or (library_root and normalize_cloud_path(library_root) not in ("", "/")))
    )
    if can_direct:
        lib_base = normalize_cloud_path(library_root) if library_root else ""
        target = direct_path or f"{lib_base}/{safe_dir}"
        return target[:255], {
            "preferred_mode": "direct",
            "actual_mode": "direct",
            "direct_refresh": True,
            "fallback_reason": None,
        }, "ok"

    # 回退到已配置的安全暂存目录（绝不猜 /媒体库），同时原样保留用户的偏好设置
    safe_root = _resolve_account_staging_root(db, account, explicit_staging_root=staging_root)
    if not safe_root:
        return None, {
            "preferred_mode": pref_mode or "staging",
            "actual_mode": "paused",
            "direct_refresh": False,
            "fallback_reason": "未匹配到可用的安全暂存目录，已暂停自动创建（不猜测媒体库路径）",
        }, "paused_no_safe_staging_root"

    reason = (
        "未关联 TMDB 作品，已安全回退至暂存目录"
        if not tmdb_id
        else ("未命中媒体分类规则，已安全回退至暂存目录" if category_matched is not True else "使用安全暂存目录")
    )
    return f"{safe_root}/{safe_dir}"[:255], {
        "preferred_mode": pref_mode or "staging",
        "actual_mode": "staging_fallback" if pref_mode == "direct" else "staging",
        "direct_refresh": False,
        "fallback_reason": reason,
    }, "ok"


def _find_existing_by_event_key(db: Session, event_key: str | None) -> Task | None:
    ek = str(event_key or "").strip()
    if not ek:
        return None
    ek_ascii = json.dumps(ek, ensure_ascii=True)[1:-1]
    for row in db.scalars(select(Task).where(Task.task_type == "drama").order_by(Task.id.desc())):
        raw = getattr(row, "extra_json", None)
        if not raw or (ek not in raw and ek_ascii not in raw):
            continue
        try:
            ex = json.loads(raw)
        except (TypeError, ValueError) as exc:
            logger.debug("find_existing_by_event_key skip invalid json task_id=%s err=%s", row.id, type(exc).__name__)
            continue
        keys = ex.get("linked_event_keys") if isinstance(ex, dict) else None
        if isinstance(keys, list) and ek in keys:
            return row
    return None


def prepare_keywords(db, row, batch, discover, search):
    """Finish all provider work before the subscription writer locks the row."""
    from app.services._parts_b7_fix2.binding import preview_keywords

    discover(db, row, batch, search)
    if row.auto_create_task and batch.items:
        preview_keywords(db, batch, json.loads(row.task_defaults_json or "{}").get("account_name"))


def prepare_shares(db, batch, titles):
    """自动建单前在写会话外检索，写入时仍由 ensure_drama_task_for_media 判重。"""
    from app.services.subscription_source_health import scope

    names = list(dict.fromkeys(titles))
    existing = set()
    if names:
        with scope(db) as reader:
            for start in range(0, len(names), 500):
                existing.update(
                    reader.scalars(
                        select(Task.taskname).where(
                            Task.task_type == "drama",
                            Task.taskname.in_(names[start:start + 500]),
                        )
                    )
                )
    entries = {i.get("media_title") or i.get("title"): i for i in batch.items if isinstance(i, dict)}
    for title in names:
        if title in existing:
            batch.shares[title] = (None, None)
            continue
        entry = entries.get(title, {})
        raw_tmdb = entry.get("tmdb_id") or (entry.get("tmdb", {}).get("id") if isinstance(entry.get("tmdb"), dict) else None)
        url, error = _search_shareurl_for_title(db, title, media_type=entry.get("media_type") or "tv",
                                                tmdb_id=int(raw_tmdb) if raw_tmdb else None)
        batch.shares[title] = (url, scrub_sensitive_text(error) if error else None)


def _candidate_matches_season(item, season):
    if season is None:
        return True
    from app.services.resource_share_identity import extract_explicit_seasons_from_texts

    for key in ("season", "season_number", "target_season"):
        number = item.get(key)
        if number is not None and str(number).isdigit() and int(number) != season:
            return False
    for key in ("taskname", "title", "name", "episode_hint", "content", "season"):
        text = str(item.get(key) or "")
        explicit = extract_explicit_seasons_from_texts([text])
        if re.search(r"(?i)(?<![a-z0-9])(?:s|season\s*)0+(?!\d)|第\s*[零0]+\s*季", text):
            explicit.add(0)
        if explicit and season not in explicit:
            return False
    return True


def release_preview_reader(db):
    """End a read phase only. Never commit pending work owned by a caller."""
    from app.db.session import sqlite_session_holds_write_lock

    if db is None or not db.in_transaction():
        return
    from sqlalchemy.orm import SessionTransactionOrigin
    tx = db.get_transaction()
    if (tx.origin != SessionTransactionOrigin.AUTOBEGIN or db.in_nested_transaction()
            or db.new or db.deleted or db.dirty or sqlite_session_holds_write_lock(db)
            or tx._new or tx._deleted or tx._dirty):
        raise PreviewUnavailable("订阅写入中，稍后重试预览")
    db.rollback()


def _search_shareurl_for_title(
    db: Session | None,
    title: str,
    *,
    allowed_drives: set[str] | None = None,
    season: int | None = None,
    media_type="tv", tmdb_id=None, account_name=None,
) -> tuple[str | None, str | None]:
    try:
        from app.services import resource_search
        from app.services.subscription_discovery import SearchReport

        report = SearchReport()
        results, _updated, msg = resource_search.fetch_task_suggestions(
            db,
            title,
            0,
            filter_invalid=True,
            source_report=report,
            season=season,
        )
        from app.services.resource_grouping import expand_suggestions

        enriched_results = []
        for grp in (results or []):
            if not isinstance(grp, dict):
                continue
            grp_copy = dict(grp)
            raw_alts = grp_copy.get("alternatives")
            if isinstance(raw_alts, list) and raw_alts:
                parent_season = next(
                    (grp_copy.get(k) for k in ("season", "season_number", "target_season") if grp_copy.get(k) is not None),
                    None,
                )
                fixed_alts = []
                for alt in raw_alts:
                    if not isinstance(alt, dict):
                        continue
                    alt_copy = dict(alt)
                    if parent_season is not None and not any(
                        alt_copy.get(k) is not None for k in ("season", "season_number", "target_season")
                    ):
                        # 仅当备用链接自身没有任何显式季线索时继承主条目季号，避免错季备用链漏网
                        alt_texts = [str(alt_copy.get(k) or "") for k in ("taskname", "title", "name", "episode_hint", "content")]
                        from app.services.resource_share_identity import extract_explicit_seasons_from_texts
                        if not extract_explicit_seasons_from_texts(alt_texts) and not any(
                            re.search(r"(?i)(?<![a-z0-9])(?:s|season\s*)0+(?!\d)|第\s*[零0]+\s*季", t) for t in alt_texts
                        ):
                            alt_copy["season_number"] = parent_season
                    fixed_alts.append(alt_copy)
                grp_copy["alternatives"] = fixed_alts
            enriched_results.append(grp_copy)

        urls = [str(item["shareurl"]).strip() for item in expand_suggestions(enriched_results)
                if _candidate_matches_season(item, season)]
        dead = list_invalid_shareurls(db, shareurls=urls) if (db is not None and urls) else set()
        candidates = [url for url in urls if url and url not in dead and (
            not allowed_drives or str(AdapterRegistry.detect_drive_type(url) or "").lower() in allowed_drives)]
        if candidates:
            release_preview_reader(db)
        chosen = preview_candidate(db, candidates, title, season=season, account_name=account_name,
                                    media_type=media_type, tmdb_id=tmdb_id)
        if chosen:
            return chosen, None

        clean_msg = scrub_sensitive_text(str(msg or "").strip())
        if report.account_unavailable:
            return None, clean_msg or "没有可用的网盘账号"
        if report.scope_skipped:
            return None, clean_msg or "搜索源已按适用网盘全部跳过"
        if report.timed_out:
            logger.warning("订阅自动检索分享链接超时 detail=%s", clean_msg)
            return None, clean_msg or "部分搜索源超时"
        if report.failed or (report.active_count > 0 and report.succeeded_count == 0):
            logger.warning("订阅自动检索分享链接源异常 detail=%s", clean_msg)
            return None, clean_msg or "搜索源异常"
        if report.active_count == 0 and report.succeeded_count == 0 and clean_msg:
            if not any(clean_msg.startswith(pfx) for pfx in ("命中缓存", "已过滤", "已限定", "已按网盘类型过滤")):
                logger.warning("订阅自动检索分享链接不可用 detail=%s", clean_msg)
                return None, clean_msg
    except Exception as exc:
        logger.warning("自动检索分享链接失败 err=%s", scrub_sensitive_text(str(exc)))
        return None, scrub_sensitive_text(str(exc)) or "分享检索暂不可用"
    return None, None


def _season_matches(task: Task, season: int | None) -> bool:
    try:
        extra = json.loads(task.extra_json or "{}")
        if not isinstance(extra, dict):
            return False
        target = extra.get("target_season")
        if target is None:
            target = extra.get("season")
        return (target is None and season is None) or (
            season is not None and str(target).strip().isdigit() and int(target) == season
        )
    except (TypeError, ValueError) as exc:
        logger.debug("无法校验任务季号 task_id=%s err=%s", task.id, type(exc).__name__)
        return False


def _find_compatible_task(db, norm_title, norm_type, tmdb_id, event_key, season):
    # 1. 事件重放幂等去重（严格限定 drama 任务，防止跨类型下载/离线任务误复用）
    existing: Task | None = _find_existing_by_event_key(db, event_key)
    if existing is not None:
        same_work = (int(tmdb_id) == existing.tmdb_id if tmdb_id and existing.tmdb_id
                     else existing.taskname == norm_title)
        if (not same_work or existing.tmdb_media_type not in (None, norm_type)
                or not _season_matches(existing, season)):
            existing = None
    if existing is None and tmdb_id:
        matches = db.scalars(
            select(Task).where(
                Task.task_type == "drama",
                Task.tmdb_id == int(tmdb_id),
                Task.tmdb_media_type == norm_type,
            )
        )
        existing = next((t for t in matches if _season_matches(t, season)), None)
    if existing is None:
        title_candidates = db.scalars(
            select(Task).where(
                Task.task_type == "drama",
                Task.taskname == norm_title,
                or_(Task.tmdb_media_type == norm_type, Task.tmdb_media_type.is_(None)),
            )
        ).all()
        req_tmdb_id = int(tmdb_id) if tmdb_id else None
        for cand in title_candidates:
            cand_tmdb_id = getattr(cand, "tmdb_id", None)
            if req_tmdb_id is not None and cand_tmdb_id is not None and int(cand_tmdb_id) != req_tmdb_id:
                continue
            if not _season_matches(cand, season):
                continue
            existing = cand
            break
    return existing


def prepare_subreq_share(db, *, title, media_type, tmdb_id, event_key, season, account_name, shareurl):
    """读完账号及失效链接后释放连接，搜源不借用审批会话。"""
    if _find_compatible_task(db, title, media_type, tmdb_id, event_key, season):
        return None
    url = str(shareurl or "").strip()
    if url in list_invalid_shareurls(db, shareurls=[url]):
        url = ""
    accounts = db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True)))
    drives = {a.drive_type for a in accounts if _is_writable_account(a) and (not account_name or a.name == account_name)}
    if not drives:
        return None
    db.commit()
    if url:
        return preview_candidate(db, [url], title, season=season, account_name=account_name,
                                 media_type=media_type, tmdb_id=tmdb_id)
    url, _ = _search_shareurl_for_title(None, title, allowed_drives=drives, season=season,
                                        media_type=media_type, tmdb_id=tmdb_id, account_name=account_name)
    return url


def ensure_drama_task_for_media(
    db: Session,
    *,
    title: str,
    media_type: str = "tv",
    tmdb_id: int | None = None,
    season: int | None = None,
    share_prepared: bool = False,
    shareurl: str | None = None,
    savepath: str | None = None,
    account_name: str | None = None,
    auto_search_share: bool = True,
    event_key: str | None = None,
    preferred_delivery_mode: str | None = None,
    staging_root: str | None = None,
    category_matched: bool | None = None,
    library_root: str | None = None,
) -> tuple[Task | None, str]:
    """按事件键 / TMDB ID / 标题幂等查找或创建追剧任务（先选可写账号再定安全落点）。"""
    norm_title = str(title or "").strip()
    if not norm_title:
        return None, "invalid_title"
    norm_type = "movie" if str(media_type or "").strip().lower() == "movie" else "tv"

    existing = _find_compatible_task(db, norm_title, norm_type, tmdb_id, event_key, season)
    if existing is not None:
        return existing, "reused"

    # 2. 先选可写账号（过滤 115 sub_player 只读子号与不可用账号）
    resolved_url = str(shareurl or "").strip()
    if resolved_url.lower().startswith("magnet:"):
        return None, "magnet_not_supported_for_drama_task"
    url_drive = str(AdapterRegistry.detect_drive_type(resolved_url) or "").strip().lower() if resolved_url else None
    all_writable = [
        a for a in db.scalars(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        if _is_writable_account(a)
    ]
    writable_drives = {str(a.drive_type or "").strip().lower() for a in all_writable if a.drive_type}

    if resolved_url:
        if resolved_url in list_invalid_shareurls(db, shareurls=[resolved_url]):
            if not auto_search_share or share_prepared:
                return None, "invalid_shareurl"
            # 首条传入链接命中负缓存且允许自动搜源时，清掉死链并继续检索后续有效候选
            resolved_url = ""
            url_drive = None

    if resolved_url:
        account = _pick_writable_account(db, preferred=account_name, drive_type=url_drive)
    else:
        account = _pick_writable_account(db, preferred=account_name)
        if account is None and all_writable:
            account = all_writable[0]

    if account is None:
        return None, "no_writable_account"

    if resolved_url and not (isinstance(shareurl, PreparedShare)
                             and shareurl.identity == (norm_title, norm_type, season, tmdb_id)):
        if isinstance(shareurl, PreparedShare):
            return None, "unverified_shareurl"
        name = account.name
        try:
            release_preview_reader(db)
            verified = preview_candidate(db, [resolved_url], norm_title, season=season, media_type=norm_type,
                                         account_name=name, tmdb_id=tmdb_id)
        except PreviewUnavailable as exc:
            return None, f"search_error:{exc}"
        if not verified:
            return None, "unverified_shareurl"
    search_err: str | None = None
    if not resolved_url and auto_search_share and not share_prepared:
        allowed_drives = {str(account.drive_type or "").strip().lower()} if account_name else writable_drives
        try:
            release_preview_reader(db)
        except PreviewUnavailable as exc:
            return None, f"search_error:{exc}"
        resolved_url, search_err = _search_shareurl_for_title(
            None, norm_title, allowed_drives=allowed_drives or None, season=season,
            media_type=norm_type, tmdb_id=tmdb_id, account_name=account_name)
        resolved_url = resolved_url or ""
        if resolved_url:
            picked_dt = str(AdapterRegistry.detect_drive_type(resolved_url) or "").strip().lower()
            if picked_dt and picked_dt != str(account.drive_type or "").strip().lower():
                account = _pick_writable_account(db, preferred=account_name, drive_type=picked_dt)
                if account is None:
                    return None, "no_writable_account"
    if not resolved_url:
        return None, (f"search_error:{search_err}" if search_err else "no_shareurl")
    if resolved_url.lower().startswith("magnet:"):
        return None, "magnet_not_supported_for_drama_task"

    # 3. 后端定安全落点（无 TMDB/无分类不直达媒体库，不猜 /媒体库，无安全暂存即暂停说明）
    resolved_savepath, path_policy, path_status = _resolve_backend_savepath(
        db,
        account=account,
        norm_title=norm_title,
        norm_type=norm_type,
        tmdb_id=tmdb_id,
        explicit_savepath=savepath,
        preferred_delivery_mode=preferred_delivery_mode,
        staging_root=staging_root,
        category_matched=category_matched,
        library_root=library_root,
    )
    if not resolved_savepath:
        return None, path_status

    extra_payload: dict[str, Any] = {
        "auto_search": {"enabled": bool(auto_search_share)},
        "savepath_policy": path_policy,
    }
    if season is not None:
        extra_payload["target_season"] = season
    if event_key and str(event_key).strip():
        extra_payload["linked_event_keys"] = [str(event_key).strip()]

    from app.services.tasks import create_task

    # 求片并发命中相同作品时，借已有 task_uid 唯一索引串行化最终写入。
    task_fields = dict(task_type="drama", taskname=norm_title[:255], shareurl=resolved_url,
                       savepath=resolved_savepath[:255], account_name=account.name,
                       tmdb_id=int(tmdb_id) if tmdb_id else None, tmdb_media_type=norm_type,
                       enabled=True, extra=extra_payload)
    if not share_prepared or not str(event_key or "").startswith("subreq:"):
        return create_task(db, **task_fields), "created"
    identity = [norm_type, int(tmdb_id) if tmdb_id else norm_title, season]
    uid = uuid.uuid5(uuid.NAMESPACE_URL, "subreq:" + json.dumps(identity)).hex
    try:
        with db.begin_nested():
            task = create_task(db, task_uid=uid, **task_fields)
    except (IntegrityError, ApiError) as exc:
        if isinstance(exc, ApiError) and exc.code != "TASK_DUPLICATE_SHAREURL":
            raise
        existing = _find_compatible_task(db, norm_title, norm_type, tmdb_id, event_key, season)
        if existing is None:
            if isinstance(exc, ApiError):
                return None, "duplicate_shareurl"
            raise
        return existing, "reused"
    return task, "created"
