r"""v3.1.0 (Batch 4 · B-2): 换源异命名统一 (season, ep) 槽位引擎、8 维 WashSlotKey 与跨格式 .strm 保进度同步。

红队硬约束闭合：
- [P1-5] 电影硬短路；前置剥离小数版号/声道/编码/fps/bit；严禁泛化 `[A-Za-z]+[_.\s-]\d+`（保护 District_9/Ocean_11/Apollo.13/Dune.2/John.Wick.4/SAW_2/TED_2）；
  仅精确匹配当前非电影任务 `task_cjk_initials`（排 2 字母常见词）或已确认剧集子目录纯数字；
- [P1-6] `allow_hdr_variants_coexist` 读取真实配置 `SystemConfig("monitor_organize")["advanced_naming"]["allow_hdr_variants_coexist"]`；
- [P0-6] 同 Stem (.mp4→.mkv) 严禁调 delete_sync，仅 upsert + 精准 unlink 旧 *-mediainfo.json（走 dl302_strm `src.scan_base_path` + `_normalize_strm_output_relative_path` + `_safe_strm_path_parts`）+ 双驱逐 302；
  异 Stem 顺序：新 .strm upsert → 先删 lsdir_cache 旧行 → apply_instant_cloud_delete_strm_sync → 驱逐 302。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
from typing import Any

from sqlalchemy import delete as sa_delete, select
from sqlalchemy.orm import Session

from app.core.net_safety import is_path_within
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.drama_content_guard import extract_cjk_initials
from app.services.media_parser import (
    media_type_from_path,
    normalize_title_key,
    parse_media_path,
)
from app.services.media_parser.types import VIDEO_EXTS, is_video_filename, strip_known_media_ext

logger = logging.getLogger(__name__)

_RES_AND_YEAR_GUARD = frozenset({480, 576, 720, 1080, 2160, 4320})
_COMMON_2LETTER_STOPWORDS = frozenset(
    {
        "in", "on", "at", "to", "of", "is", "it", "an", "as", "by", "or", "no", "so", "up", "do", "go",
        "my", "we", "he", "me", "us", "tv", "hd", "4k", "8k", "dv", "cd", "sp", "ep", "op", "ed", "pv",
        "cm", "av", "bd", "ts", "tc", "dd", "ma", "hq", "nf", "dr", "mr", "ms", "vs", "uk", "cn", "jp",
    }
)
_RE_PRE_STRIP_NOISE = re.compile(
    r"(?:"
    r"(?<!\d)\d{1,2}\.\d{1,2}(?:\.\d{1,2})?(?!\d)"
    r"|(?<![A-Za-z0-9])[257]\.[01](?:\.[24])?(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])(?:[HhXx]\.?26[45]|AV1|HEVC|AVC)(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])\d{1,3}(?:fps|bit)(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])(?:480|576|720|1080|2160|4320)[pi]?(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])(?:4k|8k|uhd|hdr10\+?|hdr|dv|dovi|sdr|hlg|web[\s._\-]*dl|bluray|remux)(?![A-Za-z0-9])"
    r")",
    re.I,
)
_RE_INITIALS_EP = re.compile(r"^\s*([A-Za-z](?:[\s._\-]?[A-Za-z]){1,15})[\s._\-]+(?:[Ee][Pp]?)?0*(\d{1,4})(?=$|[\s._\-\[\]()（）【】])")
_RE_BARE_DIGIT_EP = re.compile(
    r"^\s*(?:[\[【(\-–—]\s*)?0*(\d{1,4})(?:\s*[\]】)])?(?:\s*[（(][1-9][)）])?\s*$"
)
_RE_DIR_SEASON_HINT = re.compile(r"(?:season[\s._\-]*0*(\d{1,2})|(?<![A-Za-z0-9])s0*(\d{1,2})(?![A-Za-z0-9])|第\s*(\d{1,2})\s*季)", re.I)


@dataclass(frozen=True, slots=True)
class WashSlotKey:
    """8 维版本槽位键（WASH-INV-1）：8 维全等且非 S00 特辑保护才允许判重/洗版替旧。"""

    work_id: str
    media_type: str
    season: int | None
    ep_span: str
    edition: str
    part: str
    content_variant: str
    hdr_bucket: str

    @property
    def is_special_protected(self) -> bool:
        return self.season == 0

    @property
    def ep_key(self) -> str:
        if self.media_type == "movie":
            return "movie"
        if self.season is not None and self.ep_span:
            return f"s{int(self.season):02d}e{self.ep_span}"
        return ""


def read_allow_hdr_variants_coexist(db: Session | None) -> bool:
    """[P1-6] 读取真实配置 `SystemConfig('monitor_organize')['advanced_naming']['allow_hdr_variants_coexist']`。"""
    if db is None:
        return False
    try:
        from app.services.system_settings import get_naming_center_advanced_config

        cfg = get_naming_center_advanced_config(db)
        return bool(cfg.get("allow_hdr_variants_coexist", False))
    except Exception as exc:
        logger.debug("read_allow_hdr_variants_coexist fallback False: %s", exc)
        return False


def _normalize_hdr_bucket(hdr: str, *, allow_hdr_variants_coexist: bool) -> str:
    if not allow_hdr_variants_coexist:
        return ""
    low = str(hdr or "").strip().lower()
    if not low:
        return "sdr"
    if "dv" in low:
        return "dv"
    if "hdr" in low or "hlg" in low:
        return "hdr"
    if "sdr" in low:
        return "sdr"
    return low


def _normalize_edition_dim(ir: Any) -> str:
    raw = str(getattr(ir, "edition", "") or getattr(ir, "edit_version", "") or "").strip().lower()
    if not raw:
        return ""
    return re.sub(r"[\s._\-]+", "", raw)


def _normalize_content_variant_dim(ir: Any) -> str:
    cv = str(getattr(ir, "content_variant", "") or "").strip().lower()
    vt = str(getattr(ir, "variety_tag", "") or "").strip().lower()
    part = str(getattr(ir, "part", "") or "").strip().lower()
    tokens = [t for t in re.split(r"[.\s]+", f"{cv}.{vt}") if t and t != part]
    if not tokens:
        raw_name = str(getattr(ir, "raw_name", "") or "").lower()
        if "幕后" in raw_name or "behind" in raw_name:
            return "behind_scenes"
        if bool(getattr(ir, "is_extra", False)):
            return "extra"
        return "main"
    return ".".join(dict.fromkeys(tokens))


def _format_ep_span(ep_start: int | None, ep_end: int | None) -> str:
    if ep_start is None:
        return ""
    if ep_end is not None and ep_end > ep_start:
        return f"{int(ep_start):02d}-{int(ep_end):02d}"
    return f"{int(ep_start):02d}"


def _extract_season_from_ctx(parent_dir: str, default_season: int | None) -> int | None:
    m = _RE_DIR_SEASON_HINT.search(str(parent_dir or ""))
    if m:
        g = m.group(1) or m.group(2) or m.group(3)
        if g and g.isdigit():
            return int(g)
    try:
        return None if default_season is None else max(0, int(default_season))
    except (TypeError, ValueError):
        return 1


def apply_global_ep_offset_to_slot(
    file_name: str,
    parent_dir: str,
    season: int | None,
    ep: int | None,
    *,
    global_words: Any = None,
) -> tuple[int | None, int | None]:
    """追剧侧复用 MPv2 `ep_offset` 集偏移词（支持 `前定位词 <> 后定位词 >> EP+偏移`、条件偏移与固定 `episode_offset`）。"""
    if not global_words:
        return season, ep
    from app.services.monitor_organize.identify_words import (
        apply_global_identify_words,
        apply_pending_mpv2_offset_words,
    )

    outcome = apply_global_identify_words(
        file_name=str(file_name or ""),
        parent_dir=str(parent_dir or ""),
        rules=global_words,
    )
    eff_season = season
    eff_ep = ep
    if outcome.episode_override is not None:
        eff_ep = int(outcome.episode_override)
    else:
        pend_ep, pend_sn = apply_pending_mpv2_offset_words(outcome, current_ep=eff_ep)
        if pend_ep is not None:
            eff_ep = int(pend_ep)
        if pend_sn is not None:
            eff_season = int(pend_sn)
    if outcome.bound_season is not None:
        eff_season = int(outcome.bound_season)
    if outcome.episode_offset and eff_ep is not None and outcome.episode_override is None:
        cand = int(eff_ep) + int(outcome.episode_offset)
        if cand > 0:
            eff_ep = cand
    return eff_season, eff_ep


def resolve_unified_episode_slot(
    origin_name: str,
    *,
    planned_target_name: str = "",
    parent_dir: str = "",
    full_path: str = "",
    dir_summary: Any = None,
    task_tmdb_title: str = "",
    media_type: str = "",
    default_season: int = 1,
    work_id: str = "",
    allow_hdr_variants_coexist: bool = False,
    global_words: Any = None,
) -> WashSlotKey:
    """跨源异命名统一槽位解析（闭合 [P1-5] & WASH-INV-1/2）。"""
    eff_parent = str(parent_dir or "").strip()
    if not eff_parent and full_path and "/" in str(full_path).replace("\\", "/"):
        eff_parent = posixpath.dirname(str(full_path).replace("\\", "/"))
    mt_raw = str(media_type or "").strip().lower()
    path_mt = media_type_from_path(full_path, eff_parent)
    eff_mt = "movie" if (mt_raw == "movie" or path_mt == "movie") else (mt_raw if mt_raw in ("movie", "tv") else "")

    ir_orig = parse_media_path(origin_name, parent_dir=eff_parent, treat_as_path=False)
    ir_target = parse_media_path(planned_target_name, parent_dir=eff_parent, treat_as_path=False) if planned_target_name else None

    edition = _normalize_edition_dim(ir_orig) or (_normalize_edition_dim(ir_target) if ir_target else "")
    part = str(ir_orig.part or (ir_target.part if ir_target else "") or "").strip().lower()
    content_variant = _normalize_content_variant_dim(ir_orig)
    if content_variant == "main" and ir_target is not None:
        content_variant = _normalize_content_variant_dim(ir_target)
    hdr_val = ir_orig.hdr or (ir_target.hdr if ir_target else "")
    hdr_bucket = _normalize_hdr_bucket(hdr_val, allow_hdr_variants_coexist=allow_hdr_variants_coexist)
    norm_work = str(work_id or "").strip() or normalize_title_key(task_tmdb_title or ir_orig.clean_title or (ir_target.clean_title if ir_target else ""))

    # [P1-5] 电影类型或电影分类根硬短路：绝不走拼音首字母或纯数字集号推导
    if eff_mt == "movie":
        return WashSlotKey(norm_work, "movie", None, "", edition, part, content_variant, hdr_bucket)

    season = ir_orig.season
    ep_start = ir_orig.ep_start
    ep_end = ir_orig.ep_end
    if ep_start is None and ir_orig.is_extra:
        m_extra_se = re.search(r"(?<![A-Za-z0-9])[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,4})(?!\d)", str(origin_name or ""))
        if m_extra_se:
            season = int(m_extra_se.group(1))
            ep_start = int(m_extra_se.group(2))
    is_orig_multi = bool(ep_end is not None and ep_start is not None and ep_end > ep_start)

    # 1. 重命名结果反哺（源非多集范围包时，复用已算出的标准 SxxExx）
    if not is_orig_multi and ir_target is not None and ir_target.ep_start is not None:
        if ep_start is None or (season is None and ir_target.season is not None):
            ep_start = ir_target.ep_start
            ep_end = ir_target.ep_end
            season = ir_target.season if ir_target.season is not None else season

    # 2. 换源异命名回退：前置剥离版号/声道/编码/fps/bit，仅精确匹配任务拼音首字母或已确认剧集子目录纯数字
    if ep_start is None and not ir_orig.is_special and not ir_orig.is_extra:
        stem = strip_known_media_ext(posixpath.basename(str(origin_name or "").replace("\\", "/")))
        cleaned_stem = _RE_PRE_STRIP_NOISE.sub(" ", stem)
        cleaned_stem = re.sub(r"\s+", " ", cleaned_stem).strip(" ._-")

        task_initials = extract_cjk_initials(task_tmdb_title).lower() if task_tmdb_title else ""
        if len(task_initials) >= 2 and task_initials not in _COMMON_2LETTER_STOPWORDS:
            m_init = _RE_INITIALS_EP.match(cleaned_stem)
            if m_init:
                prefix_letters = re.sub(r"[\s._\-]+", "", m_init.group(1)).lower()
                ev = int(m_init.group(2))
                if prefix_letters == task_initials and 1 <= ev <= 999 and ev not in _RES_AND_YEAR_GUARD and not (1900 <= ev <= 2100):
                    ep_start = ev
                    season = _extract_season_from_ctx(eff_parent, default_season)

        if (
            ep_start is None
            and (eff_parent or dir_summary is not None or eff_mt == "tv")
            and not re.match(r"^\s*(?:[HhXx]\.?26[45]|AV1|HEVC|AVC)[\s._\-]+\d+", stem, re.I)
        ):
            m_bare = _RE_BARE_DIGIT_EP.match(cleaned_stem)
            if m_bare:
                ev = int(m_bare.group(1))
                if 1 <= ev <= 999 and ev not in _RES_AND_YEAR_GUARD and not (1900 <= ev <= 2100):
                    ep_start = ev
                    season = _extract_season_from_ctx(eff_parent, default_season)
            elif task_tmdb_title and _extract_season_from_ctx(eff_parent, None) is not None:
                # 季目录上下文兜底：`雁回时.08.1080p.mp4`（任务剧名 + 2-3位纯数字集号，绝不误拆电影）
                m_title_ep = re.match(r"^(.+?)[\s._\-]+0*(\d{2,3})$", cleaned_stem)
                if m_title_ep and normalize_title_key(m_title_ep.group(1)) == normalize_title_key(task_tmdb_title):
                    ev = int(m_title_ep.group(2))
                    if 1 <= ev <= 999 and ev not in _RES_AND_YEAR_GUARD and not (1900 <= ev <= 2100):
                        ep_start = ev
                        season = _extract_season_from_ctx(eff_parent, default_season)

    if ir_orig.is_special:
        season = 0
    elif ep_start is not None and season is None:
        season = _extract_season_from_ctx(eff_parent, default_season)

    if global_words and not ir_orig.is_special:
        new_season, new_ep = apply_global_ep_offset_to_slot(
            origin_name,
            eff_parent,
            season,
            ep_start,
            global_words=global_words,
        )
        if ep_end is not None and ep_start is not None and new_ep is not None and new_ep != ep_start:
            ep_end = ep_end + (new_ep - ep_start)
        season, ep_start = new_season, new_ep

    final_mt = eff_mt or ("tv" if (ep_start is not None or season is not None or ir_orig.is_special) else (ir_orig.media_type_hint or "movie"))
    return WashSlotKey(
        work_id=norm_work,
        media_type=final_mt,
        season=season,
        ep_span=_format_ep_span(ep_start, ep_end),
        edition=edition,
        part=part,
        content_variant=content_variant,
        hdr_bucket=hdr_bucket,
    )


def slots_can_wash(a: WashSlotKey, b: WashSlotKey) -> bool:
    """判定两个文件是否属于同一可洗版/判重版本槽位（严保 S00/导剪/分盘/衍生版/多集包，WASH-INV-1）。"""
    if a.is_special_protected or b.is_special_protected:
        return False
    if a != b:
        return False
    if a.media_type == "tv" and not a.ep_span:
        return False
    return True


def classify_upgrade_strm_relation(old_full_path: str | None, new_full_path: str | None) -> str:
    """三态判定洗版新旧路径与本地 .strm 的映射关系：`exact_same_path` / `same_strm_stem` / `diff_strm_stem`。"""
    old_p = "/" + str(old_full_path or "").strip().replace("\\", "/").strip("/")
    new_p = "/" + str(new_full_path or "").strip().replace("\\", "/").strip("/")
    if old_p == "/" or new_p == "/":
        return "diff_strm_stem"
    if old_p.lower() == new_p.lower():
        return "exact_same_path"
    old_dir, old_base = posixpath.split(old_p)
    new_dir, new_base = posixpath.split(new_p)
    old_stem, old_ext = posixpath.splitext(old_base)
    new_stem, new_ext = posixpath.splitext(new_base)
    if (
        old_dir.lower() == new_dir.lower()
        and old_stem.lower() == new_stem.lower()
        and old_ext.lower() in VIDEO_EXTS
        and new_ext.lower() in VIDEO_EXTS
    ):
        return "same_strm_stem"
    return "diff_strm_stem"


def _unlink_stale_mediainfo_sidecar(db: Session, *, account: DriveAccount, media_full_path: str) -> bool:
    """[P0-6] 严格复用 dl302_strm 路径截断算法（>240B 对齐 INV-26，绝不调 src.get()）精准删除旧 *-mediainfo.json。"""
    from app.services import dl302_strm as strm

    config = strm.load_effective_strm_config(db)
    root_dir = str(config.get("strm_root_dir") or "").strip()
    if not root_dir:
        return False
    sources = strm.list_account_strm_sources(config, account, include_staging=False)
    if not sources:
        return False
    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    output_subdir = strm.extract_dl302_strm_output_subdir(account)
    account_dir = strm._sanitize_path_segment(str(account.name or "").strip() or f"account-{account.id}")
    root = Path(root_dir).resolve()
    norm_full = strm._normalize_relative_media_path(media_full_path)

    for src in sources:
        rel_media = strm._to_relative_media_path(norm_full, src.scan_base_path)
        out_rel = strm._normalize_strm_output_relative_path(rel_media)
        if not rel_media or not out_rel:
            continue
        strm_rel = strm._media_path_to_strm_relative_path(out_rel)
        scoped_rel = strm._join_relative_output(output_subdir, strm_rel) if output_subdir else strm_rel
        output_key = scoped_rel if layout == "flat" else strm._join_relative_output(account_dir, scoped_rel)
        clean_parts = [p for p in PurePosixPath(str(output_key).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        if not clean_parts:
            continue
        safe_parts = strm._safe_strm_path_parts(clean_parts)
        strm_file = (root / Path(*safe_parts)).resolve()
        if not is_path_within(strm_file, root, strict_child=True):
            continue
        mi_file = strm_file.with_name(f"{strm_file.stem}-mediainfo.json")
        if not mi_file.is_symlink() and mi_file.is_file() and is_path_within(mi_file.resolve(), root, strict_child=True):
            try:
                mi_file.unlink()
                return True
            except OSError as exc:
                logger.debug("unlink stale mediainfo.json skipped path=%s err=%s", mi_file, exc)
    return False


def _upsert_lsdir_cache_file_row(
    db: Session,
    *,
    account_id: int,
    drive_type: str = "",
    full_path: str,
    fid: str,
    size: int = 0,
    updated_at_remote=None,
) -> None:
    from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid, _parse_remote_datetime
    norm = "/" + str(full_path or "").strip().replace("\\", "/").strip("/")
    if norm == "/" or not account_id:
        return
    fname = posixpath.basename(norm)
    path_mode = drive_type in ("openlist", "baidu") or str(fid).startswith(("/", "olp:"))
    stored = compact_lsdir_cache_fid(norm if path_mode else fid or norm, drive_type)
    parent = compact_lsdir_cache_fid(posixpath.dirname(norm), drive_type) if path_mode else None
    remote = _parse_remote_datetime(updated_at_remote)
    existing = db.scalars(
        select(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.full_path == norm,
        )
    ).first()
    if existing is not None:
        if fid:
            existing.fid = stored
        if remote is not None:
            existing.updated_at_remote = remote
        if parent:
            existing.parent_fid = parent
        existing.name = fname[:512]
        if drive_type:
            existing.drive_type = str(drive_type)[:64]
        existing.is_dir = False
        if size > 0:
            existing.size = int(size)
    else:
        db.add(
            DriveAccountLsdirCache(
                account_id=int(account_id),
                drive_type=str(drive_type or "")[:64] or None,
                full_path=norm, parent_fid=parent, updated_at_remote=remote,
                fid=stored,
                name=fname[:512],
                is_dir=False,
                size=max(0, int(size or 0)),
            )
        )
    db.flush()


def _evict_both_playback_caches(drive_type: str, old_full_path: str, new_full_path: str) -> None:
    from app.core.playback_contract import DL2_DRIVE_SPECS
    from app.services import playback_sync

    low = str(drive_type or "").strip().lower()
    dl2_key = low
    if low not in DL2_DRIVE_SPECS:
        for k, spec in DL2_DRIVE_SPECS.items():
            if str(getattr(spec, "drive_type", "") or "").strip().lower() == low:
                dl2_key = str(k)
                break
    if not dl2_key:
        return
    for raw_p in dict.fromkeys((old_full_path, new_full_path)):
        clean = str(raw_p or "").strip().lstrip("/")
        if clean:
            try:
                playback_sync.evict_playback_path_cache(drive_key=dl2_key, clean_path=clean)
            except Exception as exc:
                logger.debug("cross_format_wash evict playback cache skipped path=%s err=%s", clean, exc)


def _wash_rebuild_request(account_id, norm_new, trigger):
    from app.services.post_ingest_pipeline import PostIngestRequest
    return PostIngestRequest(
        account_id=account_id, storage_kind="cloud", changed_paths=[norm_new],
        trigger=trigger, want_strm=True, want_media_refresh=True,
    )


def sync_strm_after_cross_format_wash(
    db: Session,
    *,
    account: DriveAccount,
    old_full_path: str,
    old_fid: str,
    new_full_path: str,
    new_fid: str,
    new_size: int = 0,
    updated_at_remote=None,
    trigger: str = "cross_format_wash",
) -> dict[str, Any]:
    """[P0-6] 跨格式/异名洗版 `.strm` 双模严格顺序同步（同 Stem 原地保进度、异 Stem 先清缓存再删旧）。"""
    from app.services.dl302_strm_parts.delete_sync import apply_instant_cloud_delete_strm_sync
    from app.services.dl302_strm_parts.incremental_ops import IncrementalStrmOp, apply_incremental_strm_ops

    relation = classify_upgrade_strm_relation(old_full_path, new_full_path)
    acc_id = int(account.id)
    drive_type = str(account.drive_type or "")
    norm_old = "/" + str(old_full_path or "").strip().replace("\\", "/").strip("/")
    norm_new = "/" + str(new_full_path or "").strip().replace("\\", "/").strip("/")

    if relation in ("same_strm_stem", "exact_same_path"):
        # 模式 A：同 Stem（如 .mp4 → .mkv）——严禁调 delete_sync！更新 lsdir_cache → upsert 原地重写 .strm → unlink 旧 mediainfo → 双驱逐 302
        if norm_old != "/" and norm_old.lower() != norm_new.lower():
            db.execute(
                sa_delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == acc_id,
                    DriveAccountLsdirCache.full_path == norm_old,
                )
            )
        _upsert_lsdir_cache_file_row(db, account_id=acc_id, drive_type=drive_type, full_path=norm_new, fid=new_fid, size=new_size,
                                  updated_at_remote=updated_at_remote)
        upsert_res = apply_incremental_strm_ops(
            db,
            account=account,
            ops=[IncrementalStrmOp(op="upsert", full_path=norm_new, fid=str(new_fid or ""), file_size=int(new_size or 0))],
            allow_delete=False,
            trigger=trigger,
        )
        mi_deleted = _unlink_stale_mediainfo_sidecar(db, account=account, media_full_path=norm_new)
        _evict_both_playback_caches(drive_type, norm_old, norm_new)
        if bool(upsert_res.get("needs_full_rebuild")) and os.getenv("XXM_TESTING") != "1" and not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from app.services.post_ingest_pipeline import post_ingest_pipeline
                post_ingest_pipeline.enqueue(_wash_rebuild_request(acc_id, norm_new, trigger))
            except Exception as exc:
                logger.debug("cross_format_wash auto mode strm rebuild enqueue skipped: %s", exc)
        return {
            "relation": relation,
            "preserved_strm": True,
            "mediainfo_removed": mi_deleted,
            "upsert_res": upsert_res,
            "needs_full_rebuild": bool(upsert_res.get("needs_full_rebuild")),
        }

    # 模式 B：异 Stem（如 .1080p.mp4 → .2160p.mkv）——顺序铁律：upsert 新 .strm → 先删 lsdir_cache 旧行 → delete_sync → 驱逐 302
    _upsert_lsdir_cache_file_row(db, account_id=acc_id, drive_type=drive_type, full_path=norm_new, fid=new_fid, size=new_size,
                                  updated_at_remote=updated_at_remote)
    upsert_res = apply_incremental_strm_ops(
        db,
        account=account,
        ops=[IncrementalStrmOp(op="upsert", full_path=norm_new, fid=str(new_fid or ""), file_size=int(new_size or 0))],
        allow_delete=False,
        trigger=trigger,
    )
    if norm_old != "/":
        db.execute(
            sa_delete(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.full_path == norm_old,
            )
        )
        db.flush()
    del_res = apply_instant_cloud_delete_strm_sync(
        db,
        account=account,
        deleted_items=[{"fid": str(old_fid or ""), "path": norm_old, "is_dir": False}],
        trigger=trigger,
    )
    mi_deleted = _unlink_stale_mediainfo_sidecar(db, account=account, media_full_path=norm_old)
    _evict_both_playback_caches(drive_type, norm_old, norm_new)
    return {
        "relation": relation,
        "preserved_strm": False,
        "mediainfo_removed": mi_deleted,
        "upsert_res": upsert_res,
        "delete_res": del_res,
        "needs_full_rebuild": bool(upsert_res.get("needs_full_rebuild") or del_res.get("needs_full_rebuild")),
    }


def is_sample_filename(name: str | None) -> bool:
    """[P0-5] 识别样片/预告片/试看片段，严禁用来洗版覆盖正片。"""
    base = posixpath.basename(str(name or "").strip())
    if not base:
        return False
    return bool(re.search(r"(?:(?<![A-Za-z0-9])(?:sample|trailer)(?![A-Za-z0-9])|样片|试看片段|预告片)", base, re.I))


def lookup_existing_metas_unified(
    existing_detailed: dict[str, list[Any]] | None,
    *,
    origin_name: str,
    target_name: str = "",
    parent_dir: str = "",
    full_path: str = "",
    task_tmdb_title: str = "",
    media_type: str = "",
    allow_hdr_variants_coexist: bool = False,
    global_words: Any = None,
) -> list[Any]:
    """融合 origin_name / target_name / 统一槽位键查找库内详细集数元数据（防换源命名突变漏查洗版目标）。"""
    if not existing_detailed or not is_video_filename(origin_name):
        return []
    from app.services.drama_quality_policy import derive_episode_key

    eff_mt = str(media_type or "tv").strip().lower() or "tv"
    keys_to_try: list[str] = []
    for cand in (origin_name, target_name):
        if cand:
            ek = derive_episode_key(cand, media_type=eff_mt, taskname=task_tmdb_title)
            if ek and ek not in keys_to_try:
                keys_to_try.append(ek)
    slot = resolve_unified_episode_slot(
        origin_name,
        planned_target_name=target_name,
        parent_dir=parent_dir,
        full_path=full_path,
        task_tmdb_title=task_tmdb_title,
        media_type=eff_mt,
        allow_hdr_variants_coexist=allow_hdr_variants_coexist,
        global_words=global_words,
    )
    if slot.ep_key and slot.ep_key not in keys_to_try:
        keys_to_try.append(slot.ep_key)
    for k in keys_to_try:
        hits = existing_detailed.get(k)
        if hits:
            # 过滤版本槽位保护（不把导剪/CD2/Plus/S00 当成当前版本旧目标）
            matched = []
            for m in hits:
                m_slot = resolve_unified_episode_slot(
                    str(getattr(m, "file_name", "") or ""),
                    parent_dir=posixpath.dirname(str(getattr(m, "full_path", "") or "")),
                    full_path=str(getattr(m, "full_path", "") or ""),
                    task_tmdb_title=task_tmdb_title,
                    media_type=eff_mt,
                    work_id=slot.work_id,
                    allow_hdr_variants_coexist=allow_hdr_variants_coexist,
                )
                if slots_can_wash(slot, m_slot):
                    matched.append(m)
            if matched:
                return matched
    return []


def find_dest_slot_collision(
    origin_name: str,
    planned_target_name: str,
    *,
    dest_file_list: list[Any],
    parent_dir: str = "",
    full_path: str = "",
    task_tmdb_title: str = "",
    media_type: str = "",
    allow_hdr_variants_coexist: bool = False,
    global_words: Any = None,
) -> tuple[dict[str, Any] | None, WashSlotKey]:
    """实时目标目录 `dest_file_list` 异名/跨格式槽位碰撞检测（WASH-INV-1 & WASH-INV-2）。"""
    in_slot = resolve_unified_episode_slot(
        origin_name,
        planned_target_name=planned_target_name,
        parent_dir=parent_dir,
        full_path=full_path,
        task_tmdb_title=task_tmdb_title,
        media_type=media_type,
        allow_hdr_variants_coexist=allow_hdr_variants_coexist,
        global_words=global_words,
    )
    if in_slot.is_special_protected or (in_slot.media_type == "tv" and not in_slot.ep_span):
        return None, in_slot
    for raw in dest_file_list or ():
        if isinstance(raw, str):
            dname, ddict = raw, {"file_name": raw}
        elif isinstance(raw, dict):
            if raw.get("dir") or raw.get("is_dir"):
                continue
            dname = str(raw.get("file_name") or raw.get("server_filename") or raw.get("name") or "").strip()
            ddict = raw
        else:
            continue
        if not dname or not is_video_filename(dname):
            continue
        ex_slot = resolve_unified_episode_slot(
            dname,
            planned_target_name=dname,
            parent_dir=parent_dir,
            task_tmdb_title=task_tmdb_title,
            media_type=in_slot.media_type,
            work_id=in_slot.work_id,
            allow_hdr_variants_coexist=allow_hdr_variants_coexist,
        )
        if slots_can_wash(in_slot, ex_slot):
            return ddict, in_slot
    return None, in_slot


__all__ = [
    "WashSlotKey",
    "apply_global_ep_offset_to_slot",
    "classify_upgrade_strm_relation",
    "find_dest_slot_collision",
    "is_sample_filename",
    "lookup_existing_metas_unified",
    "read_allow_hdr_variants_coexist",
    "resolve_unified_episode_slot",
    "slots_can_wash",
    "sync_strm_after_cross_format_wash",
]
