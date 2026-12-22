from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import inspect as sa_inspect, select, update
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.task import Task

logger = logging.getLogger(__name__)

# 链接列表上限：超限时优先淘汰最旧的 invalid 项
MAX_SHARE_LINKS = 10

STATUS_UNKNOWN = "unknown"
STATUS_OK = "ok"
STATUS_INVALID = "invalid"

_VALID_STATUSES = {STATUS_UNKNOWN, STATUS_OK, STATUS_INVALID}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


import re

# Issue #6: 移动云盘分享链接的必填 hash 路由（如 https://yun.139.com/shareweb/#/w/i/xxxx 或含 ?fid= 子目录参数）
_CLOUD139_HOSTS = ("yun.139.com", "caiyun.139.com", "mcloud.139.com")
_CLOUD139_HASH_PREFIXES = ("/w/", "/m/", "/share/", "/s/")
_SUBDIR_SHARE_FRAG_RE = re.compile(r"^/list/share/[^/\s#]+", re.IGNORECASE)


def sanitize_shareurl(raw_url: str | None) -> str:
    """DQ-01 + Issue #6: 清洗分享链接中无意义的网页锚点，但按网盘白名单保留必填路由与子目录定位片段。

    保留范围：
    - 磁力/电驴链（magnet: / ed2k:）；
    - 天翼云盘 h5 分享必填路由（cloud.189.cn 的 #/t/...）；
    - 移动云盘分享必填路由（yun.139.com / caiyun.139.com / mcloud.139.com 的 #/w/...、#/m/...、#/share/...）；
    - 各网盘进入子目录后的非空定位片段（#/list/share/<fid>...，空壳 #/list/share 仍裁除）；
    - 115 / 百度等 4–8 位纯提取码片段（如 #abcd）。
    """
    from app.services.resource_share_identity import extract_share_url_from_text, is_short_share_passcode

    url = extract_share_url_from_text(raw_url)
    if not url or url.lower().startswith(("magnet:", "ed2k:")) or "#" not in url:
        return url
    base, frag = url.split("#", 1)
    base_low = base.lower()
    frag_stripped = frag.strip()
    # 1. 天翼云盘 h5/21cn 分享必填路由（cloud.189.cn 的 #/t/...、#/s/... 或 content.21cn.com 的 #...?shareCode=...）
    if ("cloud.189.cn" in base_low and frag_stripped.startswith(("/t/", "/s/"))) or ("content.21cn.com" in base_low and "sharecode=" in frag_stripped.lower()):
        return url
    # 2. 移动云盘分享必填路由（https://yun.139.com/shareweb/#/w/i/xxxx 及 ?fid=... 子目录定位）
    if any(h in base_low for h in _CLOUD139_HOSTS) and frag_stripped.lower().startswith(_CLOUD139_HASH_PREFIXES):
        return url
    # 3. 夸克/UC/阿里云/百度/115/迅雷等子目录定位片段（必须带非空 fid，空壳 #/list/share 仍清洗掉）
    if _SUBDIR_SHARE_FRAG_RE.match(frag_stripped):
        return url
    # 4. 115/百度 4-8 位纯提取码片段（如 #abcd）
    if is_short_share_passcode(frag_stripped):
        return url
    return base.strip()


def _normalize_link(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    url = sanitize_shareurl(item.get("url"))
    if not url:
        return None
    status = str(item.get("status") or STATUS_UNKNOWN).strip().lower()
    if status not in _VALID_STATUSES:
        status = STATUS_UNKNOWN
    share_pwd = str(item.get("share_pwd") or item.get("password") or "").strip()
    if not share_pwd and ("#" in url or "?" in url):
        from app.services.resource_share_identity import normalize_share_identity

        identity = normalize_share_identity(url)
        if identity and identity[0] in ("115", "baidu"):
            share_pwd = identity[3]
    return {
        "url": url,
        **({"share_pwd": share_pwd} if share_pwd else {}),
        "status": status,
        "reason": str(item.get("reason") or "").strip() or None,
        "last_checked_at": item.get("last_checked_at") or None,
        "added_at": item.get("added_at") or None,
        "source": str(item.get("source") or "manual").strip() or "manual",
    }


def new_link(url: str, *, source: str = "manual", status: str = STATUS_UNKNOWN) -> dict[str, Any]:
    return {
        "url": sanitize_shareurl(url),
        "status": status if status in _VALID_STATUSES else STATUS_UNKNOWN,
        "reason": None,
        "last_checked_at": None,
        "added_at": _now_iso(),
        "source": source,
    }


def load_share_links(task: Task | Any) -> list[dict[str, Any]]:
    """解析任务的多链接列表；为空/损坏时降级为 [shareurl]；保证活跃链接始终在列表中。"""
    links: list[dict[str, Any]] = []
    seen: set[str] = set()
    raw = getattr(task, "shareurl_list_json", None)
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        if isinstance(data, list):
            for item in data:
                link = _normalize_link(item)
                if link is None or link["url"] in seen:
                    continue
                seen.add(link["url"])
                links.append(link)
    active = str(getattr(task, "shareurl", "") or "").strip()
    if active and active not in seen:
        links.insert(0, new_link(active))
    if not links and active:
        links = [new_link(active)]
    return links


def _evict_over_limit(links: list[dict[str, Any]], *, active_url: str) -> list[dict[str, Any]]:
    if len(links) <= MAX_SHARE_LINKS:
        return links
    # 优先淘汰最旧的 invalid 项（按 added_at 升序），活跃链接始终保留
    removable = [
        x for x in links
        if x["url"] != active_url and x["status"] == STATUS_INVALID
    ]
    removable.sort(key=lambda x: str(x.get("added_at") or ""))
    drop_urls: set[str] = set()
    overflow = len(links) - MAX_SHARE_LINKS
    for x in removable[:overflow]:
        drop_urls.add(x["url"])
    links = [x for x in links if x["url"] not in drop_urls]
    # 仍超限时从尾部截断（保留活跃链接）
    while len(links) > MAX_SHARE_LINKS:
        for i in range(len(links) - 1, -1, -1):
            if links[i]["url"] != active_url:
                links.pop(i)
                break
        else:
            break
    return links


def save_share_links(db: Session, task: Task, links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """写回多链接列表：去重、同盘校验、上限淘汰；活跃链接必须在列表中。"""
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in links or []:
        link = _normalize_link(item)
        if link is None or link["url"] in seen:
            continue
        seen.add(link["url"])
        normalized.append(link)
    if not normalized:
        raise bad_request("TASK_SHAREURLS_EMPTY", "分享链接列表不能为空")

    active = str(getattr(task, "shareurl", "") or "").strip()
    if active and active not in seen:
        normalized.insert(0, new_link(active))

    active_url = active or normalized[0]["url"]
    active_drive_type = AdapterRegistry.detect_drive_type(active_url)
    if active_drive_type is None:
        raise bad_request("TASK_SHAREURL_INVALID", "无法识别的网盘分享链接")
    # F-066 / F-067: 放开跨网盘备用链接，每条链接独立记录 drive_type（与 magnet kind），仅拦截无法识别的链接
    for link in normalized:
        dt = AdapterRegistry.detect_drive_type(link["url"])
        if dt is None:
            raise bad_request("TASK_SHAREURL_INVALID", "无法识别的网盘分享链接", detail=link["url"])
        link["drive_type"] = dt
        if dt == "magnet":
            link["kind"] = "magnet"

    normalized = _evict_over_limit(normalized, active_url=active_url)
    task.shareurl_list_json = json.dumps(normalized, ensure_ascii=False)
    db.flush()
    return normalized


def set_share_links_from_urls(
    db: Session,
    task: Task,
    urls: list[str],
    *,
    source: str = "manual",
    bump_on_change: bool = False,
) -> list[dict[str, Any]]:
    """按 url 有序列表重建多链接：保留旧元数据，新 url 置 unknown；urls[0] 提升为活跃链接。"""
    cleaned = [sanitize_shareurl(x) for x in (urls or [])]
    cleaned = list(dict.fromkeys(x for x in cleaned if x))
    if not cleaned:
        raise bad_request("TASK_SHAREURLS_EMPTY", "分享链接列表不能为空")
    previous_active = str(getattr(task, "shareurl", "") or "").strip()
    old_by_url = {x["url"]: x for x in load_share_links(task)}
    links: list[dict[str, Any]] = []
    for url in cleaned:
        old = old_by_url.get(url)
        links.append(old if old is not None else new_link(url, source=source))
    task.shareurl = cleaned[0]
    if bump_on_change and previous_active != cleaned[0]:
        _bump_binding_version(task, source=source, db=db)
    return save_share_links(db, task, links)


def mark_link_status(db: Session, task_id: int, url: str, *, status: str, reason: str | None = None) -> bool:
    """独立更新单条链接状态 + last_checked_at（不存在则忽略）。"""
    task = db.get(Task, int(task_id))
    if task is None:
        return False
    url = str(url or "").strip()
    links = load_share_links(task)
    changed = False
    for link in links:
        if link["url"] != url:
            continue
        link["status"] = status if status in _VALID_STATUSES else STATUS_UNKNOWN
        link["reason"] = str(reason or "").strip() or None
        link["last_checked_at"] = _now_iso()
        changed = True
        break
    if not changed:
        return False
    task.shareurl_list_json = json.dumps(links, ensure_ascii=False)
    db.flush()
    return True


def _safe_int_version(raw: Any) -> int:
    try:
        val = int(raw or 0)
        return max(0, val)
    except (TypeError, ValueError):
        logger.warning("binding_version 非法值 %r，按 0 处理", raw)
        return 0


def preserve_monotonic_binding_version(task: Task, merged_extra: Any) -> Any:
    """防止前端旧弹窗保存 extra 时把已递增的 auto_search.binding_version 倒退回旧值。"""
    if not isinstance(merged_extra, dict):
        return merged_extra
    try:
        prev_obj = json.loads(task.extra_json) if getattr(task, "extra_json", None) else {}
    except Exception as exc:
        logger.debug("preserve_monotonic_binding_version parse skipped: %s", type(exc).__name__)
        return merged_extra
    prev_auto = prev_obj.get("auto_search") if isinstance(prev_obj, dict) and isinstance(prev_obj.get("auto_search"), dict) else None
    if not prev_auto:
        return merged_extra
    old_v = _safe_int_version(prev_auto.get("binding_version"))
    m_auto = dict(merged_extra.get("auto_search") or {}) if isinstance(merged_extra.get("auto_search"), dict) else {}
    if old_v > _safe_int_version(m_auto.get("binding_version")):
        m_auto["binding_version"] = old_v
        for bk in ("last_binding_source", "last_binding_at"):
            if bk in prev_auto:
                m_auto[bk] = prev_auto[bk]
        merged_extra["auto_search"] = m_auto
    return merged_extra


def _bump_binding_version(task: Task, *, source: str = "manual", db: Session | None = None) -> int:
    """门③ 原子版本锁：加行锁并新鲜读取 extra_json 后单调递增 binding_version；解析异常时保留原 blob 绝不清空兄弟键。"""
    tid = int(getattr(task, "id", 0) or 0)
    db_raw: Any = None
    has_db_fresh = False
    if db is not None and tid > 0:
        try:
            dialect = db.get_bind().dialect.name if db.get_bind() is not None else ""
            if dialect == "sqlite":
                db.execute(update(Task).where(Task.id == tid).values(updated_at=Task.updated_at))
            stmt = select(Task.extra_json).where(Task.id == tid)
            if dialect != "sqlite":
                stmt = stmt.with_for_update()
            row = db.execute(stmt.execution_options(populate_existing=True)).first()
            if row is not None:
                db_raw = row[0]
                has_db_fresh = True
        except Exception as exc:
            logger.warning("bump_binding_version 行锁新鲜读取失败 task_id=%s err=%s", tid, type(exc).__name__)

    extra_dirty = False
    try:
        state = sa_inspect(task)
        extra_dirty = bool(state.attrs.extra_json.history.has_changes())
    except Exception as exc:
        logger.debug("bump_binding_version inspect extra_json skipped: %s", type(exc).__name__)
        extra_dirty = False

    raw_mem = getattr(task, "extra_json", None)
    base_raw = raw_mem if (extra_dirty or not has_db_fresh) else db_raw

    if base_raw:
        try:
            extra = json.loads(base_raw)
        except Exception as exc:
            logger.warning("bump_binding_version 保留损坏 extra_json 避免清空兄弟键 task_id=%s err=%s", tid, type(exc).__name__)
            return -1
        if not isinstance(extra, dict):
            logger.warning("bump_binding_version extra_json 非 dict，保留原值 task_id=%s type=%s", tid, type(extra).__name__)
            return -1
    else:
        extra = {}

    db_ver = 0
    if has_db_fresh and db_raw:
        try:
            parsed_db = json.loads(db_raw)
            if isinstance(parsed_db, dict):
                db_auto = parsed_db.get("auto_search")
                if isinstance(db_auto, dict):
                    db_ver = _safe_int_version(db_auto.get("binding_version"))
        except Exception as exc:
            logger.warning("bump_binding_version 解析库内版本跳过 task_id=%s err=%s", tid, type(exc).__name__)

    auto_cfg = extra.get("auto_search")
    if not isinstance(auto_cfg, dict):
        auto_cfg = {"enabled": False} if auto_cfg is False else {}
    else:
        auto_cfg = dict(auto_cfg)
    mem_ver = _safe_int_version(auto_cfg.get("binding_version"))
    next_ver = max(db_ver, mem_ver) + 1
    auto_cfg["binding_version"] = next_ver
    auto_cfg["last_binding_source"] = str(source or "manual")
    auto_cfg["last_binding_at"] = _now_iso()
    extra["auto_search"] = auto_cfg
    task.extra_json = json.dumps(extra, ensure_ascii=False)
    if has_db_fresh and source in ("auto_search", "repair"):
        from app.services.drama_writer_scope import committed_link_change
        committed_link_change(db, task, db_ver, next_ver)
    return next_ver


def save_verified_anchor(db, task_id, url, anchor):
    from app.services.drama_writer_scope import guard_callbacks

    guard_callbacks(db, [task_id])
    if anchor and anchor.state == "verified":
        from app.services.drama_progress_marks import record_progress_mark
        from app.services.drama_start_anchor import anchor_hash, binding_version
        row = db.get(Task, task_id, with_for_update=True)
        if (row and row.shareurl == url and binding_version(row) == anchor.binding_version
                and anchor_hash(url, row.startfid) == anchor.anchor_fid_hash):
            record_progress_mark(db, row, anchor=anchor)


def switch_start_anchor(db, task, new_url, *, explicit=False):
    """Invalidate source identity without turning a missing boundary into an unrestricted run."""
    from app.services.drama_progress_marks import mark_view, read_progress_marks, record_progress_mark
    from app.services.drama_start_anchor import resolve_start_anchor

    mark = read_progress_marks(db, [task.id]).get(task.id)
    prior = mark_view(task, mark).anchor
    if explicit:
        decision = resolve_start_anchor(dict(startfid=task.startfid, shareurl=new_url, clear_start_anchor=not task.startfid),
                                        new_url, [])
    else:
        if prior.state == "none":
            return
        task.startfid = None
        decision = resolve_start_anchor(task, new_url, [], prior)
    if mark or decision.state != "none":
        record_progress_mark(db, task, anchor=decision)


def promote_link(db: Session, task_id: int, url: str, *, source: str = "manual") -> bool:
    """将指定链接提升为活跃链接（移到首位、置 ok、同步 shareurl、清空 shareurl_ban）。"""
    task = db.get(Task, int(task_id))
    if task is None:
        return False
    url = str(url or "").strip()
    links = load_share_links(task)
    hit = next((x for x in links if x["url"] == url), None)
    if hit is None:
        return False
    previous_active = str(getattr(task, "shareurl", "") or "").strip()
    _guard_backup_switch(db, task, url, source)
    if previous_active != url:
        from app.services.drama_writer_scope import guard_callbacks
        guard_callbacks(db, [task.id])
        _bump_binding_version(task, source=source, db=db)
    hit["status"] = STATUS_OK
    hit["reason"] = None
    hit["last_checked_at"] = _now_iso()
    links = [hit] + [x for x in links if x["url"] != url]
    task.shareurl = url
    task.shareurl_ban = None
    task.shareurl_list_json = json.dumps(links, ensure_ascii=False)
    if previous_active != url and previous_active:
        switch_start_anchor(db, task, url)
    db.flush()
    return True


def pick_run_link_candidates(task: Task | Any) -> list[str]:
    """本次运行要处理的全部链接，严格按存储顺序（= 用户设定的转存优先级），跳过已标失效的。

    多链接语义为“多源聚合”：每次运行依次对每条链接做一次转存，哪条先更新就先被转存。
    顺序即优先级：同一集多源都有时，靠前的源先转存，靠后的因去重（目标目录同名比对 +
    转存历史）自动跳过，因此排序决定了最终保留哪个源的版本。
    全部链接都被标失效时回退为仅跑活跃链接，保证任务仍会尝试并能通过失败→封禁→自动修复自愈。
    """
    # load_share_links 已保证活跃链接在列表中（缺失时插入首位），此处不再重排，
    # 以免覆盖用户在界面上调整的优先级
    out = [x["url"] for x in load_share_links(task) if x["status"] != STATUS_INVALID]
    if not out:
        active = str(getattr(task, "shareurl", "") or "").strip()
        return [active] if active else []
    return out


def _landing_key(db, task, url):
    from app.services.drama_start_anchor import binding_version
    from app.services.invalid_share_links import canonical_share_key

    tx = db.get_nested_transaction() or db.get_transaction()
    return tx, task.task_uid, binding_version(task), task.account_name, task.savepath, canonical_share_key(url) or url


def remember_landing(db, task, url, *, cross_drive=False):
    """Only a receipt in this transaction and binding can authorize a backup switch."""
    if isinstance(task, Task) and db.in_transaction():
        db.info["backup_landing"] = (cross_drive, _landing_key(db, task, url))


def _guard_backup_switch(db, task, new_url, source):
    from app.services.drama_link_stability import same_share

    if source not in ("auto_search", "repair", "auto_cross_drive"):
        return
    # Compare the incoming share code. replace_url may only be an unrelated entry to remove.
    if source != "auto_cross_drive" and not any(
            same_share(link["url"], new_url) and not same_share(link["url"], task.shareurl)
            for link in load_share_links(task)):
        return
    if db.info.pop("backup_landing", None) != (source == "auto_cross_drive", _landing_key(db, task, new_url)):
        raise bad_request("TASK_SHAREURL_INVALID", "备用分享尚未确认转存落地，保留当前绑定")


def replace_active_link(
    db: Session,
    task: Task,
    new_url: str,
    *,
    replace_url: str | None = None,
    mark_old_invalid: bool = False,
    old_reason: str | None = None,
    source: str = "repair",
) -> list[dict[str, Any]]:
    """用新链接接管活跃位：新链接插入首位置 ok，旧活跃链接移至尾部（可选标 invalid），清空 shareurl_ban。

    replace_url：被 new_url 替代的原链接（如带 fid 重写前的备用链接），从列表中移除。

    保留其他网盘的可用历史链接，忽略无法识别的旧数据。
    """
    new_url = str(new_url or "").strip()
    if not new_url:
        raise bad_request("TASK_SHAREURLS_EMPTY", "分享链接列表不能为空")
    new_drive_type = AdapterRegistry.detect_drive_type(new_url)
    old_active = str(getattr(task, "shareurl", "") or "").strip()
    replaced = str(replace_url or "").strip()
    _guard_backup_switch(db, task, new_url, source)
    urls = [new_url]
    for link in load_share_links(task):
        url = link["url"]
        drive = AdapterRegistry.detect_drive_type(url)
        if not drive or url in (new_url, old_active):
            continue
        if drive == new_drive_type and url == replaced:
            continue
        if drive == new_drive_type or link["status"] != STATUS_INVALID:
            urls.append(url)
    old_drive = AdapterRegistry.detect_drive_type(old_active) if old_active else None
    keep_old_active = bool(old_drive and old_active != new_url and (
        (old_drive == new_drive_type and old_active != replaced) or
        (old_drive != new_drive_type and not mark_old_invalid)
    ))
    if keep_old_active:
        urls.append(old_active)
    from app.services.drama_writer_scope import guard_callbacks
    guard_callbacks(db, [task.id])
    links = set_share_links_from_urls(db, task, urls, source=source)
    now = _now_iso()
    if old_active and old_active != new_url:
        switch_start_anchor(db, task, new_url)
    for link in links:
        if link["url"] == new_url:
            link["status"] = STATUS_OK
            link["reason"] = None
            link["last_checked_at"] = now
        elif mark_old_invalid and keep_old_active and link["url"] == old_active:
            link["status"] = STATUS_INVALID
            link["reason"] = str(old_reason or "").strip() or "已被自动修复替换"
            link["last_checked_at"] = now
    task.shareurl_list_json = json.dumps(links, ensure_ascii=False)
    task.shareurl_ban = None
    if old_active != new_url:
        _bump_binding_version(task, source=source, db=db)
    db.flush()
    return links


def check_task_share_links(db: Session, task: Task, *, shareurls: list[str] | None = None) -> list[dict[str, Any]]:
    """批量验证链接有效性并返回明细（含 latest_video）。

    shareurls 为空时验证任务已保存的全部链接；传入时验证指定列表（供表单内尚未
    保存的备用链接也能拿到结果），但仅为已存在于任务链接列表中的链接写回状态。
    """
    from app.schemas.task_browse import SharePreviewBatchIn
    from app.services.share_preview_batch import preview_share_batch
    from app.services.share_preview_outcome import (
        ZERO_VIDEO_MESSAGE,
        is_confirmed_zero_video_preview,
        is_preview_usable_for_binding,
        preview_link_status,
    )

    links = load_share_links(task)
    stored_by_url = {x["url"]: x for x in links}

    requested = [str(x or "").strip() for x in (shareurls or [])]
    requested = list(dict.fromkeys(x for x in requested if x))
    urls = requested or [x["url"] for x in links]
    if not urls:
        return []

    account_name = str(getattr(task, "account_name", "") or "").strip() or None
    out, _changed = preview_share_batch(db, SharePreviewBatchIn(shareurls=urls, account_name=account_name))
    by_url = {str(getattr(x, "shareurl", "") or "").strip(): x for x in (out.items or [])}
    now = _now_iso()
    results: list[dict[str, Any]] = []
    for url in urls:
        row = by_url.get(url)
        ok = is_preview_usable_for_binding(row)
        zero_video = is_confirmed_zero_video_preview(row)
        if zero_video:
            message = (str(getattr(row, "message", "") or "").strip() or ZERO_VIDEO_MESSAGE)
        else:
            message = (str(getattr(row, "message", "") or "").strip() or None) if row is not None else "验证无结果"
        status = preview_link_status(row)
        link = stored_by_url.get(url)
        if link is not None:
            link["status"] = status
            link["reason"] = None if ok else message
            link["last_checked_at"] = now
        latest = getattr(row, "latest_video", None) if row is not None else None
        results.append(
            {
                "url": url,
                "ok": ok,
                "message": message,
                "status": status,
                "latest_video": latest.model_dump() if hasattr(latest, "model_dump") else latest,
            }
        )
    task.shareurl_list_json = json.dumps(links, ensure_ascii=False)
    db.flush()
    return results
