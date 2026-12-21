"""跨平台 STRM 一键改写（保留本地 NFO/海报/字幕）与只读本地元数据导入引擎。

双模式零迁移设计：
1. 模式 1（rewrite_strm）：原地将其他 302/STRM 平台（CloudMediaSync / P115StrmHelper /
   OpenList / CloudDrive2 / Symedia 等）生成的存量 `.strm` 首行改写为本系统标准 302 播放地址：
   - 4 级零网盘 API 匹配（ID/PickCode 直连 → 自动路径前缀对齐 → URL 路径提取 → 唯一父目录+文件名兜底）；
   - 绝对零删除（不删任何 .nfo / 图片 / 字幕 / 未匹配或歧义 .strm）；
   - 改写前自动 ZIP 备份待改 `.strm`，支持一键原子回滚（防 ZIP Slip）。
2. 模式 2（import_metadata）：从旧平台目录（支持只读挂载如 `/media/115`）一键导入现成本地元数据
   （.nfo / 海报剧照 / 外挂字幕 / -mediainfo.json）到目标 STRM 目录：
   - 源目录严格只读零改动，绝不复制旧 `.strm` 或视频文件；
   - 自动探测源→目标目录层级偏移，默认仅迁移目标已有对应 `.strm` 的作品目录；
   - 同卷优先硬链接（0 额外空间），跨卷差量原子复制，默认跳过已存在文件，支持实时进度与安全暂停。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import threading
import time
from typing import Any, Callable, Iterable, Iterator
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import zipfile

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import get_allowed_local_roots, is_path_within, validate_strm_root_path
from app.core.settings import settings
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.background_jobs import JobContext, background_job_manager

logger = logging.getLogger(__name__)

_BACKUP_NAME_RE = re.compile(r"^strm-platform-migrate-\d{8}-\d{6}(?:-[a-f0-9]{4})?\.zip$")

_BACKUP_META_MEMBER = "_migrate_meta.json"

_BATCH_SIZE = 5000

_MAX_BROWSE_CHILDREN = 500

_MAX_RETAINED_JOBS = 12

_MAX_RETAINED_PREVIEW_JOBS = 8

_SAMPLE_ALIGN_LIMIT = 300

_ALIGN_META_SAMPLE_LIMIT = 1200

_MAX_PREVIEW_SAMPLES = 15

_MAX_UNMATCHED_SAMPLES = 20

_MAX_UNMATCHED_PREFIXES = 8

_METADATA_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tbn"})

_METADATA_SUBTITLE_EXTS = frozenset({".ass", ".ssa", ".srt", ".vtt", ".sub", ".idx", ".sup", ".lrc"})

_METADATA_COMPANION_SUBDIRS = frozenset(
    {
        "extrafanart",
        "extrathumbs",
        "metadata",
        ".actors",
        "actors",
        "backdrops",
        "trailers",
        "theme-music",
        "trickplay",
    }
)

from app.services.media_parser.types import VIDEO_EXTS_WITH_CAS as _CANONICAL_VIDEO_EXTS_WITH_CAS

_SKIP_DIR_NAMES = frozenset({".trash", "@eaDir", "#recycle"})

_VIDEO_SKIP_EXTS = _CANONICAL_VIDEO_EXTS_WITH_CAS | frozenset({".strm"})

_PICKCODE_QUERY_KEYS = ("pickcode", "pick_code", "pc", "pickCode")

_FID_QUERY_KEYS = ("fid", "file_id", "fileId")

_MIGRATE_JOBS_LOCK = threading.Lock()

_MIGRATE_JOBS: dict[str, dict[str, Any]] = {}

_MIGRATE_CANCEL_EVENTS: dict[str, threading.Event] = {}

_PREVIEW_JOBS_LOCK = threading.Lock()

_PREVIEW_JOBS: dict[str, dict[str, Any]] = {}

_PREVIEW_CANCEL_EVENTS: dict[str, threading.Event] = {}

class _PreviewCancelledError(Exception):
    """预演任务在用户主动取消或被新预演替代时抛出的内部中断信号。"""

def _norm_dir_key(rel_posix: str) -> str:
    """将相对目录/文件名统一做 Unicode NFC 规范化并转小写（消除 macOS/Linux NFD/NFC 差异）。"""
    return unicodedata.normalize("NFC", str(rel_posix or "").replace("\\", "/").strip("/")).lower()

def _validate_safe_mapped_rel(mapped_rel: str) -> bool:
    """零系统调用校验映射后的相对路径是否安全（禁止绝对路径、..、空字节、盘符前缀）。"""
    raw = str(mapped_rel or "")
    if not raw or "\x00" in raw or "\\" in raw or raw.startswith("/"):
        return False
    parts = raw.split("/")
    for idx, seg in enumerate(parts):
        if not seg or seg in {".", ".."}:
            return False
        if idx == 0 and ":" in seg:
            return False
    return True

def _resolve_rel_to_strm_root(target_path: Path, eff_strm_root: Path) -> str | None:
    """判断 target_path 是否位于 eff_strm_root 内：相等返回 ''，子目录返回相对 POSIX 前缀，外部返回 None。"""
    t_res = target_path.resolve()
    r_res = eff_strm_root.resolve()
    if t_res == r_res:
        return ""
    if is_path_within(t_res, r_res, strict_child=True):
        return t_res.relative_to(r_res).as_posix().strip("/")
    return None

def _join_root_rel(rel_prefix: str, rel_path: str) -> str:
    clean = str(rel_path or "").replace("\\", "/").strip("/")
    if not rel_prefix:
        return clean
    return f"{rel_prefix}/{clean}" if clean else rel_prefix

def _facade():
    from app.services import dl302_strm

    return dl302_strm

from app.core.path_utils import ensure_world_readable_dir, ensure_world_readable_file


def _now_utc_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def _atomic_write_text(path: Path, text: str) -> None:
    ensure_world_readable_dir(path.parent)
    tmp = path.with_name(f".migtmp.{uuid.uuid4().hex[:12]}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            ensure_world_readable_file(fh.fileno())
            fh.write(text)
        os.replace(tmp, path)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError as cleanup_exc:
            logger.debug("cleanup migrate atomic tmp failed path=%s err=%s", tmp, cleanup_exc)
        raise

def _atomic_write_bytes(path: Path, raw: bytes) -> None:
    ensure_world_readable_dir(path.parent)
    tmp = path.with_name(f".migtmp.{uuid.uuid4().hex[:12]}")
    try:
        tmp.write_bytes(raw)
        ensure_world_readable_file(tmp)
        os.replace(tmp, path)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError as cleanup_exc:
            logger.debug("cleanup migrate atomic bytes tmp failed path=%s err=%s", tmp, cleanup_exc)
        raise

def _atomic_copy_file(src: Path, dst: Path) -> None:
    ensure_world_readable_dir(dst.parent)
    tmp = dst.with_name(f".migtmp.{uuid.uuid4().hex[:12]}")
    try:
        shutil.copy2(src, tmp)
        ensure_world_readable_file(tmp)
        os.replace(tmp, dst)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError as cleanup_exc:
            logger.debug("cleanup copy tmp failed path=%s err=%s", tmp, cleanup_exc)
        raise

def _check_dir_writable(path: Path) -> bool:
    if not path.exists() or not path.is_dir():
        return False
    probe = path / f".cloudautostrm_wprobe_{os.getpid()}_{threading.get_ident()}"
    try:
        probe.write_text("ok", encoding="utf-8")  # media-fs-perm: allowed-private-data
        probe.unlink()
        return True
    except OSError as exc:
        logger.debug("directory write probe readonly path=%s err=%s", path, exc)
        return False

def _check_dir_writable_readonly(path: Path) -> bool:
    """M-21: GET /browse-dirs 零副作用只读可写性判断，避免列目录时创建/删除探测文件触发 SMB/inotify 风暴。"""
    try:
        if not path.exists() or not path.is_dir():
            return False
        return bool(os.access(str(path), os.W_OK | os.X_OK))
    except OSError as exc:
        logger.debug("readonly dir writable check skipped path=%s err=%s", path, exc)
        return False

def _validate_allowed_dir(raw_path: str | None, *, field_name: str, must_exist: bool = True) -> Path:
    text = str(raw_path or "").strip()
    if not text:
        raise bad_request("STRM_MIGRATE_DIR_INVALID", f"{field_name} 不能为空")
    try:
        validate_strm_root_path(text)
    except ValueError as exc:
        raise bad_request("STRM_MIGRATE_DIR_INVALID", f"{field_name} 不合法：{exc}") from exc
    p = Path(text).resolve()
    if must_exist and (not p.exists() or not p.is_dir()):
        raise bad_request("STRM_MIGRATE_DIR_INVALID", f"{field_name} 不存在或不是目录：{text}")
    return p

def _quick_dir_hints(path: Path) -> tuple[bool, bool]:
    """浅层最多扫描 40 项（含一级子目录抽查）给出是否含 .strm / .nfo 的轻量提示。"""
    has_strm = False
    has_nfo = False
    checked = 0
    try:
        with os.scandir(path) as it:
            subdirs: list[Path] = []
            for entry in it:
                if entry.name.startswith("."):
                    continue
                checked += 1
                low = entry.name.lower()
                if entry.is_file(follow_symlinks=False):
                    if low.endswith(".strm"):
                        has_strm = True
                    elif low.endswith(".nfo"):
                        has_nfo = True
                elif entry.is_dir(follow_symlinks=False) and len(subdirs) < 6:
                    subdirs.append(Path(entry.path))
                if (has_strm and has_nfo) or checked >= 40:
                    break
            if not (has_strm and has_nfo):
                for sub in subdirs:
                    sub_checked = 0
                    try:
                        with os.scandir(sub) as sit:
                            for se in sit:
                                sub_checked += 1
                                slow = se.name.lower()
                                if se.is_file(follow_symlinks=False):
                                    if slow.endswith(".strm"):
                                        has_strm = True
                                    elif slow.endswith(".nfo"):
                                        has_nfo = True
                                if (has_strm and has_nfo) or sub_checked >= 20:
                                    break
                    except OSError as exc:
                        logger.debug("quick hint subdir scan skipped sub=%s err=%s", sub, exc)
                    if has_strm and has_nfo:
                        break
    except OSError as exc:
        logger.debug("quick hint scan skipped path=%s err=%s", path, exc)
    return has_strm, has_nfo

def browse_migration_dirs(db: Session | None = None, raw_path: str | None = None) -> dict[str, Any]:
    """只读浏览允许根（/strm、/media、/downloads）内的目录，供前端可视化选择迁移源/目标（短会话读配置后立即释放）。"""
    strm = _facade()
    if db is not None:
        cfg = strm.load_effective_strm_config(db)
    else:
        with SessionLocal() as short_db:
            cfg = strm.load_effective_strm_config(short_db)
    strm_root = Path(str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm").resolve()

    allowed_roots: list[Path] = []
    seen_roots: set[Path] = set()
    for cand in [strm_root, Path("/strm").resolve(), *get_allowed_local_roots()]:
        try:
            r = cand.resolve()
        except OSError as exc:
            logger.debug("resolve allowed root skipped cand=%s err=%s", cand, exc)
            continue
        if r not in seen_roots:
            seen_roots.add(r)
            allowed_roots.append(r)

    if not str(raw_path or "").strip():
        entries = []
        for root in allowed_roots:
            if not root.exists() or not root.is_dir():
                continue
            has_strm, has_nfo = _quick_dir_hints(root)
            entries.append(
                {
                    "path": root.as_posix(),
                    "name": root.name or root.as_posix(),
                    "writable": _check_dir_writable_readonly(root),
                    "has_strm_hint": has_strm,
                    "has_nfo_hint": has_nfo,
                    "is_strm_root": root == strm_root,
                }
            )
        return {
            "ok": True,
            "current_path": "",
            "parent_path": "",
            "writable": False,
            "strm_root_dir": strm_root.as_posix(),
            "entries": entries,
        }

    current = _validate_allowed_dir(raw_path, field_name="浏览目录", must_exist=True)
    parent = current.parent
    parent_path = ""
    if parent != current and any(is_path_within(parent, root) for root in allowed_roots):
        parent_path = parent.as_posix()

    entries = []
    try:
        with os.scandir(current) as it:
            child_entries = sorted(
                (e for e in it if not e.name.startswith(".") and e.is_dir(follow_symlinks=False)),
                key=lambda e: e.name.lower(),
            )
        for entry in child_entries[:_MAX_BROWSE_CHILDREN]:
            child_path = Path(entry.path).resolve()
            if not is_path_within(child_path, current, strict_child=True):
                continue
            has_strm, has_nfo = _quick_dir_hints(child_path)
            entries.append(
                {
                    "path": child_path.as_posix(),
                    "name": entry.name,
                    "writable": _check_dir_writable_readonly(child_path),
                    "has_strm_hint": has_strm,
                    "has_nfo_hint": has_nfo,
                    "is_strm_root": child_path == strm_root,
                }
            )
    except OSError as exc:
        raise bad_request("STRM_MIGRATE_DIR_INVALID", f"读取目录失败：{exc}") from exc

    return {
        "ok": True,
        "current_path": current.as_posix(),
        "parent_path": parent_path,
        "writable": _check_dir_writable_readonly(current),
        "strm_root_dir": strm_root.as_posix(),
        "entries": entries,
    }

def classify_strm_source_url(first_line: str, configured_prefix: str = "") -> str:
    text = str(first_line or "").strip()
    if not text:
        return "invalid"
    low = text.lower()
    cfg_p = str(configured_prefix or "").strip().rstrip("/").lower()
    if (cfg_p and low.startswith(cfg_p + "/dl")) or "/dl2/" in low or "/dl/auto/" in low:
        return "cloudautostrm"
    if "p115strmhelper" in low or ("redirect_url" in low and ("pickcode=" in low or "pick_code=" in low)):
        return "p115strmhelper"
    if "/static/http/" in low or ":19798/" in low:
        return "clouddrive2"
    if "cloudmediasync" in low or "/cms/" in low or ":9527/" in low or "/api/v1/115/" in low:
        return "cloudmediasync"
    if low.startswith(("http://", "https://")):
        parsed = urlsplit(text)
        if parsed.path.startswith("/d/") or ":5244" in low:
            return "openlist_alist"
        return "other_http"
    if text.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", text):
        return "local_path"
    return "invalid"

_SOURCE_PLATFORM_LABELS: dict[str, str] = {
    "cloudautostrm": "本系统（cloudautostrm）",
    "cloudmediasync": "CloudMediaSync (CMS)",
    "p115strmhelper": "P115StrmHelper",
    "openlist_alist": "OpenList / AList",
    "clouddrive2": "CloudDrive2 (CD2)",
    "other_http": "其他 HTTP 302 平台",
    "local_path": "本地/挂载路径",
    "invalid": "空文件或无效格式",
}

def _strip_media_ext(rel_posix: str) -> str:
    clean = str(rel_posix or "").replace("\\", "/").strip("/")
    if not clean:
        return ""
    parent, _, name = clean.rpartition("/")
    stem = Path(name).stem if "." in name else name
    return f"{parent}/{stem}" if parent else stem

def _normalize_prefix_seg(raw: str | None) -> str:
    cleaned = str(raw or "").replace("\\", "/").strip("/")
    return f"{cleaned}/" if cleaned else ""

def _extract_id_hints_from_url(first_line: str) -> tuple[str, str]:
    """从旧 .strm 首行提取 pick_code 与 fid 线索（兼容 P115StrmHelper / CMS / 常见 115 参数）。"""
    text = str(first_line or "").strip()
    if not text or not text.lower().startswith(("http://", "https://")):
        return "", ""
    parsed = urlsplit(text)
    qs = parse_qs(parsed.query, keep_blank_values=False)
    pick_code = ""
    for key in _PICKCODE_QUERY_KEYS:
        vals = qs.get(key)
        if vals and str(vals[0] or "").strip():
            pick_code = str(vals[0]).strip()
            break
    fid = ""
    for key in _FID_QUERY_KEYS:
        vals = qs.get(key)
        if vals and str(vals[0] or "").strip():
            fid = str(vals[0]).strip()
            break
    return pick_code, fid

def _extract_url_tail_candidates(first_line: str) -> list[str]:
    """从 HTTP URL 或本地路径提取解码后的候选无后缀相对路径（兼容 OpenList /d/、CD2 /static/、CMS 等）。"""
    text = str(first_line or "").strip()
    if not text:
        return []
    raw_path = text
    if text.lower().startswith(("http://", "https://")):
        parsed = urlsplit(text)
        raw_path = unquote(parsed.path or "")
        # 二次解码处理 CD2 的 %2F 编码路径
        if "%2f" in raw_path.lower() or "%25" in raw_path.lower():
            raw_path = unquote(raw_path)
    raw_path = raw_path.replace("\\", "/")
    # CD2 常见形态：/static/http/127.0.0.1:19798/False//115/Emby/...
    if "/false/" in raw_path.lower():
        idx = raw_path.lower().find("/false/")
        raw_path = raw_path[idx + len("/false/") :]
    elif "/true/" in raw_path.lower():
        idx = raw_path.lower().find("/true/")
        raw_path = raw_path[idx + len("/true/") :]
    clean = re.sub(r"/{2,}", "/", raw_path).strip("/")
    if not clean:
        return []
    no_ext = _strip_media_ext(clean).lower()
    if not no_ext:
        return []
    parts = [p for p in no_ext.split("/") if p]
    cands: list[str] = []
    # 生成剥离前 0~3 层的尾部候选（如去掉 d/、d/115/、CloudNAS/115/ 等）
    for cut in range(0, min(4, len(parts))):
        sub = "/".join(parts[cut:])
        if sub and sub not in cands:
            cands.append(sub)
    return cands

@dataclass(slots=True)
class _CachedMediaRef:
    account_id: int
    drive_type: str
    account_name: str
    full_path: str
    relative_path: str
    url_path: str
    fid: str
    pick_code: str
    size: int
    parent_lower: str
    stem_lower: str
    rel_no_ext_lower: str
    full_no_ext_lower: str
    account_dir_lower: str
    scan_root_seg_lower: str

class _CacheMatchIndex:
    """基于 DriveAccountLsdirCache 主键游标分页构建的轻量零 API 匹配索引。"""

    def __init__(self) -> None:
        self.total_media_items: int = 0
        self.account_names: list[str] = []
        self.scan_root_segs: list[str] = []
        self.by_pick_code: dict[str, list[_CachedMediaRef]] = {}
        self.by_fid: dict[str, list[_CachedMediaRef]] = {}
        self.by_rel_no_ext: dict[str, list[_CachedMediaRef]] = {}
        self.by_full_no_ext: dict[str, list[_CachedMediaRef]] = {}
        self.by_parent_stem: dict[tuple[str, str], list[_CachedMediaRef]] = {}

    def add(self, ref: _CachedMediaRef) -> None:
        self.total_media_items += 1
        if ref.pick_code and ref.drive_type == "115":
            self.by_pick_code.setdefault(ref.pick_code.lower(), []).append(ref)
        if ref.fid and not ref.fid.startswith("/"):
            self.by_fid.setdefault(f"{ref.account_id}:{ref.fid}", []).append(ref)
            self.by_fid.setdefault(ref.fid, []).append(ref)
        if ref.rel_no_ext_lower:
            self.by_rel_no_ext.setdefault(ref.rel_no_ext_lower, []).append(ref)
        if ref.full_no_ext_lower:
            self.by_full_no_ext.setdefault(ref.full_no_ext_lower, []).append(ref)
        if ref.parent_lower and ref.stem_lower:
            self.by_parent_stem.setdefault((ref.parent_lower, ref.stem_lower), []).append(ref)

def _build_cache_match_index(
    db: Session,
    config: dict[str, Any],
    *,
    account_ids: list[int] | None = None,
    mode: str = "independent",
) -> _CacheMatchIndex:
    strm = _facade()
    idx = _CacheMatchIndex()
    eff_mode = strm._normalize_strm_mode(mode)
    dl2_drives = config.get("dl2_strm_drives")

    stmt = select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(
        DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc()
    )
    if account_ids:
        clean_ids = [int(x) for x in account_ids if int(x) > 0]
        if clean_ids:
            stmt = stmt.where(DriveAccount.id.in_(clean_ids))
    accounts = list(db.execute(stmt).scalars().all())

    for account in accounts:
        drive_type = str(account.drive_type or "").strip().lower()
        account_name = str(account.name or "").strip()
        if eff_mode == "independent" and not strm._drive_route_for(drive_type, dl2_drives=dl2_drives):
            continue
        sources = strm.list_account_strm_sources(config, account, include_staging=False)
        if not sources:
            continue
        account_dir = strm._sanitize_path_segment(account_name or f"account-{int(account.id)}").lower()
        if account_dir and account_dir not in idx.account_names:
            idx.account_names.append(account_dir)

        seen_full_paths: set[str] = set()
        for source in sources:
            scan_base = str(source.scan_base_path or "/").strip() or "/"
            scan_seg = scan_base.strip("/").split("/")[-1].lower() if scan_base.strip("/") else ""
            if scan_seg and scan_seg not in idx.scan_root_segs:
                idx.scan_root_segs.append(scan_seg)

            # 主键游标分页 + 列投影防 OOM
            last_id = 0
            norm_base = strm._normalize_posix_dir(scan_base)
            like_prefix = ""
            if norm_base != "/":
                escaped = norm_base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                like_prefix = f"{escaped}/%"

            while True:
                q = (
                    select(
                        DriveAccountLsdirCache.id,
                        DriveAccountLsdirCache.full_path,
                        DriveAccountLsdirCache.fid,
                        DriveAccountLsdirCache.pick_code,
                        DriveAccountLsdirCache.size,
                    )
                    .where(
                        DriveAccountLsdirCache.account_id == int(account.id),
                        DriveAccountLsdirCache.is_dir.is_(False),
                        DriveAccountLsdirCache.id > last_id,
                    )
                    .order_by(DriveAccountLsdirCache.id.asc())
                    .limit(_BATCH_SIZE)
                )
                if like_prefix:
                    q = q.where(
                        (DriveAccountLsdirCache.full_path == norm_base)
                        | DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\")
                    )
                rows = db.execute(q).all()
                if not rows:
                    break
                last_id = int(rows[-1][0])
                for _rid, raw_fp, raw_fid, raw_pc, raw_sz in rows:
                    fp_str = str(raw_fp or "")
                    if not fp_str or fp_str in seen_full_paths:
                        continue
                    if fp_str.lower().endswith(".cas") or strm._is_internal_legacy_casx_path(fp_str):
                        continue
                    if not strm._is_allowed_media_file_path(fp_str, source.allowed_exts):
                        continue
                    seen_full_paths.add(fp_str)
                    full_norm = strm._normalize_relative_media_path(fp_str)
                    rel_path = strm._to_relative_media_path(full_norm, scan_base)
                    if not rel_path:
                        continue
                    url_path = full_norm if source.use_full_path_for_url else rel_path
                    rel_no_ext = _strip_media_ext(rel_path).lower()
                    full_no_ext = _strip_media_ext(full_norm).lower()
                    parts = [p for p in rel_no_ext.split("/") if p]
                    stem_lower = parts[-1] if parts else ""
                    parent_lower = parts[-2] if len(parts) >= 2 else ""
                    idx.add(
                        _CachedMediaRef(
                            account_id=int(account.id),
                            drive_type=drive_type,
                            account_name=account_name,
                            full_path=full_norm,
                            relative_path=rel_path,
                            url_path=url_path,
                            fid=str(raw_fid or "").strip(),
                            pick_code=str(raw_pc or "").strip(),
                            size=int(raw_sz or 0),
                            parent_lower=parent_lower,
                            stem_lower=stem_lower,
                            rel_no_ext_lower=rel_no_ext,
                            full_no_ext_lower=full_no_ext,
                            account_dir_lower=account_dir,
                            scan_root_seg_lower=scan_seg,
                        )
                    )
    return idx

def _render_target_url(
    ref: _CachedMediaRef,
    *,
    prefix_url: str,
    eff_mode: str,
    dl2_drives: Any,
    url_token: str | None,
    embed_fid_anchor: bool,
) -> str:
    strm = _facade()
    if eff_mode == "auto":
        return strm._append_dl2_url_token(strm.render_auto_strm_url(prefix_url, ref.url_path), url_token)
    url = strm._append_dl2_url_token(
        strm.render_account_strm_url(
            prefix_url,
            ref.drive_type,
            ref.account_name,
            ref.url_path,
            dl2_drives=dl2_drives,
        ),
        url_token,
    )
    if embed_fid_anchor:
        url = strm._append_strm_anchor_params(
            url,
            drive_type=ref.drive_type,
            fid=ref.fid,
            pick_code=ref.pick_code,
            account_id=ref.account_id,
            file_size=ref.size,
            url_token=url_token,
        )
    return url
