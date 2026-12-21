from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.path_utils import escape_like
from app.models.invalid_share_link import InvalidShareLink
from app.services.drama_share_expiry import classify_share_failure
from app.services.resource_share_identity import normalize_share_identity

DEFAULT_INVALID_SHARE_TTL_SECONDS = 7 * 86400
_TTL_TAG_RE = re.compile(r"\[ttl=(\d+)s\]")


_INCOMPLETE = re.compile(
    r"不完整|未完成|截断|采样|部分结果|预算|请求已取消|任务已取消|预览已取消|"
    r"incomplete|partial|truncat|sampled|cancelledError|cancel(?:led|ed) (?:request|task)|"
    r"preview_complete[\"']?\s*[:=]\s*false|time[-_ ]?out|timed out|deadline", re.I,
)


def incomplete_preview_message(message: str | None) -> bool:
    return bool(message and _INCOMPLETE.search(message))


def confirmed_invalid_share(message: str | None) -> bool:
    clean = _TTL_TAG_RE.sub("", str(message or "")).strip()
    return bool(clean and not incomplete_preview_message(clean)
                and classify_share_failure(clean).is_confirmed_share_invalid)


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def fits_shareurl_column(db: Session, url: str) -> bool:
    """Both URL primary keys use the same dialect-specific capacity. Never truncate."""
    dialect = db.get_bind().dialect
    column = InvalidShareLink.__table__.c.shareurl
    return bool(url) and len(url) <= column.type.dialect_impl(dialect).length


def share_key(url: str) -> str:
    identity = normalize_share_identity(url)
    return f"{identity[0]}:{identity[1]}" if identity else ""


def canonical_share_key(url: str) -> str:
    """保留非根子目录 fid 的规范化键，避免误合并不同子目录。"""
    identity = normalize_share_identity(url)
    if not identity:
        return ""
    dt, code, subdir, _pwd = identity
    return f"{dt}:{code}:{subdir}" if subdir else f"{dt}:{code}"


def _extract_entry_ttl_seconds(message: str | None, default_ttl: int) -> int:
    m = _TTL_TAG_RE.search(str(message or ""))
    if m:
        try:
            return max(1, int(m.group(1)))
        except (TypeError, ValueError):
            return max(1, int(default_ttl))
    return max(1, int(default_ttl))


def _encode_message_with_ttl(message: str | None, ttl_seconds: int | None) -> str | None:
    clean = _TTL_TAG_RE.sub("", str(message or "")).strip()
    if ttl_seconds is None or int(ttl_seconds) == DEFAULT_INVALID_SHARE_TTL_SECONDS:
        return clean or None
    ttl = max(1, int(ttl_seconds))
    return f"{clean} [ttl={ttl}s]".strip()


def _entry_expires_at(row: InvalidShareLink, default_ttl: int) -> datetime | None:
    base_ts = _as_naive_utc(getattr(row, "updated_at", None) or getattr(row, "created_at", None))
    if base_ts is None:
        return None
    ttl = _extract_entry_ttl_seconds(getattr(row, "message", None), default_ttl)
    return base_ts + timedelta(seconds=ttl)


_PASSCODE_ERROR_HINTS = (
    "提取码错误", "访问码错误", "密码错误", "提取码不正确",
    "wrong password", "wrong passcode", "invalid passcode", "invalid password",
)


def _is_passcode_failure(message: str | None) -> bool:
    low = str(message or "").strip().lower()
    return bool(low and any(tok in low for tok in _PASSCODE_ERROR_HINTS))


def _identities_match_for_invalidation(
    stored_url: str,
    alias_url: str,
    *,
    stored_message: str | None = None,
) -> bool:
    """精确判定负缓存匹配边界：区分提取码错误与不同非根子目录，杜绝跨口令/跨子目录连坐误杀。"""
    if stored_url == alias_url:
        return True
    s_ident = normalize_share_identity(stored_url)
    a_ident = normalize_share_identity(alias_url)
    if s_ident is None or a_ident is None:
        return False
    s_dt, s_code, s_subdir, s_pwd = s_ident
    a_dt, a_code, a_subdir, a_pwd = a_ident
    if s_dt != a_dt or s_code != a_code:
        return False
    # 1. 提取码错误仅作用于相同提取码，绝不连坐正确提取码或无码兄弟链接
    if _is_passcode_failure(stored_message):
        if s_pwd != a_pwd:
            return False
    # A failure below the root cannot invalidate the root or a sibling.
    if s_subdir and s_subdir != a_subdir:
        return False
    # 3. 显式写入过提取码且与当前待查提取码不同时，若存在具体报错文案则不跨口令误杀
    if stored_message and s_pwd != a_pwd:
        return False
    return True


def _match_rows(
    db: Session,
    urls: list[str],
    *,
    now: datetime | None = None,
    ttl_seconds: int = DEFAULT_INVALID_SHARE_TTL_SECONDS,
    include_expired: bool = False,
) -> dict[str, InvalidShareLink]:
    """只读匹配失效记录（按 TTL 过滤，读命中严禁修改行或续命 TTL）。"""
    ref_now = _as_naive_utc(now) or _utcnow_naive()
    eff_ttl = max(1, int(ttl_seconds or DEFAULT_INVALID_SHARE_TTL_SECONDS))
    matches: dict[str, InvalidShareLink] = {}
    for offset in range(0, len(urls), 100):
        batch = set(urls[offset : offset + 100])
        by_key: dict[str, list[str]] = {}
        for url in batch:
            key = canonical_share_key(url) or share_key(url)
            if key:
                by_key.setdefault(key, []).append(url)
        column = InvalidShareLink.shareurl
        conditions = [column.in_(batch)]
        codes: set[str] = set()
        for url in batch:
            ident = normalize_share_identity(url)
            if ident is not None and ident[0] != "magnet":
                codes.add(ident[1])
        conditions.extend(column.contains(code, autoescape=True) for code in codes)
        if any(k.startswith("magnet:") for k in by_key):
            conditions.append(column.like("magnet:%"))
        for row in db.scalars(select(InvalidShareLink).where(or_(*conditions))):
            stored = str(row.shareurl or "")
            if not include_expired:
                # Legacy manual entries have no message. Never revive a historical timeout.
                if row.message and _TTL_TAG_RE.sub("", row.message).strip() and not confirmed_invalid_share(row.message):
                    continue
                exp = _entry_expires_at(row, eff_ttl)
                if exp is not None and exp <= ref_now:
                    continue
            if stored in batch:
                matches[stored] = row
            stored_base = share_key(stored)
            if stored_base:
                for alias in batch:
                    if alias not in matches and _identities_match_for_invalidation(
                        stored, alias, stored_message=getattr(row, "message", None),
                    ):
                        matches[alias] = row
    return matches


def _matches(db: Session, urls: list[str]) -> dict[str, str]:
    """返回请求 URL 到原始库内 URL 的映射，旧记录无需回填。"""
    rows = _match_rows(db, urls, include_expired=True)
    return {alias: str(row.shareurl) for alias, row in rows.items()}


def upsert_invalid_share_link(
    db: Session,
    *,
    shareurl: str,
    drive_type: str | None = None,
    message: str | None = None,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
    confirm_only: bool = True,
    preview_complete: bool = True,
    renew_ttl: bool = False,
) -> bool:
    """记录确认失效的单条分享链接（带失效时间与 TTL）；已有未过期负缓存命中不续命 TTL。"""
    url = str(shareurl or "").strip()
    if not fits_shareurl_column(db, url):
        return False

    # Keep confirm_only for legacy callers. A message-less manual ban is explicit;
    # a provider error always needs affirmative evidence, even for forced updates.
    if preview_complete is not True or incomplete_preview_message(message):
        return False
    if message is not None and not confirmed_invalid_share(message):
        return False

    ref_now = _as_naive_utc(now) or _utcnow_naive()
    eff_ttl = max(1, int(ttl_seconds or DEFAULT_INVALID_SHARE_TTL_SECONDS))
    existing_map = _match_rows(db, [url], now=ref_now, ttl_seconds=eff_ttl, include_expired=True)
    item = existing_map.get(url)
    if item is not None and not _identities_match_for_invalidation(item.shareurl, url, stored_message=message):
        item = None
    if item is None:
        item = InvalidShareLink(
            shareurl=url,
            created_at=ref_now,
            updated_at=ref_now,
            hit_count=1,
        )
        item.drive_type = str(drive_type or "").strip() or None
        item.message = _encode_message_with_ttl(message, ttl_seconds)
        db.add(item)
        db.flush()
        return True

    exp = _entry_expires_at(item, eff_ttl)
    prior = _TTL_TAG_RE.sub("", str(item.message or "")).strip()
    still_active = exp is not None and exp > ref_now and (not prior or confirmed_invalid_share(prior))
    if still_active and not renew_ttl:
        # 门① 铁律：已有未过期负缓存严禁续命 TTL（强制保留原 updated_at 不延长失效窗口）
        if message is None:
            orig_updated_at = item.updated_at
            new_dt = str(drive_type or item.drive_type or "").strip() or None
            new_hits = int(getattr(item, "hit_count", 0) or 0) + 1
            db.execute(
                update(InvalidShareLink)
                .where(InvalidShareLink.shareurl == item.shareurl)
                .values(drive_type=new_dt, hit_count=new_hits, updated_at=orig_updated_at)
            )
            item.drive_type = new_dt
            item.hit_count = new_hits
            item.updated_at = orig_updated_at
            db.flush()
            return True
        return False

    item.drive_type = str(drive_type or item.drive_type or "").strip() or None
    item.message = _encode_message_with_ttl(message or item.message, ttl_seconds)
    item.hit_count = int(getattr(item, "hit_count", 0) or 0) + 1
    item.updated_at = ref_now
    db.flush()
    return True


def list_invalid_shareurls(
    db: Session,
    *,
    shareurls: list[str],
    now: datetime | None = None,
    ttl_seconds: int = DEFAULT_INVALID_SHARE_TTL_SECONDS,
) -> set[str]:
    """只读查询仍处于有效 TTL 内的失效分享链接集合（严禁写库或续命 TTL）。"""
    urls = [str(x or "").strip() for x in (shareurls or [])]
    urls = [x for x in urls if x]
    if not urls:
        return set()

    return set(_match_rows(db, urls, now=now, ttl_seconds=ttl_seconds, include_expired=False))


def get_invalid_share_entries(
    db: Session,
    *,
    shareurls: list[str],
    now: datetime | None = None,
    ttl_seconds: int = DEFAULT_INVALID_SHARE_TTL_SECONDS,
) -> dict[str, dict[str, Any]]:
    """只读返回有效负缓存条目的失效时间与到期时间元数据。"""
    urls = [str(x or "").strip() for x in (shareurls or []) if str(x or "").strip()]
    if not urls:
        return {}
    eff_ttl = max(1, int(ttl_seconds or DEFAULT_INVALID_SHARE_TTL_SECONDS))
    matched = _match_rows(db, urls, now=now, ttl_seconds=eff_ttl, include_expired=False)
    out: dict[str, dict[str, Any]] = {}
    for alias, row in matched.items():
        inv_at = _as_naive_utc(getattr(row, "updated_at", None) or getattr(row, "created_at", None))
        entry_ttl = _extract_entry_ttl_seconds(getattr(row, "message", None), eff_ttl)
        exp_at = (inv_at + timedelta(seconds=entry_ttl)) if inv_at is not None else None
        out[alias] = {
            "invalid_at": inv_at.isoformat() + "Z" if inv_at is not None else None,
            "expires_at": exp_at.isoformat() + "Z" if exp_at is not None else None,
            "ttl_seconds": entry_ttl,
            "message": _TTL_TAG_RE.sub("", str(row.message or "")).strip() or None,
        }
    return out


def list_invalid_share_links(
    db: Session,
    *,
    page: int,
    page_size: int,
    q: str | None,
    drive_type: str | None,
) -> tuple[list[InvalidShareLink], int]:
    stmt = select(InvalidShareLink)
    if q:
        literal = escape_like(str(q).strip())
        stmt = stmt.where(InvalidShareLink.shareurl.like(f"%{literal}%", escape="\\"))
    if drive_type:
        dt = str(drive_type).strip()
        if dt:
            stmt = stmt.where(InvalidShareLink.drive_type == dt)

    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    rows = (
        db.execute(
            stmt.order_by(InvalidShareLink.updated_at.desc())
            .offset((max(int(page), 1) - 1) * max(int(page_size), 1))
            .limit(max(int(page_size), 1))
        )
        .scalars()
        .all()
    )
    return rows, int(total)


def delete_invalid_share_link(db: Session, *, shareurl: str) -> int:
    url = str(shareurl or "").strip()
    if not url:
        return 0
    res = db.execute(delete(InvalidShareLink).where(InvalidShareLink.shareurl == url))
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def clear_invalid_share_links(db: Session, *, drive_type: str | None = None) -> int:
    stmt = delete(InvalidShareLink)
    if drive_type:
        dt = str(drive_type).strip()
        if dt:
            stmt = stmt.where(InvalidShareLink.drive_type == dt)
    res = db.execute(stmt)
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)
