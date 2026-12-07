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
_SKIP_DIR_NAMES = frozenset({".trash", "@eaDir", "#recycle"})
_VIDEO_SKIP_EXTS = frozenset(
    {
        ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".iso", ".mov", ".wmv",
        ".flv", ".rmvb", ".webm", ".m4v", ".mpg", ".mpeg", ".vob", ".strm", ".cas",
    }
)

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


def _now_utc_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".migtmp.{uuid.uuid4().hex[:12]}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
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
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".migtmp.{uuid.uuid4().hex[:12]}")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, path)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError as cleanup_exc:
            logger.debug("cleanup migrate atomic bytes tmp failed path=%s err=%s", tmp, cleanup_exc)
        raise


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".migtmp.{uuid.uuid4().hex[:12]}")
    try:
        shutil.copy2(src, tmp)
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
        probe.write_text("ok", encoding="utf-8")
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


def _iter_disk_strm_files(
    root: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> Iterator[tuple[Path, str]]:
    """高速安全迭代目标目录下全部真实 `.strm` 文件（单趟 DirEntry，仅目录级防符号链接逃逸，零单文件 resolve）。"""
    resolved_root = root.resolve()
    stack: list[tuple[Path, str]] = [(resolved_root, "")]
    scanned_dirs = 0
    scanned_strm = 0
    last_emit = time.monotonic()

    while stack:
        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()
        cur_dir, cur_rel = stack.pop()
        scanned_dirs += 1
        subdirs: list[tuple[Path, str]] = []
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    if name in _SKIP_DIR_NAMES or name.startswith(".dl302_strm_"):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            sub_path = Path(entry.path)
                            sub_res = sub_path.resolve()
                            if is_path_within(sub_res, resolved_root, strict_child=True):
                                sub_rel = f"{cur_rel}/{name}" if cur_rel else name
                                subdirs.append((sub_res, sub_rel))
                            continue
                        if not name.lower().endswith(".strm"):
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError as exc:
                        logger.debug("scandir entry skipped path=%s err=%s", entry.path, exc)
                        continue
                    rel_posix = f"{cur_rel}/{name}" if cur_rel else name
                    scanned_strm += 1
                    yield Path(entry.path), rel_posix
                    if cancel_ev is not None and (scanned_strm & 255) == 0 and cancel_ev.is_set():
                        raise _PreviewCancelledError()
                    if progress_cb is not None and (
                        (scanned_strm % 500 == 0) or (time.monotonic() - last_emit >= 0.25)
                    ):
                        last_emit = time.monotonic()
                        progress_cb(scanned_dirs, scanned_strm)
        except OSError as exc:
            logger.debug("scandir skipped cur=%s err=%s", cur_dir, exc)
            continue
        for sd in reversed(subdirs):
            stack.append(sd)
        if progress_cb is not None and (
            (scanned_dirs % 200 == 0) or (time.monotonic() - last_emit >= 0.25)
        ):
            last_emit = time.monotonic()
            progress_cb(scanned_dirs, scanned_strm)
    if progress_cb is not None:
        progress_cb(scanned_dirs, scanned_strm)


def _detect_best_strm_alignment(
    sample_rels: list[str],
    cache_idx: _CacheMatchIndex,
    *,
    explicit_strip: str | None = None,
    explicit_prepend: str | None = None,
) -> tuple[str, str, str]:
    """自动探测磁盘 `.strm` 相对路径到网盘缓存路径的最佳前缀对齐规则。"""
    strip_override = _normalize_prefix_seg(explicit_strip) if explicit_strip is not None and str(explicit_strip).strip() else None
    prepend_override = _normalize_prefix_seg(explicit_prepend) if explicit_prepend is not None and str(explicit_prepend).strip() else None

    if strip_override is not None or prepend_override is not None:
        s_val = strip_override or ""
        p_val = prepend_override or ""
        # 检查 full 还是 rel 命中更多
        rel_hits = 0
        full_hits = 0
        for rel in sample_rels:
            no_ext = _strip_media_ext(rel).lower()
            if s_val and no_ext.startswith(s_val.lower()):
                no_ext = no_ext[len(s_val) :]
            cand = f"{p_val.lower()}{no_ext}" if p_val else no_ext
            if cand in cache_idx.by_rel_no_ext:
                rel_hits += 1
            if cand in cache_idx.by_full_no_ext:
                full_hits += 1
        field = "full" if full_hits > rel_hits else "rel"
        return s_val, p_val, field

    # 收集候选剥离前缀（空 + 磁盘样本前 1~2 级高频目录 + 账号名 + 扫描根段）
    top1_counter: Counter[str] = Counter()
    top2_counter: Counter[str] = Counter()
    for rel in sample_rels:
        parts = [p for p in rel.split("/") if p]
        if len(parts) >= 2:
            top1_counter[f"{parts[0]}/"] += 1
        if len(parts) >= 3:
            top2_counter[f"{parts[0]}/{parts[1]}/"] += 1

    strip_cands: list[str] = [""]
    for pref, _ in top1_counter.most_common(4):
        if pref not in strip_cands:
            strip_cands.append(pref)
    for pref, _ in top2_counter.most_common(4):
        if pref not in strip_cands:
            strip_cands.append(pref)
    for acc in cache_idx.account_names:
        cand = f"{acc}/"
        if cand not in strip_cands:
            strip_cands.append(cand)
    for seg in cache_idx.scan_root_segs:
        cand = f"{seg}/"
        if cand not in strip_cands:
            strip_cands.append(cand)

    prepend_cands: list[str] = [""]
    for seg in cache_idx.scan_root_segs:
        cand = f"{seg}/"
        if cand not in prepend_cands:
            prepend_cands.append(cand)

    best_score = -1
    best_tuple = ("", "", "rel")
    for s_val in strip_cands:
        s_low = s_val.lower()
        for p_val in prepend_cands:
            p_low = p_val.lower()
            for field, table in (("rel", cache_idx.by_rel_no_ext), ("full", cache_idx.by_full_no_ext)):
                hits = 0
                for rel in sample_rels:
                    no_ext = _strip_media_ext(rel).lower()
                    if s_low:
                        if not no_ext.startswith(s_low):
                            continue
                        no_ext = no_ext[len(s_low) :]
                    cand = f"{p_low}{no_ext}" if p_low else no_ext
                    if cand in table:
                        hits += 1
                # 同分优先更简洁规则（少剥离、少补齐、rel 优先）
                tie_bonus = (0 if s_val else 2) + (0 if p_val else 1) + (1 if field == "rel" else 0)
                score = hits * 10 + tie_bonus
                if hits > 0 and score > best_score:
                    best_score = score
                    best_tuple = (s_val, p_val, field)
    return best_tuple


def _match_single_strm(
    rel_posix: str,
    first_line: str,
    cache_idx: _CacheMatchIndex,
    *,
    strip_prefix: str,
    prepend_prefix: str,
    align_field: str,
) -> tuple[str, _CachedMediaRef | None]:
    """4 级零 API 匹配：返回 (strategy_or_reason, matched_ref)。"""
    # Level 1: pick_code / fid 直连
    pc, fid = _extract_id_hints_from_url(first_line)
    if pc:
        hits = cache_idx.by_pick_code.get(pc.lower()) or []
        if len(hits) == 1:
            return "id_direct", hits[0]
    if fid:
        hits = cache_idx.by_fid.get(fid) or []
        if len(hits) == 1:
            return "id_direct", hits[0]

    # Level 2a: 磁盘相对路径经对齐映射
    no_ext = _strip_media_ext(rel_posix).lower()
    s_low = strip_prefix.lower()
    p_low = prepend_prefix.lower()
    aligned = no_ext[len(s_low) :] if (s_low and no_ext.startswith(s_low)) else no_ext
    aligned = f"{p_low}{aligned}" if p_low else aligned

    primary_table = cache_idx.by_full_no_ext if align_field == "full" else cache_idx.by_rel_no_ext
    secondary_table = cache_idx.by_rel_no_ext if align_field == "full" else cache_idx.by_full_no_ext

    for table in (primary_table, secondary_table):
        hits = table.get(aligned) or []
        if len(hits) == 1:
            return "path_aligned", hits[0]
        if len(hits) > 1:
            return "ambiguous", None

    # Level 2b: 解析旧 .strm URL 内部携带的网盘路径尾部
    for tail in _extract_url_tail_candidates(first_line):
        for table in (cache_idx.by_full_no_ext, cache_idx.by_rel_no_ext):
            hits = table.get(tail) or []
            if len(hits) == 1:
                return "url_path", hits[0]

    # Level 3: 「父目录名 + 去后缀文件名」严格唯一兜底
    parts = [p for p in no_ext.split("/") if p]
    if len(parts) >= 2:
        key = (parts[-2], parts[-1])
        hits = cache_idx.by_parent_stem.get(key) or []
        if len(hits) == 1:
            return "parent_stem", hits[0]
        if len(hits) > 1:
            return "ambiguous", None

    return "unmatched", None


def _is_importable_metadata_name(name: str) -> bool:
    """纯字符串过滤可导入的本地元数据文件名（0 系统调用）。"""
    if not name or name.startswith(".") or name.startswith(".dl302_strm_"):
        return False
    low = name.lower()
    dot_idx = low.rfind(".")
    ext = low[dot_idx:] if dot_idx > 0 else ""
    if ext in _VIDEO_SKIP_EXTS:
        return False
    if ext == ".nfo" or ext in _METADATA_IMAGE_EXTS or ext in _METADATA_SUBTITLE_EXTS:
        return True
    if low.endswith("-mediainfo.json"):
        return True
    return False


def _is_importable_metadata_file(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    return _is_importable_metadata_name(path.name)


_SEASON_SUBDIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|specials|第\s*\d+\s*季|特别篇|番外篇?)$",
    re.IGNORECASE,
)


def _is_season_subdir_name(name: str) -> bool:
    clean = str(name or "").strip()
    if not clean:
        return False
    if _SEASON_SUBDIR_RE.match(clean):
        return True
    from app.services.strm_scrape.batch_engine import is_season_dir_name

    return bool(is_season_dir_name(clean))


@dataclass
class _TargetStrmSnapshot:
    """目标 STRM 目录单趟扫描快照：同时服务于目录对齐、剧集父目录放行、已有文件判重与缺失 NFO 计算。"""

    direct_strm_dirs: dict[str, str] = field(default_factory=dict)
    show_parent_dirs: set[str] = field(default_factory=set)
    dir_rel_by_key: dict[str, str] = field(default_factory=dict)
    existing_files_by_dir: dict[str, set[str]] = field(default_factory=dict)
    strm_rels_by_dir: dict[str, list[str]] = field(default_factory=dict)
    dirs_with_nfo: set[str] = field(default_factory=set)
    dirs_with_tvshow_nfo: set[str] = field(default_factory=set)
    strm_count: int = 0
    scanned_dirs: int = 0


def _scan_target_strm_tree(
    root: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> _TargetStrmSnapshot:
    """单趟高速扫描目标 STRM 目录树（零单文件 resolve / stat，单趟产出全量目录与文件快照）。"""
    from app.services.strm_scrape.batch_engine import is_season_dir_name

    resolved_root = root.resolve()
    snap = _TargetStrmSnapshot()
    stack: list[tuple[Path, str]] = [(resolved_root, "")]
    last_emit = time.monotonic()

    while stack:
        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()
        cur_dir, cur_rel = stack.pop()
        snap.scanned_dirs += 1
        dir_key = _norm_dir_key(cur_rel)
        if dir_key not in snap.dir_rel_by_key:
            snap.dir_rel_by_key[dir_key] = cur_rel

        existing_names: set[str] | None = None
        dir_strm_rels: list[str] | None = None
        has_nfo = False
        has_tvshow_nfo = False
        subdirs: list[tuple[Path, str]] = []

        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    name_low = name.lower()
                    if name in _SKIP_DIR_NAMES or name.startswith(".dl302_strm_"):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if name.startswith(".") and name_low != ".actors":
                                continue
                            sub_res = Path(entry.path).resolve()
                            if is_path_within(sub_res, resolved_root, strict_child=True):
                                sub_rel = f"{cur_rel}/{name}" if cur_rel else name
                                subdirs.append((sub_res, sub_rel))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError as exc:
                        logger.debug("target scandir entry skipped path=%s err=%s", entry.path, exc)
                        continue

                    if existing_names is None:
                        existing_names = set()
                    existing_names.add(_norm_dir_key(name))

                    if name_low.endswith(".strm"):
                        rel_posix = f"{cur_rel}/{name}" if cur_rel else name
                        if dir_strm_rels is None:
                            dir_strm_rels = []
                        dir_strm_rels.append(rel_posix)
                        snap.strm_count += 1
                    elif name_low.endswith(".nfo"):
                        has_nfo = True
                        if name_low == "tvshow.nfo":
                            has_tvshow_nfo = True
        except OSError as exc:
            logger.debug("target scandir skipped cur=%s err=%s", cur_dir, exc)
            continue

        if existing_names:
            snap.existing_files_by_dir[dir_key] = existing_names
        if has_nfo:
            snap.dirs_with_nfo.add(dir_key)
        if has_tvshow_nfo:
            snap.dirs_with_tvshow_nfo.add(dir_key)
        if dir_strm_rels:
            if dir_key not in snap.direct_strm_dirs:
                snap.direct_strm_dirs[dir_key] = cur_rel
            snap.strm_rels_by_dir[dir_key] = dir_strm_rels
            if cur_rel:
                leaf = cur_rel.rsplit("/", 1)[-1].strip()
                if _SEASON_SUBDIR_RE.match(leaf) or is_season_dir_name(leaf):
                    grand = posixpath_dirname(cur_rel)
                    if grand:
                        snap.show_parent_dirs.add(_norm_dir_key(grand))

        for sd in reversed(subdirs):
            stack.append(sd)

        if progress_cb is not None and (
            (snap.scanned_dirs % 200 == 0) or (time.monotonic() - last_emit >= 0.25)
        ):
            last_emit = time.monotonic()
            progress_cb(snap.scanned_dirs, snap.strm_count)

    if progress_cb is not None:
        progress_cb(snap.scanned_dirs, snap.strm_count)
    return snap


def _collect_strm_parent_dirs(root: Path) -> set[str]:
    """收集目标目录内包含至少一个 .strm 文件的相对目录集合（NFC 小写键）及其季目录的直接剧集父目录。"""
    snap = _scan_target_strm_tree(root)
    return set(snap.direct_strm_dirs.keys()) | snap.show_parent_dirs


def _is_allowed_metadata_target_dir(
    dst_parent_key: str,
    direct_dirs: set[str] | dict[str, str],
    show_parents: set[str],
) -> tuple[bool, str]:
    """判断映射后的目标父目录是否命中允许的 STRM 作品目录体系（direct / show_parent / companion_subdir）。"""
    if dst_parent_key in direct_dirs:
        return True, "direct"
    if dst_parent_key and dst_parent_key in show_parents:
        return True, "show_parent"
    if dst_parent_key:
        parent_key, _, leaf = dst_parent_key.rpartition("/")
        if leaf in _METADATA_COMPANION_SUBDIRS:
            if parent_key in direct_dirs or (parent_key and parent_key in show_parents):
                return True, "companion_subdir"
    return False, "unmatched"


def _resolve_canonical_target_rel(mapped_rel: str, dir_rel_by_key: dict[str, str]) -> str:
    """在区分大小写的 Linux 盘上，将映射目录对齐到目标已存在的实际大小写目录路径，防止裂出重复目录。"""
    parent_rel, sep, fname = mapped_rel.rpartition("/")
    if not sep or not parent_rel:
        return mapped_rel
    parent_key = _norm_dir_key(parent_rel)
    canonical_parent = dir_rel_by_key.get(parent_key)
    if canonical_parent is not None:
        return f"{canonical_parent}/{fname}" if canonical_parent else fname
    grand_rel, g_sep, leaf = parent_rel.rpartition("/")
    if g_sep and grand_rel and leaf.lower() in _METADATA_COMPANION_SUBDIRS:
        canonical_grand = dir_rel_by_key.get(_norm_dir_key(grand_rel))
        if canonical_grand is not None:
            prefix = f"{canonical_grand}/{leaf}" if canonical_grand else leaf
            return f"{prefix}/{fname}"
    return mapped_rel


def posixpath_dirname(rel_posix: str) -> str:
    clean = str(rel_posix or "").replace("\\", "/").strip("/")
    parent, _, _ = clean.rpartition("/")
    return parent


def _iter_importable_metadata_files_fast(
    src_root: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> Iterator[tuple[Path, str, int]]:
    """单趟高速遍历源目录可导入元数据文件（允许 `.actors`；先纯字符串过滤后缀再单次 stat；零单文件 resolve）。"""
    resolved_root = src_root.resolve()
    stack: list[tuple[Path, str]] = [(resolved_root, "")]
    scanned_dirs = 0
    scanned_files = 0
    last_emit = time.monotonic()

    while stack:
        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()
        cur_dir, cur_rel = stack.pop()
        scanned_dirs += 1
        subdirs: list[tuple[Path, str]] = []
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    name_low = name.lower()
                    if name in _SKIP_DIR_NAMES or name.startswith(".dl302_strm_"):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if name.startswith(".") and name_low != ".actors":
                                continue
                            sub_res = Path(entry.path).resolve()
                            if is_path_within(sub_res, resolved_root, strict_child=True):
                                sub_rel = f"{cur_rel}/{name}" if cur_rel else name
                                subdirs.append((sub_res, sub_rel))
                            continue
                        if not _is_importable_metadata_name(name):
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        logger.debug("metadata entry skipped path=%s err=%s", entry.path, exc)
                        continue
                    rel_posix = f"{cur_rel}/{name}" if cur_rel else name
                    scanned_files += 1
                    yield Path(entry.path), rel_posix, int(st.st_size or 0)
                    if cancel_ev is not None and (scanned_files & 255) == 0 and cancel_ev.is_set():
                        raise _PreviewCancelledError()
                    if progress_cb is not None and (
                        (scanned_files % 500 == 0) or (time.monotonic() - last_emit >= 0.25)
                    ):
                        last_emit = time.monotonic()
                        progress_cb(scanned_dirs, scanned_files)
        except OSError as exc:
            logger.debug("metadata scandir skipped cur=%s err=%s", cur_dir, exc)
            continue
        for sd in reversed(subdirs):
            stack.append(sd)
        if progress_cb is not None and (
            (scanned_dirs % 200 == 0) or (time.monotonic() - last_emit >= 0.25)
        ):
            last_emit = time.monotonic()
            progress_cb(scanned_dirs, scanned_files)
    if progress_cb is not None:
        progress_cb(scanned_dirs, scanned_files)


def _iter_importable_metadata_files(src_root: Path) -> Iterator[tuple[Path, str, int]]:
    return _iter_importable_metadata_files_fast(src_root)


def _stratified_sample_dirs(
    all_dirs: Iterable[str],
    *,
    limit: int = _ALIGN_META_SAMPLE_LIMIT,
) -> list[str]:
    """按一级目录分层均匀抽样唯一目录，彻底消除字母序前 300 个目录的抽样偏倚。"""
    buckets: dict[str, list[str]] = {}
    seen: set[str] = set()
    for raw_dir in all_dirs:
        key = _norm_dir_key(raw_dir)
        if key in seen:
            continue
        seen.add(key)
        top = key.split("/", 1)[0] if key else ""
        buckets.setdefault(top, []).append(raw_dir)

    if not buckets:
        return []
    sampled: list[str] = []
    bucket_lists = list(buckets.values())
    idx = 0
    while len(sampled) < limit:
        added_any = False
        for items in bucket_lists:
            if idx < len(items):
                sampled.append(items[idx])
                added_any = True
                if len(sampled) >= limit:
                    break
        if not added_any:
            break
        idx += 1
    return sampled


def _detect_best_metadata_dir_alignment(
    sample_src_dirs: list[str],
    target_strm_dirs_lower: set[str],
    target_root: Path,
    *,
    source_name: str,
    explicit_strip: str | None = None,
    explicit_prepend: str | None = None,
    target_orig_dirs: Iterable[str] | None = None,
) -> tuple[str, str]:
    strip_override = _normalize_prefix_seg(explicit_strip) if explicit_strip is not None and str(explicit_strip).strip() else None
    prepend_override = _normalize_prefix_seg(explicit_prepend) if explicit_prepend is not None and str(explicit_prepend).strip() else None
    if strip_override is not None or prepend_override is not None:
        return strip_override or "", prepend_override or ""

    if not target_strm_dirs_lower:
        return "", ""

    target_keys = {_norm_dir_key(d) for d in target_strm_dirs_lower}

    strip_cands: list[str] = [""]
    strip_seen: set[str] = {""}
    top1_src: Counter[str] = Counter()
    top2_src: Counter[str] = Counter()
    for d in sample_src_dirs:
        parts = [p for p in str(d or "").replace("\\", "/").strip("/").split("/") if p]
        if len(parts) >= 2:
            top1_src[f"{parts[0]}/"] += 1
        if len(parts) >= 3:
            top2_src[f"{parts[0]}/{parts[1]}/"] += 1
    for pref, _ in top1_src.most_common(6) + top2_src.most_common(6):
        pk = _norm_dir_key(pref)
        if pk not in strip_seen:
            strip_seen.add(pk)
            strip_cands.append(pref)

    prepend_cands: list[str] = [""]
    prepend_seen: set[str] = {""}

    def _add_prepend(cand: str) -> None:
        ck = _norm_dir_key(cand)
        if ck and ck not in prepend_seen:
            prepend_seen.add(ck)
            prepend_cands.append(cand)

    if source_name:
        _add_prepend(f"{source_name}/")
    try:
        with os.scandir(target_root) as it:
            top_count = 0
            for e in it:
                if not e.name.startswith(".") and e.is_dir(follow_symlinks=False):
                    _add_prepend(f"{e.name}/")
                    top_count += 1
                    if top_count >= 16:
                        break
    except OSError as exc:
        logger.debug("scan target top dirs skipped root=%s err=%s", target_root, exc)

    if target_orig_dirs is not None:
        top1_dst: Counter[str] = Counter()
        top2_dst: Counter[str] = Counter()
        for td in target_orig_dirs:
            parts = [p for p in str(td or "").replace("\\", "/").strip("/").split("/") if p]
            if len(parts) >= 2:
                top1_dst[f"{parts[0]}/"] += 1
            if len(parts) >= 3:
                top2_dst[f"{parts[0]}/{parts[1]}/"] += 1
        for pref, _ in top1_dst.most_common(6) + top2_dst.most_common(6):
            _add_prepend(pref)

    sample_norm_parts = [
        [seg for seg in _norm_dir_key(d).split("/") if seg]
        for d in sample_src_dirs
    ]
    strip_parsed = [(s_val, [seg for seg in _norm_dir_key(s_val).split("/") if seg]) for s_val in strip_cands]
    prepend_parsed = [(p_val, _norm_dir_key(p_val)) for p_val in prepend_cands]

    best_score = -1
    best_pair = ("", "")
    for s_val, s_segs in strip_parsed:
        s_len = len(s_segs)
        # 预过滤可剥离的样本目录，加速内层循环
        stripped_samples: list[str] = []
        for d_segs in sample_norm_parts:
            if s_len:
                if len(d_segs) < s_len or d_segs[:s_len] != s_segs:
                    continue
                stripped_samples.append("/".join(d_segs[s_len:]))
            else:
                stripped_samples.append("/".join(d_segs))
        if not stripped_samples:
            continue

        for p_val, p_key in prepend_parsed:
            hits = 0
            for rem in stripped_samples:
                cand = f"{p_key}/{rem}" if (p_key and rem) else (p_key or rem)
                if cand in target_keys:
                    hits += 1
            if hits <= 0:
                continue
            depth_penalty = s_len * 2 + (p_key.count("/") + 1 if p_key else 0)
            score = hits * 100 - depth_penalty
            if score > best_score:
                best_score = score
                best_pair = (s_val, p_val)
    return best_pair


def _map_rel_path(rel_posix: str, strip_prefix: str, prepend_prefix: str) -> str:
    clean = str(rel_posix or "").replace("\\", "/").strip("/")
    if strip_prefix:
        strip_segs = [s for s in strip_prefix.replace("\\", "/").strip("/").split("/") if s]
        rel_segs = [s for s in clean.split("/") if s]
        if (
            strip_segs
            and len(rel_segs) >= len(strip_segs)
            and all(_norm_dir_key(rel_segs[i]) == _norm_dir_key(strip_segs[i]) for i in range(len(strip_segs)))
        ):
            clean = "/".join(rel_segs[len(strip_segs) :])
    if prepend_prefix:
        pref = prepend_prefix.replace("\\", "/").strip("/")
        clean = f"{pref}/{clean}" if clean else pref
    return clean


def _extract_unmatched_prefix_bucket(src_dir: str) -> str:
    """将未命中源目录按 1~2 级分类目录聚合成可操作的跳过分布桶。"""
    parts = [p for p in str(src_dir or "").replace("\\", "/").strip("/").split("/") if p]
    if len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}/"
    if len(parts) >= 1:
        return f"{parts[0]}/"
    return "(根目录)"


def list_platform_migrate_backups(limit: int = 8) -> list[dict[str, Any]]:
    """列出最近可一键回滚的跨平台 STRM 改写 ZIP 备份。"""
    backup_dir = Path(settings.resolved_app_data_dir).resolve() / "backups"
    if not backup_dir.exists() or not backup_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    files = sorted(
        (p for p in backup_dir.iterdir() if p.is_file() and _BACKUP_NAME_RE.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for fp in files[: max(1, int(limit))]:
        meta: dict[str, Any] = {}
        try:
            with zipfile.ZipFile(fp, "r") as zf:
                if _BACKUP_META_MEMBER in zf.namelist():
                    meta = json.loads(zf.read(_BACKUP_META_MEMBER).decode("utf-8"))
        except Exception as exc:
            logger.debug("read migrate backup meta skipped file=%s err=%s", fp.name, exc)
        st = fp.stat()
        items.append(
            {
                "backup_filename": fp.name,
                "size_bytes": int(st.st_size or 0),
                "created_at": str(meta.get("created_at") or datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat().replace("+00:00", "Z")),
                "target_dir": str(meta.get("target_dir") or ""),
                "file_count": int(meta.get("file_count") or 0),
            }
        )
    return items


def _is_tmdb_configured_for_backfill(db: Session) -> bool:
    try:
        from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

        cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(db))
        return bool(str(cfg.get("api_key") or "").strip())
    except Exception as exc:
        logger.debug("check tmdb configured skipped: %s", exc)
        return False


def _check_orphan_prune_guard(
    db: Session,
    *,
    account_ids: list[int] | None,
    cache_idx: _CacheMatchIndex | None,
) -> tuple[bool, str]:
    """v2.55.0 / B-09: 目标孤儿 .strm 清理完整性硬守卫（Fail-Closed）——逐账号核验缓存非空、未在扫盘、无未完成断点且禁止子集账号删公共目录。"""
    if cache_idx is None or cache_idx.total_media_items <= 0:
        return False, "所选网盘账号目录缓存为空，已自动关闭孤儿清理以防误删"
    scope_set = {int(x) for x in (account_ids or []) if int(x) > 0}
    try:
        from app.services import dl302_strm as strm
        from app.services.drive_account_lsdir_scan import is_account_scan_running, scan_is_complete

        cfg = strm.load_effective_strm_config(db)
        enabled_accounts = list(
            db.scalars(
                select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.id.asc())
            ).all()
        )
        strm_accounts = [acc for acc in enabled_accounts if strm.account_supports_strm_302(acc)[0]]
        if scope_set:
            all_strm_ids = {int(acc.id) for acc in strm_accounts}
            unselected = all_strm_ids - scope_set
            if unselected:
                return (
                    False,
                    "仅勾选了部分网盘账号，为防在公共 STRM 目录中误删其他账号的有效 .strm，已保护跳过孤儿清理",
                )
        cookie_missing_ids = {
            int(it.get("account_id") or 0)
            for it in strm.list_strm_cookie_missing_accounts(db)
            if it.get("account_id")
        }
        for acc in strm_accounts:
            aid = int(acc.id)
            aname = str(acc.name or f"#{aid}")
            dt = str(acc.drive_type or "")
            rstat = str(getattr(acc, "runtime_status", "") or "").strip().lower()
            if rstat and rstat not in ("active", "ok"):
                return False, f"账号「{aname}」当前状态异常（{rstat}），为防缓存不全误删，已保护跳过孤儿清理"
            if aid in cookie_missing_ids:
                return False, f"账号「{aname}」缺少可用 Cookie，为防误删，已保护跳过孤儿清理"
            if is_account_scan_running(aid):
                return False, f"账号「{aname}」正在扫盘中，请等待扫盘完成后再执行孤儿清理"
            if not scan_is_complete(account_id=aid, drive_type=dt):
                return False, f"账号「{aname}」存在未完成/失败/暂停的扫盘状态或断点，为防误删，已保护跳过孤儿清理"
            sources = strm.list_account_strm_sources(cfg, acc)
            if sources:
                has_file = (
                    db.execute(
                        select(DriveAccountLsdirCache.id)
                        .where(
                            DriveAccountLsdirCache.account_id == aid,
                            DriveAccountLsdirCache.is_dir.is_(False),
                        )
                        .limit(1)
                    ).first()
                    is not None
                )
                if not has_file:
                    return False, f"账号「{aname}」目录缓存为空，为防跨账号误删，已保护跳过孤儿清理"
    except Exception as exc:
        logger.debug("check orphan prune per-account guard skipped: %s", exc)
        return False, "无法确认各网盘账号缓存完整性，已保护跳过孤儿清理"

    try:
        from app.services.dl302_strm_parts.jobs import list_strm_scan_checkpoints

        checkpoints = list_strm_scan_checkpoints(db)
        blocking_cp = [
            str(cp.get("account_name") or cp.get("account_id") or "")
            for cp in (checkpoints or [])
            if not scope_set or int(cp.get("account_id") or 0) in scope_set
        ]
        if blocking_cp:
            return (
                False,
                f"检测到网盘存在未完成的扫盘断点（{', '.join(blocking_cp[:3])}），为防缓存不全误删，已保护跳过孤儿清理",
            )
    except Exception as exc:
        logger.debug("check orphan prune checkpoint guard skipped: %s", exc)
        return False, "无法确认扫盘断点完整性，已保护跳过孤儿清理"
    try:
        from app.services import drive_account_lsdir_refresh_status as refresh_status

        statuses = refresh_status.list_statuses(list(scope_set) if scope_set else None)
        for st in statuses or []:
            if str((st or {}).get("status") or "").lower() in {"queued", "running"}:
                return False, "网盘目录缓存正在刷新中，请等待刷新完成后再执行孤儿清理"
    except Exception as exc:
        logger.debug("check orphan prune active refresh skipped: %s", exc)
        return False, "无法确认网盘缓存刷新状态，已保护跳过孤儿清理"
    return True, ""


def _compute_missing_nfo_from_snapshot(
    snapshot: _TargetStrmSnapshot,
    *,
    planned_import_nfo_dirs_key: set[str] | None = None,
    excluded_strm_rels: set[str] | None = None,
) -> tuple[int, list[str]]:
    """纯内存核算目标快照内仍缺 .nfo 的作品目录（0 额外磁盘遍历，自动识别季父目录 tvshow.nfo 及待导入 NFO）。"""
    from app.services.strm_scrape.batch_engine import is_season_dir_name

    excluded = {str(r).strip("/") for r in (excluded_strm_rels or set())}
    planned_nfo = {_norm_dir_key(d) for d in (planned_import_nfo_dirs_key or set())}
    missing_dirs: list[str] = []

    for dir_key, orig_rel in sorted(snapshot.direct_strm_dirs.items()):
        if excluded:
            dir_strms = snapshot.strm_rels_by_dir.get(dir_key) or []
            if not any(r.strip("/") not in excluded for r in dir_strms):
                continue
        if dir_key in planned_nfo or dir_key in snapshot.dirs_with_nfo:
            continue
        last_seg = orig_rel.rsplit("/", 1)[-1] if orig_rel else ""
        if orig_rel and (_SEASON_SUBDIR_RE.match(last_seg) or is_season_dir_name(last_seg)):
            parent_rel = posixpath_dirname(orig_rel)
            parent_key = _norm_dir_key(parent_rel)
            if parent_key in planned_nfo or parent_key in snapshot.dirs_with_tvshow_nfo:
                continue
        missing_dirs.append(orig_rel or "(根目录)")
    return len(missing_dirs), missing_dirs[:15]


def _collect_missing_nfo_strm_dirs(
    target_root: Path,
    *,
    planned_import_nfo_dirs_lower: set[str] | None = None,
    excluded_strm_rels: set[str] | None = None,
    snapshot: _TargetStrmSnapshot | None = None,
) -> tuple[int, list[str]]:
    """v2.55.0: 统计目标 STRM 目录下仍缺少 .nfo 的作品目录数与样本（复用单趟快照免重复遍历）。"""
    snap = snapshot if snapshot is not None else _scan_target_strm_tree(target_root)
    return _compute_missing_nfo_from_snapshot(
        snap,
        planned_import_nfo_dirs_key=planned_import_nfo_dirs_lower,
        excluded_strm_rels=excluded_strm_rels,
    )


def _estimate_orphan_empty_dirs(
    all_strm_rels: list[str],
    orphan_rels: set[str],
) -> int:
    """估算清理 orphan_rels 后将变为无 .strm 的单版本空作品目录数（多版本目录仍有剩余 .strm 不计入）。"""
    if not orphan_rels:
        return 0
    total_by_dir: Counter[str] = Counter()
    orphan_by_dir: Counter[str] = Counter()
    for rel in all_strm_rels:
        pdir = posixpath_dirname(rel)
        if not pdir:
            continue
        total_by_dir[pdir] += 1
        if rel in orphan_rels:
            orphan_by_dir[pdir] += 1
    return sum(1 for d, ocnt in orphan_by_dir.items() if ocnt > 0 and ocnt >= total_by_dir.get(d, 0))


def _find_orphan_strm_targets(
    target_path: Path,
    *,
    cache_idx: _CacheMatchIndex,
    explicit_strip: str | None = None,
    explicit_prepend: str | None = None,
) -> tuple[list[tuple[Path, str]], int, list[str]]:
    """基于本地目录缓存识别目标目录中网盘已不存在的孤儿 .strm（严格排除歧义项，仅纳入确切 unmatched）。"""
    disk_entries: list[tuple[Path, str, str]] = []
    for fp, rel in _iter_disk_strm_files(target_path):
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline().rstrip("\r\n").strip()
        except OSError as exc:
            logger.debug("read strm for orphan check skipped path=%s err=%s", fp, exc)
            first_line = ""
        disk_entries.append((fp, rel, first_line))
    if not disk_entries:
        return [], 0, []

    sample_rels = [rel for _, rel, _ in disk_entries[:_SAMPLE_ALIGN_LIMIT]]
    best_strip, best_prepend, align_field = _detect_best_strm_alignment(
        sample_rels,
        cache_idx,
        explicit_strip=explicit_strip,
        explicit_prepend=explicit_prepend,
    )
    orphans: list[tuple[Path, str]] = []
    for fp, rel, first_line in disk_entries:
        strategy, ref = _match_single_strm(
            rel,
            first_line,
            cache_idx,
            strip_prefix=best_strip,
            prepend_prefix=best_prepend,
            align_field=align_field,
        )
        if ref is None and strategy == "unmatched":
            orphans.append((fp, rel))
    orphan_rel_set = {rel for _, rel in orphans}
    empty_dirs_cnt = _estimate_orphan_empty_dirs([rel for _, rel, _ in disk_entries], orphan_rel_set)
    return orphans, empty_dirs_cnt, [rel for _, rel in orphans[:15]]


def _prune_orphan_strms_with_backup(
    target_path: Path,
    orphan_files: list[tuple[Path, str]],
    *,
    eff_strm_root: Path,
    eff_mode: str,
    existing_backup_filename: str | None = None,
    create_backup: bool = True,
    trigger: str = "platform_migrate",
) -> dict[str, Any]:
    """安全清理确认失联的目标孤儿 .strm、同名 sidecar 及单版本空作品文件夹，删前 ZIP 备份并局部刷新 Emby。"""
    strm = _facade()
    if not orphan_files:
        return {"pruned_orphans": 0, "pruned_sidecars": 0, "removed_dirs": [], "backup_filename": existing_backup_filename}

    backup_filename = existing_backup_filename
    if create_backup:
        backup_dir = Path(settings.resolved_app_data_dir).resolve() / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        if backup_filename and (backup_dir / backup_filename).is_file():
            zip_path = backup_dir / backup_filename
            with zipfile.ZipFile(zip_path, "a", compression=zipfile.ZIP_DEFLATED) as zf:
                existing_names = set(zf.namelist())
                for fp, rel in orphan_files:
                    if rel not in existing_names and fp.is_file():
                        zf.write(fp, arcname=rel)
        else:
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            short_hex = uuid.uuid4().hex[:4]
            backup_filename = f"strm-platform-migrate-{ts}-{short_hex}.zip"
            zip_path = backup_dir / backup_filename
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                meta = {
                    "created_at": _now_utc_z(),
                    "target_dir": target_path.as_posix(),
                    "file_count": len(orphan_files),
                    "includes_pruned_orphans": True,
                }
                zf.writestr(_BACKUP_META_MEMBER, json.dumps(meta, ensure_ascii=False))
                for fp, rel in orphan_files:
                    if fp.is_file():
                        zf.write(fp, arcname=rel)

    # M-21: 将孤儿 .strm 与同目录伴随 NFO/海报/字幕一并安全移入 .trash/（可恢复，杜绝未进 ZIP 备份的 sidecar 被永久 unlink）
    from app.services.dl302_strm_parts.incremental_ops import _INCREMENTAL_MANIFEST_LOCK

    pruned_orphans = 0
    pruned_sidecars = 0
    removed_dirs: set[str] = set()
    removed_rels: list[str] = []
    resolved_target = target_path.resolve()
    trash_ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    trash_base = (resolved_target / ".trash" / f"platform-migrate-{trash_ts}").resolve()

    def _move_to_trash(src_file: Path) -> bool:
        try:
            if src_file.is_symlink() or not src_file.is_file():
                return False
            src_res = src_file.resolve()
            if not is_path_within(src_res, resolved_target, strict_child=True):
                return False
            rel_item = src_res.relative_to(resolved_target).as_posix()
            dst_item = (trash_base / Path(rel_item)).resolve()
            if not is_path_within(dst_item, trash_base, strict_child=True):
                return False
            dst_item.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_res), str(dst_item))
            return True
        except OSError as mv_exc:
            logger.debug("移入回收区失败 path=%s err=%s", src_file, mv_exc)
            return False

    for _fp, rel in orphan_files:
        raw_fp = resolved_target / Path(str(rel or "").strip().lstrip("/"))
        if raw_fp.is_symlink() or not raw_fp.exists():
            continue
        fp_res = raw_fp.resolve()
        if not is_path_within(fp_res, resolved_target, strict_child=True):
            continue
        stem = fp_res.stem
        parent_dir = fp_res.parent
        if not _move_to_trash(fp_res):
            continue
        pruned_orphans += 1
        removed_rels.append(rel)
        pdir = posixpath_dirname(rel)
        if pdir:
            removed_dirs.add(pdir)
        # 联动移入同名 sidecar（<stem>.nfo / <stem>-mediainfo.json / 同名海报与多语言字幕）到 .trash/
        if stem and parent_dir.is_dir():
            stem_low = stem.lower()
            try:
                for sib in list(parent_dir.iterdir()):
                    if sib.is_symlink() or not sib.is_file():
                        continue
                    sib_low = sib.name.lower()
                    if sib_low.endswith(".strm"):
                        continue
                    is_same_stem = (
                        sib_low in (f"{stem_low}.nfo", f"{stem_low}-mediainfo.json")
                        or (sib_low.startswith(f"{stem_low}.") and sib_low.endswith(strm._SIDECAR_SUBTITLE_EXTS))
                        or (
                            sib_low.startswith(stem_low)
                            and sib.suffix.lower() in strm._SIDECAR_IMAGE_EXTS
                            and (
                                sib_low == f"{stem_low}{sib.suffix.lower()}"
                                or sib_low.startswith(f"{stem_low}-")
                            )
                        )
                    )
                    if is_same_stem and _move_to_trash(sib):
                        pruned_sidecars += 1
            except OSError as sib_exc:
                logger.debug("移入同名伴随文件跳过 dir=%s err=%s", parent_dir, sib_exc)
        # 若父目录内已无 .strm 与子目录、仅剩孤立 sidecar，一并移入 .trash/ 再回收空目录
        cur_dir = parent_dir
        while cur_dir != resolved_target and cur_dir.exists() and is_path_within(cur_dir, resolved_target, strict_child=True):
            try:
                children = list(cur_dir.iterdir())
                if children and all(strm._is_orphan_strm_sidecar_file(ch) for ch in children):
                    for ch in children:
                        if _move_to_trash(ch):
                            pruned_sidecars += 1
                cur_dir.rmdir()
            except OSError as rmdir_exc:
                logger.debug("清理迁移孤儿空目录跳过 dir=%s err=%s", cur_dir, rmdir_exc)
                break
            cur_dir = cur_dir.parent

    rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root)
    if pruned_orphans > 0 and rel_prefix is not None:
        eff_root_resolved = eff_strm_root.resolve()
        root_removed_rels = [_join_root_rel(rel_prefix, rel_k) for rel_k in removed_rels]
        root_removed_dirs = sorted({_join_root_rel(rel_prefix, d) for d in removed_dirs if _join_root_rel(rel_prefix, d)})
        try:
            with _INCREMENTAL_MANIFEST_LOCK:
                manifest_path = eff_root_resolved / f"{strm._MANIFEST_PREFIX}{eff_mode}.json"
                hashes_path = eff_root_resolved / f"{strm._HASHES_PREFIX}{eff_mode}.json"
                existing_manifest = set(strm._load_manifest(manifest_path))
                existing_hashes = strm._load_hashes_manifest(hashes_path)
                for rel_k in root_removed_rels:
                    existing_manifest.discard(rel_k)
                    existing_hashes.pop(rel_k, None)
                _atomic_write_text(manifest_path, json.dumps(sorted(existing_manifest), ensure_ascii=False, separators=(",", ":")))
                _atomic_write_text(hashes_path, json.dumps(existing_hashes, ensure_ascii=False, separators=(",", ":")))
        except Exception as exc:
            logger.warning("孤儿清理后更新 STRM Manifest 失败: %s", exc)
        # 同步清理 StrmScrapeItem 索引行（O(Δ) 批量 delete）
        try:
            from sqlalchemy import delete as sa_delete
            from app.models.strm_scrape import StrmScrapeItem

            with SessionLocal() as sdb:
                for start_idx in range(0, len(root_removed_rels), 300):
                    chunk = root_removed_rels[start_idx : start_idx + 300]
                    sdb.execute(sa_delete(StrmScrapeItem).where(StrmScrapeItem.rel_path.in_(chunk)))
                sdb.commit()
        except Exception as exc:
            logger.debug("孤儿清理同步删除 StrmScrapeItem 跳过: %s", exc)
        strm.invalidate_strm_prefix_audit_cache()
        if root_removed_dirs:
            try:
                from app.services.dl302_strm_parts.media_refresh import schedule_async_dirty_dir_media_refresh

                with SessionLocal() as mdb:
                    mcfg = strm.load_effective_strm_config(mdb)
                if bool(mcfg.get("strm_auto_refresh_media")):
                    schedule_async_dirty_dir_media_refresh(
                        root_dir=str(eff_root_resolved),
                        changed_dirs=[],
                        removed_dirs=root_removed_dirs,
                        trigger=trigger,
                    )
            except Exception as exc:
                logger.debug("孤儿清理后触发 Emby 局部刷新跳过: %s", exc)

    return {
        "pruned_orphans": pruned_orphans,
        "pruned_sidecars": pruned_sidecars,
        "removed_dirs": sorted(removed_dirs),
        "backup_filename": backup_filename,
    }


def _queue_missing_nfo_tmdb_backfill(*, target_path: Path, eff_strm_root: Path) -> dict[str, Any]:
    """迁移结束后将仍缺 NFO 的作品自动排队到 TMDB 后台异步刮削（支持 STRM 根目录及其任意子目录，如 /strm/115）。"""
    rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root)
    if rel_prefix is None:
        return {
            "queued": False,
            "job_id": None,
            "dir_prefix": "",
            "message": f"目标目录不在当前生效的 STRM 根目录（{eff_strm_root.resolve().as_posix()}）内，跳过自动排队 TMDB 补全",
        }
    with SessionLocal() as tdb:
        if not _is_tmdb_configured_for_backfill(tdb):
            return {
                "queued": False,
                "job_id": None,
                "dir_prefix": rel_prefix,
                "message": "未配置 TMDB API Key，已跳过自动排队补全（配置后可在「NFO 与海报刮削」一键补齐）",
            }
    try:
        from app.services.strm_scrape import scraper as strm_scraper

        res = strm_scraper.submit_scrape_job(
            mode="missing_only",
            dir_prefix=(rel_prefix or None),
            download_images=True,
            download_episode_thumbs=False,
            auto_refresh_index=True,
        )
        default_msg = (
            f"已自动排队 TMDB 后台补全缺失 NFO（仅范围：{rel_prefix}）"
            if rel_prefix
            else "已自动排队 TMDB 后台补全缺失 NFO"
        )
        return {
            "queued": bool(res.get("ok")),
            "job_id": res.get("job_id"),
            "dir_prefix": rel_prefix,
            "reused": bool(res.get("reused")),
            "message": str(res.get("message") or default_msg),
        }
    except Exception as exc:
        logger.warning("迁移后自动排队 TMDB 补全缺失 NFO 失败: %s", exc)
        return {
            "queued": False,
            "job_id": None,
            "dir_prefix": rel_prefix,
            "message": f"自动排队 TMDB 补全失败：{exc}",
        }


def _plan_import_metadata_items(
    *,
    all_meta: list[tuple[Path, str, int]],
    target_snap: _TargetStrmSnapshot,
    best_strip: str,
    best_prepend: str,
    only_matched_strm_dirs: bool,
    overwrite_existing: bool,
    effective_action: str,
    collect_plan_paths: bool = False,
    dst_root: Path | None = None,
    cancel_ev: threading.Event | None = None,
) -> dict[str, Any]:
    """统一执行模式 2 元数据过滤、剧集父目录/附属子目录命中、已有文件 O(1) 判重与未命中目录归因。"""
    direct_dirs = target_snap.direct_strm_dirs
    show_parents = target_snap.show_parent_dirs
    has_any_target_strm = bool(direct_dirs)

    counts: dict[str, int] = {
        "scanned": len(all_meta),
        "will_import": 0,
        "nfo_count": 0,
        "image_count": 0,
        "subtitle_count": 0,
        "other_meta_count": 0,
        "show_parent_matched_count": 0,
        "companion_subdir_matched_count": 0,
        "skipped_existing": 0,
        "skipped_unmatched_dir": 0,
        "total_bytes": 0,
        "missing_nfo_dirs": 0,
        "orphan_strm_count": 0,
        "orphan_empty_dirs_count": 0,
    }
    samples: list[dict[str, Any]] = []
    planned_nfo_dirs_key: set[str] = set()
    plan_items: list[tuple[Path, str, int]] = []
    unmatched_prefix_counts: Counter[str] = Counter()
    unmatched_prefix_sample_dir: dict[str, str] = {}
    unmatched_dir_samples: list[dict[str, str]] = []
    unmatched_dir_seen: set[str] = set()
    # 缓存目标父目录的边界校验结果（零重复 resolve，每目录仅校验一次）
    validated_dst_parents: dict[str, bool] = {}

    for idx_i, (src_fp, rel, fsize) in enumerate(all_meta):
        if cancel_ev is not None and (idx_i & 1023) == 0 and cancel_ev.is_set():
            raise _PreviewCancelledError()

        mapped_rel = _map_rel_path(rel, best_strip, best_prepend)
        if not _validate_safe_mapped_rel(mapped_rel):
            counts["skipped_unmatched_dir"] += 1
            continue

        mapped_parent = posixpath_dirname(mapped_rel)
        dst_parent_key = _norm_dir_key(mapped_parent)
        match_kind = "all"

        if only_matched_strm_dirs:
            if not has_any_target_strm:
                allowed = False
                match_kind = "unmatched"
            else:
                allowed, match_kind = _is_allowed_metadata_target_dir(
                    dst_parent_key,
                    direct_dirs,
                    show_parents,
                )
            if not allowed:
                counts["skipped_unmatched_dir"] += 1
                src_dir = posixpath_dirname(rel)
                bucket = _extract_unmatched_prefix_bucket(src_dir)
                unmatched_prefix_counts[bucket] += 1
                if bucket not in unmatched_prefix_sample_dir:
                    unmatched_prefix_sample_dir[bucket] = src_dir or "(根目录)"
                src_dir_key = _norm_dir_key(src_dir)
                if len(unmatched_dir_samples) < _MAX_UNMATCHED_SAMPLES and src_dir_key not in unmatched_dir_seen:
                    unmatched_dir_seen.add(src_dir_key)
                    unmatched_dir_samples.append(
                        {
                            "source_dir": src_dir or "(根目录)",
                            "mapped_dir": mapped_parent or "(根目录)",
                            "sample_file": rel.rsplit("/", 1)[-1],
                        }
                    )
                continue

        canonical_rel = _resolve_canonical_target_rel(mapped_rel, target_snap.dir_rel_by_key)
        canonical_parent = posixpath_dirname(canonical_rel)
        canonical_parent_key = _norm_dir_key(canonical_parent)

        if dst_root is not None:
            parent_ok = validated_dst_parents.get(canonical_parent_key)
            if parent_ok is None:
                try:
                    p_abs = (dst_root / Path(canonical_parent)).resolve() if canonical_parent else dst_root
                    parent_ok = (p_abs == dst_root) or is_path_within(p_abs, dst_root, strict_child=True)
                except OSError:
                    parent_ok = False
                validated_dst_parents[canonical_parent_key] = parent_ok
            if not parent_ok:
                counts["skipped_unmatched_dir"] += 1
                continue

        fname = canonical_rel.rsplit("/", 1)[-1]
        if not overwrite_existing:
            existing_set = target_snap.existing_files_by_dir.get(canonical_parent_key)
            if existing_set and _norm_dir_key(fname) in existing_set:
                counts["skipped_existing"] += 1
                continue

        counts["will_import"] += 1
        counts["total_bytes"] += fsize
        if match_kind == "show_parent":
            counts["show_parent_matched_count"] += 1
        elif match_kind == "companion_subdir":
            counts["companion_subdir_matched_count"] += 1

        low_name = fname.lower()
        dot_idx = low_name.rfind(".")
        ext = low_name[dot_idx:] if dot_idx > 0 else ""
        if ext == ".nfo":
            counts["nfo_count"] += 1
            planned_nfo_dirs_key.add(canonical_parent_key)
        elif ext in _METADATA_IMAGE_EXTS:
            counts["image_count"] += 1
        elif ext in _METADATA_SUBTITLE_EXTS:
            counts["subtitle_count"] += 1
        else:
            counts["other_meta_count"] += 1

        if collect_plan_paths:
            plan_items.append((src_fp, canonical_rel, fsize))

        if len(samples) < _MAX_PREVIEW_SAMPLES:
            samples.append(
                {
                    "source_rel": rel,
                    "target_rel": canonical_rel,
                    "size_bytes": fsize,
                    "action": effective_action,
                    "match_kind": match_kind,
                }
            )

    unmatched_top_prefixes = [
        {
            "prefix": pref,
            "count": int(cnt),
            "sample_dir": unmatched_prefix_sample_dir.get(pref, ""),
        }
        for pref, cnt in unmatched_prefix_counts.most_common(_MAX_UNMATCHED_PREFIXES)
    ]

    return {
        "counts": counts,
        "samples": samples,
        "planned_nfo_dirs_key": planned_nfo_dirs_key,
        "plan_items": plan_items,
        "unmatched_top_prefixes": unmatched_top_prefixes,
        "unmatched_dir_samples": unmatched_dir_samples,
    }


def _smooth_stage_percent(base: int, span: int, count: int, half_point: float) -> int:
    if count <= 0:
        return base
    return min(base + span, base + int(span * (1.0 - 1.0 / (1.0 + (count / max(1.0, half_point))))))


def preview_platform_strm_migration(
    db: Session | None = None,
    *,
    request: Request | None = None,
    mode: str,
    source_dir: str | None = None,
    target_dir: str | None = None,
    account_ids: list[int] | None = None,
    strip_prefix: str | None = None,
    prepend_prefix: str | None = None,
    only_matched_strm_dirs: bool = True,
    overwrite_existing: bool = False,
    transfer_mode: str = "auto",
    auto_queue_missing_nfo: bool = True,
    prune_orphan_strm: bool = False,
    preloaded_prefix_url: str | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_ev: threading.Event | None = None,
) -> dict[str, Any]:
    """预演分析（Dry-Run，零写盘、零删文件，短会话读缓存后立即释放 DB 连接再执行高速单趟磁盘扫描）。"""
    strm = _facade()

    def _emit_progress(**payload: Any) -> None:
        if progress_cb is not None:
            progress_cb(payload)

    def _load_db_inputs(
        sdb: Session,
    ) -> tuple[dict[str, Any], str, _CacheMatchIndex | None, bool, tuple[bool, str]]:
        loaded_cfg = strm.load_effective_strm_config(sdb)
        loaded_prefix = str(preloaded_prefix_url or "").strip()
        loaded_idx: _CacheMatchIndex | None = None
        need_cache = (mode == "rewrite_strm") or bool(prune_orphan_strm)
        if need_cache:
            if not loaded_prefix:
                loaded_prefix = (
                    strm.ensure_strm_prefix_url(sdb, request, persist_if_empty=False)
                    or str(loaded_cfg.get("strm_prefix_url") or "").strip()
                )
            eff_m = strm._normalize_strm_mode(loaded_cfg.get("strm_mode"))
            loaded_idx = _build_cache_match_index(sdb, loaded_cfg, account_ids=account_ids, mode=eff_m)
        tmdb_ok = _is_tmdb_configured_for_backfill(sdb)
        prune_guard = (
            _check_orphan_prune_guard(sdb, account_ids=account_ids, cache_idx=loaded_idx)
            if prune_orphan_strm
            else (False, "")
        )
        return loaded_cfg, loaded_prefix, loaded_idx, tmdb_ok, prune_guard

    if db is not None:
        cfg, loaded_prefix, loaded_idx, tmdb_configured, (prune_allowed, prune_guard_reason) = _load_db_inputs(db)
    else:
        with SessionLocal() as short_db:
            cfg, loaded_prefix, loaded_idx, tmdb_configured, (prune_allowed, prune_guard_reason) = _load_db_inputs(short_db)
    eff_strm_root = str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm"
    eff_strm_root_path = Path(eff_strm_root).resolve()

    if mode == "rewrite_strm":
        target_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        writable = _check_dir_writable(target_path)
        prefix_url = loaded_prefix
        if not prefix_url:
            raise bad_request("STRM_PREFIX_INVALID", "请先在「STRM 开关与配置」中设置有效的 STRM 前缀 URL")
        eff_mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
        dl2_drives = cfg.get("dl2_strm_drives")
        url_token = str(cfg.get("dl2_url_token") or "").strip() or None
        embed_anchor = bool(cfg.get("strm_embed_fid_anchor", True)) and eff_mode == "independent"

        cache_idx = loaded_idx if loaded_idx is not None else _CacheMatchIndex()
        backfill_rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root_path)
        tmdb_backfill_eligible = backfill_rel_prefix is not None

        _emit_progress(
            stage="scanning_target",
            stage_index=1,
            percent=8,
            message="阶段 1/3：正在高速扫描目标目录 .strm 文件...",
        )

        disk_entries: list[tuple[Path, str, str]] = []
        source_dist: Counter[str] = Counter()

        def _on_rewrite_scan(s_dirs: int, s_strm: int) -> None:
            _emit_progress(
                stage="scanning_target",
                stage_index=1,
                percent=_smooth_stage_percent(8, 46, s_strm, 6000.0),
                scanned_target_dirs=s_dirs,
                scanned_target_strm=s_strm,
                message=f"阶段 1/3：已扫描 {s_dirs} 个目录，发现 {s_strm} 个 .strm 文件...",
            )

        for fp, rel in _iter_disk_strm_files(target_path, progress_cb=_on_rewrite_scan, cancel_ev=cancel_ev):
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                    first_line = fh.readline().rstrip("\r\n").strip()
            except OSError as exc:
                logger.debug("read strm preview skipped path=%s err=%s", fp, exc)
                first_line = ""
            disk_entries.append((fp, rel, first_line))
            source_dist[classify_strm_source_url(first_line, prefix_url)] += 1

        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()

        _emit_progress(
            stage="scanning_source",
            stage_index=2,
            percent=60,
            scanned_target_strm=len(disk_entries),
            scanned_source_files=len(disk_entries),
            message=f"阶段 2/3：正在对齐 {len(disk_entries)} 个 .strm 与本地网盘目录缓存...",
        )

        sample_rels = [rel for _, rel, _ in disk_entries[:_SAMPLE_ALIGN_LIMIT]]
        best_strip, best_prepend, align_field = _detect_best_strm_alignment(
            sample_rels,
            cache_idx,
            explicit_strip=strip_prefix,
            explicit_prepend=prepend_prefix,
        )

        counts = {
            "scanned": len(disk_entries),
            "will_rewrite": 0,
            "already_migrated": 0,
            "id_direct": 0,
            "path_aligned": 0,
            "url_path": 0,
            "parent_stem": 0,
            "ambiguous": 0,
            "unmatched": 0,
        }
        samples: list[dict[str, str]] = []
        unmatched_samples: list[dict[str, str]] = []

        for idx_i, (_fp, rel, first_line) in enumerate(disk_entries):
            if cancel_ev is not None and (idx_i & 511) == 0 and cancel_ev.is_set():
                raise _PreviewCancelledError()
            strategy, ref = _match_single_strm(
                rel,
                first_line,
                cache_idx,
                strip_prefix=best_strip,
                prepend_prefix=best_prepend,
                align_field=align_field,
            )
            if ref is None:
                counts[strategy] = counts.get(strategy, 0) + 1
                if len(unmatched_samples) < _MAX_UNMATCHED_SAMPLES:
                    unmatched_samples.append({"path": rel, "reason": strategy, "old_url": first_line[:220]})
                continue
            counts[strategy] = counts.get(strategy, 0) + 1
            new_url = _render_target_url(
                ref,
                prefix_url=prefix_url,
                eff_mode=eff_mode,
                dl2_drives=dl2_drives,
                url_token=url_token,
                embed_fid_anchor=embed_anchor,
            )
            if first_line == new_url:
                counts["already_migrated"] += 1
            else:
                counts["will_rewrite"] += 1
                if len(samples) < _MAX_PREVIEW_SAMPLES:
                    samples.append(
                        {
                            "path": rel,
                            "strategy": strategy,
                            "before": first_line[:240],
                            "after": new_url[:240],
                            "account": ref.account_name,
                        }
                    )

        _emit_progress(
            stage="analyzing",
            stage_index=3,
            percent=86,
            message="阶段 3/3：正在核算孤儿 .strm 与缺失 NFO 作品目录...",
        )

        detected_sources = [
            {"key": k, "label": _SOURCE_PLATFORM_LABELS.get(k, k), "count": int(v)}
            for k, v in source_dist.most_common()
        ]
        matched_total = counts["will_rewrite"] + counts["already_migrated"]
        hit_rate = round((matched_total / counts["scanned"] * 100.0), 1) if counts["scanned"] > 0 else 0.0

        orphan_rels: set[str] = set()
        orphan_samples: list[str] = []
        orphan_empty_dirs_count = 0
        if prune_orphan_strm and prune_allowed:
            orphan_list, orphan_empty_dirs_count, orphan_samples = _find_orphan_strm_targets(
                target_path,
                cache_idx=cache_idx,
                explicit_strip=strip_prefix,
                explicit_prepend=prepend_prefix,
            )
            orphan_rels = {rel for _, rel in orphan_list}
        counts["orphan_strm_count"] = len(orphan_rels)
        counts["orphan_empty_dirs_count"] = orphan_empty_dirs_count

        missing_nfo_count, missing_nfo_samples = (
            _collect_missing_nfo_strm_dirs(target_path, excluded_strm_rels=orphan_rels)
            if auto_queue_missing_nfo
            else (0, [])
        )
        counts["missing_nfo_dirs"] = missing_nfo_count

        warning = ""
        if not writable:
            warning = (
                f"目录 {target_path.as_posix()} 当前为只读挂载（:ro），无法直接原地改写 .strm。"
                "建议切换到「从旧目录导入 NFO/海报/字幕」模式无损过渡，或在 Docker Compose 中改为读写挂载后再执行原地改写。"
            )
        elif cache_idx.total_media_items == 0:
            warning = "选定网盘账号的本地目录缓存为 0，请先在网盘账号页完成一次目录缓存扫描后再执行跨平台匹配。"
        elif prune_orphan_strm and not prune_allowed and prune_guard_reason:
            warning = prune_guard_reason

        extra_hints: list[str] = []
        if auto_queue_missing_nfo and missing_nfo_count > 0:
            if not tmdb_backfill_eligible:
                extra_hints.append(
                    f"发现 {missing_nfo_count} 个缺 NFO 目录（当前目录不在生效 STRM 根目录 {eff_strm_root_path.as_posix()} 内，执行后不会自动排队 TMDB 补全）"
                )
            elif tmdb_configured:
                scope_tip = f"（仅范围：{backfill_rel_prefix}）" if backfill_rel_prefix else ""
                extra_hints.append(f"将自动排队 TMDB 补全 {missing_nfo_count} 个缺 NFO 作品目录{scope_tip}")
            else:
                extra_hints.append(f"发现 {missing_nfo_count} 个缺 NFO 作品目录（配置 TMDB API Key 后可自动补全）")
        if prune_orphan_strm and prune_allowed and len(orphan_rels) > 0:
            extra_hints.append(f"将备份并清理 {len(orphan_rels)} 个失联孤儿 .strm（含 {orphan_empty_dirs_count} 个空作品目录）")

        return {
            "ok": True,
            "mode": "rewrite_strm",
            "target_dir": target_path.as_posix(),
            "writable": writable,
            "warning": warning,
            "cache_media_total": cache_idx.total_media_items,
            "tmdb_configured": tmdb_configured,
            "tmdb_backfill_eligible": tmdb_backfill_eligible,
            "tmdb_backfill_dir_prefix": backfill_rel_prefix or "",
            "orphan_prune_allowed": bool(prune_orphan_strm and prune_allowed),
            "orphan_prune_guard_reason": prune_guard_reason if prune_orphan_strm else "",
            "alignment": {
                "strip_prefix": best_strip,
                "prepend_prefix": best_prepend,
                "match_field": align_field,
            },
            "detected_sources": detected_sources,
            "hit_rate_percent": hit_rate,
            "counts": counts,
            "samples": samples,
            "unmatched_samples": unmatched_samples,
            "missing_nfo_samples": missing_nfo_samples,
            "orphan_samples": orphan_samples,
            "embed_fid_anchor": embed_anchor,
            "prefix_url": prefix_url,
            "message": (
                f"扫描 {counts['scanned']} 个 .strm：可改写 {counts['will_rewrite']} 个、已就绪 {counts['already_migrated']} 个"
                f"（命中率 {hit_rate}%，歧义 {counts['ambiguous']}，未匹配 {counts['unmatched']}）"
                + (f"；{'，'.join(extra_hints)}" if extra_hints else "；所有本地 NFO/海报/字幕将 100% 原地保留")
            ),
        }

    if mode == "import_metadata":
        src_path = _validate_allowed_dir(source_dir, field_name="旧平台源目录", must_exist=True)
        dst_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if src_path == dst_path or is_path_within(src_path, dst_path) or is_path_within(dst_path, src_path):
            raise bad_request("STRM_MIGRATE_DIR_OVERLAP", "旧平台源目录与目标 STRM 目录不能相同或相互嵌套")
        dst_writable = _check_dir_writable(dst_path)
        same_fs = False
        try:
            same_fs = os.stat(src_path).st_dev == os.stat(dst_path).st_dev
        except OSError as exc:
            logger.debug("stat st_dev compare skipped err=%s", exc)

        backfill_rel_prefix = _resolve_rel_to_strm_root(dst_path, eff_strm_root_path)
        tmdb_backfill_eligible = backfill_rel_prefix is not None

        _emit_progress(
            stage="scanning_target",
            stage_index=1,
            percent=5,
            message=f"阶段 1/3：正在单趟扫描目标 STRM 目录（{dst_path.as_posix()}）...",
        )

        def _on_target_scan(t_dirs: int, t_strm: int) -> None:
            _emit_progress(
                stage="scanning_target",
                stage_index=1,
                percent=_smooth_stage_percent(5, 30, t_dirs, 800.0),
                scanned_target_dirs=t_dirs,
                scanned_target_strm=t_strm,
                message=f"阶段 1/3：已扫描目标 {t_dirs} 个目录，定位 {t_strm} 个 .strm 文件...",
            )

        target_snap = _scan_target_strm_tree(dst_path, progress_cb=_on_target_scan, cancel_ev=cancel_ev)
        align_target_dirs = set(target_snap.direct_strm_dirs.keys()) | target_snap.show_parent_dirs

        _emit_progress(
            stage="scanning_source",
            stage_index=2,
            percent=38,
            scanned_target_dirs=target_snap.scanned_dirs,
            scanned_target_strm=target_snap.strm_count,
            message=f"阶段 2/3：正在扫描旧平台源目录（{src_path.as_posix()}）中的 NFO/海报/字幕...",
        )

        def _on_source_scan(s_dirs: int, s_files: int) -> None:
            _emit_progress(
                stage="scanning_source",
                stage_index=2,
                percent=_smooth_stage_percent(38, 42, s_files, 15000.0),
                scanned_source_dirs=s_dirs,
                scanned_source_files=s_files,
                message=f"阶段 2/3：已扫描源目录 {s_dirs} 个文件夹，发现 {s_files} 个可导入元数据文件...",
            )

        all_meta = list(
            _iter_importable_metadata_files_fast(src_path, progress_cb=_on_source_scan, cancel_ev=cancel_ev)
        )

        if cancel_ev is not None and cancel_ev.is_set():
            raise _PreviewCancelledError()

        _emit_progress(
            stage="analyzing",
            stage_index=3,
            percent=84,
            scanned_source_files=len(all_meta),
            message=f"阶段 3/3：正在对 {len(all_meta)} 个元数据文件计算 0/1/2 级目录对齐与跳过归因...",
        )

        sample_src_dirs = _stratified_sample_dirs(
            (posixpath_dirname(rel) for _, rel, _ in all_meta),
            limit=_ALIGN_META_SAMPLE_LIMIT,
        )
        best_strip, best_prepend = _detect_best_metadata_dir_alignment(
            sample_src_dirs,
            align_target_dirs,
            dst_path,
            source_name=src_path.name,
            explicit_strip=strip_prefix,
            explicit_prepend=prepend_prefix,
            target_orig_dirs=target_snap.direct_strm_dirs.values(),
        )

        effective_action = "hardlink" if (transfer_mode == "auto" and same_fs) else "copy"
        planned = _plan_import_metadata_items(
            all_meta=all_meta,
            target_snap=target_snap,
            best_strip=best_strip,
            best_prepend=best_prepend,
            only_matched_strm_dirs=only_matched_strm_dirs,
            overwrite_existing=overwrite_existing,
            effective_action=effective_action,
            collect_plan_paths=False,
            dst_root=dst_path,
            cancel_ev=cancel_ev,
        )
        counts = planned["counts"]
        samples = planned["samples"]
        planned_nfo_dirs_key = planned["planned_nfo_dirs_key"]
        unmatched_top_prefixes = planned["unmatched_top_prefixes"]
        unmatched_dir_samples = planned["unmatched_dir_samples"]

        _emit_progress(
            stage="analyzing",
            stage_index=3,
            percent=94,
            message="阶段 3/3：正在核算孤儿 .strm 与导入后缺失 NFO 目录...",
        )

        orphan_rels: set[str] = set()
        orphan_samples: list[str] = []
        orphan_empty_dirs_count = 0
        if prune_orphan_strm and prune_allowed and loaded_idx is not None:
            orphan_list, orphan_empty_dirs_count, orphan_samples = _find_orphan_strm_targets(
                dst_path,
                cache_idx=loaded_idx,
                explicit_strip=None,
                explicit_prepend=None,
            )
            orphan_rels = {rel for _, rel in orphan_list}
        counts["orphan_strm_count"] = len(orphan_rels)
        counts["orphan_empty_dirs_count"] = orphan_empty_dirs_count

        missing_nfo_count, missing_nfo_samples = (
            _compute_missing_nfo_from_snapshot(
                target_snap,
                planned_import_nfo_dirs_key=planned_nfo_dirs_key,
                excluded_strm_rels=orphan_rels,
            )
            if auto_queue_missing_nfo
            else (0, [])
        )
        counts["missing_nfo_dirs"] = missing_nfo_count

        warning = ""
        if not dst_writable:
            warning = f"目标 STRM 目录 {dst_path.as_posix()} 不可写，请检查容器挂载权限。"
        elif only_matched_strm_dirs and not target_snap.direct_strm_dirs:
            warning = f"目标目录 {dst_path.as_posix()} 中尚未检测到 .strm 文件，请先完成一次 STRM 同步，或取消勾选「仅导入目标已有 .strm 的作品目录」。"
        elif prune_orphan_strm and not prune_allowed and prune_guard_reason:
            warning = prune_guard_reason

        extra_hints = []
        if auto_queue_missing_nfo and missing_nfo_count > 0:
            if not tmdb_backfill_eligible:
                extra_hints.append(
                    f"导入后仍有 {missing_nfo_count} 个缺 NFO 目录（目标不在当前 STRM 根目录 {eff_strm_root_path.as_posix()} 内，执行后不会自动排队 TMDB 补全）"
                )
            elif tmdb_configured:
                scope_tip = f"（仅范围：{backfill_rel_prefix}）" if backfill_rel_prefix else ""
                extra_hints.append(f"导入后将自动排队 TMDB 补全 {missing_nfo_count} 个缺 NFO 作品目录{scope_tip}")
            else:
                extra_hints.append(f"导入后仍有 {missing_nfo_count} 个缺 NFO 作品目录（配置 TMDB 后可自动补全）")
        if prune_orphan_strm and prune_allowed and len(orphan_rels) > 0:
            extra_hints.append(f"将备份并清理目标目录 {len(orphan_rels)} 个失联孤儿 .strm（含 {orphan_empty_dirs_count} 个空目录）")

        tv_companion_note = ""
        if counts["show_parent_matched_count"] or counts["companion_subdir_matched_count"]:
            tv_companion_note = (
                f"，含剧集父目录 {counts['show_parent_matched_count']} / 附属子目录 {counts['companion_subdir_matched_count']}"
            )

        return {
            "ok": True,
            "mode": "import_metadata",
            "source_dir": src_path.as_posix(),
            "target_dir": dst_path.as_posix(),
            "writable": dst_writable,
            "same_filesystem": same_fs,
            "effective_action": effective_action,
            "tmdb_configured": tmdb_configured,
            "tmdb_backfill_eligible": tmdb_backfill_eligible,
            "tmdb_backfill_dir_prefix": backfill_rel_prefix or "",
            "orphan_prune_allowed": bool(prune_orphan_strm and prune_allowed),
            "orphan_prune_guard_reason": prune_guard_reason if prune_orphan_strm else "",
            "warning": warning,
            "alignment": {
                "strip_prefix": best_strip,
                "prepend_prefix": best_prepend,
            },
            "target_strm_dir_count": len(target_snap.direct_strm_dirs),
            "counts": counts,
            "samples": samples,
            "unmatched_top_prefixes": unmatched_top_prefixes,
            "unmatched_dir_samples": unmatched_dir_samples,
            "missing_nfo_samples": missing_nfo_samples,
            "orphan_samples": orphan_samples,
            "message": (
                f"发现 {counts['scanned']} 个本地元数据文件：待导入 {counts['will_import']} 个"
                f"（NFO {counts['nfo_count']} / 图片 {counts['image_count']} / 字幕 {counts['subtitle_count']}{tv_companion_note}），"
                f"跳过已存在 {counts['skipped_existing']} 个、无对应 STRM 目录 {counts['skipped_unmatched_dir']} 个"
                f"（方式：{'同卷零空间硬链接' if effective_action == 'hardlink' else '跨卷差量复制'}，源目录严格只读）"
                + (f"；{'，'.join(extra_hints)}" if extra_hints else "")
            ),
        }

    raise bad_request("STRM_MIGRATE_DIR_INVALID", f"不支持的迁移模式：{mode}")


def _public_preview_job(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    started = float(job.get("_started_mono") or 0.0)
    finished = float(job.get("_finished_mono") or 0.0)
    if started > 0:
        elapsed = max(0.0, (finished if finished > 0 else time.monotonic()) - started)
        out["elapsed_sec"] = round(elapsed, 1)
    else:
        out["elapsed_sec"] = 0.0
    return out


def _update_preview_job(job_id: str, **updates: Any) -> None:
    with _PREVIEW_JOBS_LOCK:
        job = _PREVIEW_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = _now_utc_z()
        if updates.get("finished") and not job.get("_finished_mono"):
            job["_finished_mono"] = time.monotonic()


def _prune_old_preview_jobs_locked() -> None:
    if len(_PREVIEW_JOBS) <= _MAX_RETAINED_PREVIEW_JOBS:
        return
    finished = [
        (jid, float(item.get("_started_mono") or 0.0))
        for jid, item in _PREVIEW_JOBS.items()
        if item.get("finished")
    ]
    finished.sort(key=lambda pair: pair[1])
    for jid, _ in finished[: max(0, len(_PREVIEW_JOBS) - _MAX_RETAINED_PREVIEW_JOBS)]:
        _PREVIEW_JOBS.pop(jid, None)
        _PREVIEW_CANCEL_EVENTS.pop(jid, None)


def submit_platform_strm_preview_job(
    db: Session | None = None,
    *,
    request: Request | None = None,
    mode: str,
    source_dir: str | None = None,
    target_dir: str | None = None,
    account_ids: list[int] | None = None,
    strip_prefix: str | None = None,
    prepend_prefix: str | None = None,
    only_matched_strm_dirs: bool = True,
    overwrite_existing: bool = False,
    transfer_mode: str = "auto",
    auto_queue_missing_nfo: bool = True,
    prune_orphan_strm: bool = False,
) -> dict[str, Any]:
    """提交后台异步预演分析任务（统一归口 BackgroundJobManager，支持实时进度轮询、取消与刷新页自动续传）。"""
    strm = _facade()

    def _read_cfg_and_prefix(sdb: Session) -> tuple[dict[str, Any], str]:
        loaded_cfg = strm.load_effective_strm_config(sdb)
        loaded_prefix = ""
        if mode == "rewrite_strm":
            loaded_prefix = (
                strm.ensure_strm_prefix_url(sdb, request, persist_if_empty=False)
                or str(loaded_cfg.get("strm_prefix_url") or "").strip()
            )
        return loaded_cfg, loaded_prefix

    if db is not None:
        cfg, prefix_url = _read_cfg_and_prefix(db)
    else:
        with SessionLocal() as short_db:
            cfg, prefix_url = _read_cfg_and_prefix(short_db)
    eff_strm_root = str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm"

    if mode == "rewrite_strm":
        target_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if not prefix_url:
            raise bad_request("STRM_PREFIX_INVALID", "请先在「STRM 开关与配置」中设置有效的 STRM 前缀 URL")
        src_str = ""
        dst_str = target_path.as_posix()
    elif mode == "import_metadata":
        src_path = _validate_allowed_dir(source_dir, field_name="旧平台源目录", must_exist=True)
        dst_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if src_path == dst_path or is_path_within(src_path, dst_path) or is_path_within(dst_path, src_path):
            raise bad_request("STRM_MIGRATE_DIR_OVERLAP", "旧平台源目录与目标 STRM 目录不能相同或相互嵌套")
        src_str = src_path.as_posix()
        dst_str = dst_path.as_posix()
        prefix_url = ""
    else:
        raise bad_request("STRM_MIGRATE_DIR_INVALID", f"不支持的迁移模式：{mode}")

    norm_acc_ids = sorted(int(x) for x in (account_ids or []))
    public_params = {
        "mode": mode,
        "source_dir": src_str,
        "target_dir": dst_str,
        "account_ids": norm_acc_ids,
        "strip_prefix": str(strip_prefix or "").strip(),
        "prepend_prefix": str(prepend_prefix or "").strip(),
        "only_matched_strm_dirs": bool(only_matched_strm_dirs),
        "overwrite_existing": bool(overwrite_existing),
        "transfer_mode": str(transfer_mode or "auto"),
        "auto_queue_missing_nfo": bool(auto_queue_missing_nfo),
        "prune_orphan_strm": bool(prune_orphan_strm),
    }
    params_sig = json.dumps(public_params, sort_keys=True, ensure_ascii=False)
    superseded_ids: list[str] = []

    with _PREVIEW_JOBS_LOCK:
        for existing in _PREVIEW_JOBS.values():
            if existing.get("finished"):
                continue
            if existing.get("_params_sig") == params_sig:
                return {
                    "ok": True,
                    "reused": True,
                    "job_id": existing["job_id"],
                    "job": _public_preview_job(existing),
                    "message": "相同参数的预演分析正在进行中，已自动接续进度",
                }
            # 参数已变更：平滑取消旧预演，排队新预演
            old_id = str(existing["job_id"])
            old_ev = _PREVIEW_CANCEL_EVENTS.get(old_id)
            if old_ev is not None:
                old_ev.set()
            existing["cancel_requested"] = True
            existing["message"] = "已发起新预演参数，正在取消旧预演..."
            existing["updated_at"] = _now_utc_z()
            superseded_ids.append(old_id)

        job_id = uuid.uuid4().hex
        cancel_ev = threading.Event()
        now_iso = _now_utc_z()
        job_state: dict[str, Any] = {
            "job_id": job_id,
            "mode": mode,
            "status": "queued",
            "stage": "queued",
            "stage_index": 0,
            "stage_total": 3,
            "percent": 2,
            "finished": False,
            "cancelled": False,
            "cancel_requested": False,
            "scanned_target_dirs": 0,
            "scanned_target_strm": 0,
            "scanned_source_dirs": 0,
            "scanned_source_files": 0,
            "message": "预演分析已提交，准备开始扫描...",
            "error": None,
            "result": None,
            "params": public_params,
            "created_at": now_iso,
            "updated_at": now_iso,
            "_started_mono": time.monotonic(),
            "_finished_mono": 0.0,
            "_params_sig": params_sig,
        }
        _PREVIEW_JOBS[job_id] = job_state
        _PREVIEW_CANCEL_EVENTS[job_id] = cancel_ev
        _prune_old_preview_jobs_locked()
        snap = _public_preview_job(job_state)

    for old_id in superseded_ids:
        background_job_manager.cancel("strm_platform_preview", old_id, message="已被新预演请求替代")

    worker_params = dict(public_params)
    worker_params["prefix_url"] = prefix_url

    def _on_queued_cancel() -> None:
        cancel_ev.set()
        with _PREVIEW_JOBS_LOCK:
            cur = _PREVIEW_JOBS.get(job_id)
            if cur is not None and not cur.get("finished"):
                cur["status"] = "cancelled"
                cur["stage"] = "cancelled"
                cur["cancelled"] = True
                cur["cancel_requested"] = True
                cur["finished"] = True
                cur["message"] = "预演任务在排队阶段已取消"
                cur["updated_at"] = _now_utc_z()
                cur["_finished_mono"] = time.monotonic()
            _PREVIEW_CANCEL_EVENTS.pop(job_id, None)

    try:
        background_job_manager.submit(
            "strm_platform_preview",
            lambda ctx: _run_platform_preview_job(job_id, worker_params, cancel_ev, ctx),
            name="跨平台 STRM 匹配预演" if mode == "rewrite_strm" else "旧平台元数据目录对齐预演",
            max_concurrency=1,
            stoppable=True,
            job_id=job_id,
            cancel_event=cancel_ev,
            on_cancel=_on_queued_cancel,
        )
    except Exception as exc:
        with _PREVIEW_JOBS_LOCK:
            cur = _PREVIEW_JOBS.get(job_id)
            if cur is not None:
                cur["status"] = "failed"
                cur["stage"] = "failed"
                cur["finished"] = True
                cur["error"] = str(exc)[:400]
                cur["message"] = f"预演任务提交失败：{exc}"
                cur["updated_at"] = _now_utc_z()
                cur["_finished_mono"] = time.monotonic()
            _PREVIEW_CANCEL_EVENTS.pop(job_id, None)
        raise

    return {"ok": True, "reused": False, "job_id": job_id, "job": snap, "message": "预演任务已启动"}


def _run_platform_preview_job(
    job_id: str,
    params: dict[str, Any],
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    def _on_progress(update: dict[str, Any]) -> None:
        if cancel_ev.is_set() or ctx.cancelled:
            raise _PreviewCancelledError()
        _update_preview_job(job_id, status="running", **update)
        ctx.update(
            stage=str(update.get("stage") or "running"),
            message=str(update.get("message") or ""),
        )

    try:
        if cancel_ev.is_set() or ctx.cancelled:
            raise _PreviewCancelledError()
        _update_preview_job(job_id, status="running", stage="scanning_target", stage_index=1, percent=4)
        res = preview_platform_strm_migration(
            None,
            mode=str(params["mode"]),
            source_dir=params.get("source_dir") or None,
            target_dir=params.get("target_dir") or None,
            account_ids=params.get("account_ids") or None,
            strip_prefix=params.get("strip_prefix") or None,
            prepend_prefix=params.get("prepend_prefix") or None,
            only_matched_strm_dirs=bool(params.get("only_matched_strm_dirs", True)),
            overwrite_existing=bool(params.get("overwrite_existing", False)),
            transfer_mode=str(params.get("transfer_mode") or "auto"),
            auto_queue_missing_nfo=bool(params.get("auto_queue_missing_nfo", True)),
            prune_orphan_strm=bool(params.get("prune_orphan_strm", False)),
            preloaded_prefix_url=params.get("prefix_url") or None,
            progress_cb=_on_progress,
            cancel_ev=cancel_ev,
        )
        if cancel_ev.is_set() or ctx.cancelled:
            raise _PreviewCancelledError()
        _update_preview_job(
            job_id,
            status="completed",
            stage="completed",
            stage_index=3,
            percent=100,
            finished=True,
            cancelled=False,
            result=res,
            message=str(res.get("message") or "预演分析完成"),
        )
        return {"ok": True, "job_id": job_id}
    except _PreviewCancelledError:
        _update_preview_job(
            job_id,
            status="cancelled",
            stage="cancelled",
            finished=True,
            cancelled=True,
            cancel_requested=True,
            message="已取消预演分析",
        )
        return {"ok": True, "job_id": job_id, "cancelled": True}
    except Exception as exc:
        logger.warning("跨平台迁移异步预演失败 job_id=%s err=%s", job_id, exc)
        _update_preview_job(
            job_id,
            status="failed",
            stage="failed",
            finished=True,
            error=str(exc)[:400],
            message=f"预演分析失败：{exc}",
        )
        return {"ok": False, "job_id": job_id, "error": str(exc)[:400]}
    finally:
        with _PREVIEW_JOBS_LOCK:
            _PREVIEW_CANCEL_EVENTS.pop(job_id, None)


def get_platform_strm_preview_job(job_id: str) -> dict[str, Any]:
    with _PREVIEW_JOBS_LOCK:
        job = _PREVIEW_JOBS.get(job_id)
        if not job:
            raise not_found("STRM_MIGRATE_PREVIEW_JOB_NOT_FOUND", "未找到指定的跨平台迁移预演任务")
        snap = _public_preview_job(job)
    return {"ok": True, "job": snap}


def get_active_platform_strm_preview_job(mode: str | None = None) -> dict[str, Any]:
    """查询当前运行中或最近一次预演任务（支持页面中途刷新自动接续进度条，以及完成后刷新恢复预演结果）。"""
    clean_mode = str(mode or "").strip() or None
    with _PREVIEW_JOBS_LOCK:
        running = None
        latest = None
        latest_ts = -1.0
        latest_by_mode: dict[str, dict[str, Any] | None] = {
            "rewrite_strm": None,
            "import_metadata": None,
        }
        latest_mode_ts: dict[str, float] = {"rewrite_strm": -1.0, "import_metadata": -1.0}

        for item in _PREVIEW_JOBS.values():
            item_mode = str(item.get("mode") or "")
            ts = float(item.get("_started_mono") or 0.0)
            if item_mode in latest_by_mode and item.get("status") == "completed" and item.get("result"):
                if ts >= latest_mode_ts[item_mode]:
                    latest_mode_ts[item_mode] = ts
                    latest_by_mode[item_mode] = _public_preview_job(item)

            if clean_mode and item_mode != clean_mode:
                continue
            if not item.get("finished"):
                running = _public_preview_job(item)
            elif ts >= latest_ts:
                latest_ts = ts
                latest = _public_preview_job(item)

    return {
        "ok": True,
        "job": running or latest,
        "latest_by_mode": latest_by_mode,
    }


def cancel_platform_strm_preview_job(job_id: str) -> dict[str, Any]:
    with _PREVIEW_JOBS_LOCK:
        job = _PREVIEW_JOBS.get(job_id)
        if not job:
            raise not_found("STRM_MIGRATE_PREVIEW_JOB_NOT_FOUND", "未找到指定的跨平台迁移预演任务")
        if job.get("finished"):
            return {"ok": True, "job": _public_preview_job(job), "message": "预演任务已结束"}
        ev = _PREVIEW_CANCEL_EVENTS.get(job_id)
        if ev is not None:
            ev.set()
        job["cancel_requested"] = True
        job["message"] = "正在取消预演分析..."
        job["updated_at"] = _now_utc_z()
        snap = _public_preview_job(job)
    background_job_manager.cancel(
        "strm_platform_preview",
        job_id,
        message="用户主动取消预演分析",
    )
    return {"ok": True, "job": snap, "message": "已请求取消预演分析"}


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    started = float(job.get("_started_mono") or 0.0)
    finished = float(job.get("_finished_mono") or 0.0)
    if started > 0:
        elapsed = max(0.0, (finished if finished > 0 else time.monotonic()) - started)
        out["elapsed_sec"] = round(elapsed, 1)
        done = int(job.get("done") or 0)
        total = int(job.get("total") or 0)
        if elapsed >= 0.5 and done > 0:
            rate = done / elapsed
            out["rate_per_sec"] = round(rate, 1)
            if total > done and not job.get("finished"):
                out["eta_seconds"] = max(1, int((total - done) / max(rate, 0.1)))
            else:
                out["eta_seconds"] = 0
        else:
            out["rate_per_sec"] = 0.0
            out["eta_seconds"] = None
    return out


def _update_job(job_id: str, **updates: Any) -> None:
    with _MIGRATE_JOBS_LOCK:
        job = _MIGRATE_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = _now_utc_z()
        if updates.get("finished") and not job.get("_finished_mono"):
            job["_finished_mono"] = time.monotonic()


def _prune_old_jobs_locked() -> None:
    if len(_MIGRATE_JOBS) <= _MAX_RETAINED_JOBS:
        return
    finished = [
        (jid, float(item.get("_started_mono") or 0.0))
        for jid, item in _MIGRATE_JOBS.items()
        if item.get("finished")
    ]
    finished.sort(key=lambda pair: pair[1])
    for jid, _ in finished[: max(0, len(_MIGRATE_JOBS) - _MAX_RETAINED_JOBS)]:
        _MIGRATE_JOBS.pop(jid, None)
        _MIGRATE_CANCEL_EVENTS.pop(jid, None)


def get_active_platform_migrate_job() -> dict[str, Any]:
    with _MIGRATE_JOBS_LOCK:
        running = None
        latest = None
        latest_ts = -1.0
        for item in _MIGRATE_JOBS.values():
            if not item.get("finished"):
                running = _public_job(item)
                break
            ts = float(item.get("_started_mono") or 0.0)
            if ts >= latest_ts:
                latest_ts = ts
                latest = _public_job(item)
    return {
        "ok": True,
        "job": running or latest,
        "backups": list_platform_migrate_backups(),
    }


def pause_platform_migrate_job(job_id: str) -> dict[str, Any]:
    with _MIGRATE_JOBS_LOCK:
        job = _MIGRATE_JOBS.get(job_id)
        if not job:
            raise not_found("STRM_MIGRATE_JOB_NOT_FOUND", "未找到指定的跨平台迁移任务")
        if job.get("finished"):
            return {"ok": True, "job": _public_job(job), "message": "迁移任务已结束"}
        ev = _MIGRATE_CANCEL_EVENTS.get(job_id)
        if ev is not None:
            ev.set()
        job["cancel_requested"] = True
        job["message"] = "正在安全暂停（已完成文件安全保留）..."
        job["updated_at"] = _now_utc_z()
        snap = _public_job(job)
    background_job_manager.cancel(
        "strm_platform_migrate",
        job_id,
        message="已请求安全暂停，当前文件完成后立即停止",
    )
    return {"ok": True, "job": snap, "message": "已请求安全暂停，当前文件完成后立即停止"}


def submit_platform_strm_migrate_job(
    db: Session,
    *,
    request: Request | None = None,
    mode: str,
    source_dir: str | None = None,
    target_dir: str | None = None,
    account_ids: list[int] | None = None,
    strip_prefix: str | None = None,
    prepend_prefix: str | None = None,
    only_matched_strm_dirs: bool = True,
    overwrite_existing: bool = False,
    transfer_mode: str = "auto",
    backup: bool = True,
    auto_queue_missing_nfo: bool = True,
    prune_orphan_strm: bool = False,
) -> dict[str, Any]:
    """提交后台异步跨平台迁移作业（单飞防并发写盘冲突）。"""
    strm = _facade()
    cfg = strm.load_effective_strm_config(db)
    eff_strm_root = str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm"

    if mode == "rewrite_strm":
        target_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if not _check_dir_writable(target_path):
            raise bad_request(
                "STRM_MIGRATE_DIR_READONLY",
                f"目录 {target_path.as_posix()} 为只读挂载，无法原地改写 .strm（建议改用模式 2 只读导入 NFO/海报）",
            )
        prefix_url = strm.ensure_strm_prefix_url(db, request, persist_if_empty=False) or str(cfg.get("strm_prefix_url") or "").strip()
        if not prefix_url:
            raise bad_request("STRM_PREFIX_INVALID", "请先在「STRM 开关与配置」中设置有效的 STRM 前缀 URL")
        src_str = ""
        dst_str = target_path.as_posix()
    elif mode == "import_metadata":
        src_path = _validate_allowed_dir(source_dir, field_name="旧平台源目录", must_exist=True)
        dst_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        if src_path == dst_path or is_path_within(src_path, dst_path) or is_path_within(dst_path, src_path):
            raise bad_request("STRM_MIGRATE_DIR_OVERLAP", "旧平台源目录与目标 STRM 目录不能相同或相互嵌套")
        if not _check_dir_writable(dst_path):
            raise bad_request("STRM_MIGRATE_DIR_READONLY", f"目标 STRM 目录 {dst_path.as_posix()} 不可写")
        prefix_url = ""
        src_str = src_path.as_posix()
        dst_str = dst_path.as_posix()
    else:
        raise bad_request("STRM_MIGRATE_DIR_INVALID", f"不支持的迁移模式：{mode}")

    with _MIGRATE_JOBS_LOCK:
        for existing in _MIGRATE_JOBS.values():
            if not existing.get("finished"):
                return {
                    "ok": True,
                    "reused": True,
                    "job_id": existing["job_id"],
                    "job": _public_job(existing),
                    "message": "已有迁移任务正在后台执行，已自动接续进度",
                }
        job_id = uuid.uuid4().hex
        cancel_ev = threading.Event()
        now_iso = _now_utc_z()
        job_state: dict[str, Any] = {
            "job_id": job_id,
            "mode": mode,
            "source_dir": src_str,
            "target_dir": dst_str,
            "status": "queued",
            "stage": "queued",
            "finished": False,
            "paused": False,
            "cancel_requested": False,
            "done": 0,
            "total": 0,
            "percent": 0,
            "rewritten": 0,
            "already_migrated": 0,
            "copied": 0,
            "hardlinked": 0,
            "skipped": 0,
            "skipped_existing": 0,
            "skipped_unmatched_dir": 0,
            "show_parent_matched_count": 0,
            "companion_subdir_matched_count": 0,
            "unmatched_top_prefixes": [],
            "ambiguous": 0,
            "unmatched": 0,
            "failed": 0,
            "bytes_transferred": 0,
            "pruned_orphans": 0,
            "pruned_sidecars": 0,
            "pruned_dirs": 0,
            "missing_nfo_dirs": 0,
            "tmdb_backfill_queued": False,
            "tmdb_backfill_job_id": None,
            "tmdb_backfill_message": "",
            "backup_filename": None,
            "message": "迁移任务已提交，准备开始...",
            "error": None,
            "created_at": now_iso,
            "updated_at": now_iso,
            "_started_mono": time.monotonic(),
            "_finished_mono": 0.0,
        }
        _MIGRATE_JOBS[job_id] = job_state
        _MIGRATE_CANCEL_EVENTS[job_id] = cancel_ev
        _prune_old_jobs_locked()
        snap = _public_job(job_state)

    params = {
        "mode": mode,
        "source_dir": src_str,
        "target_dir": dst_str,
        "prefix_url": prefix_url,
        "account_ids": list(account_ids or []),
        "strip_prefix": strip_prefix,
        "prepend_prefix": prepend_prefix,
        "only_matched_strm_dirs": bool(only_matched_strm_dirs),
        "overwrite_existing": bool(overwrite_existing),
        "transfer_mode": str(transfer_mode or "auto"),
        "backup": bool(backup),
        "auto_queue_missing_nfo": bool(auto_queue_missing_nfo),
        "prune_orphan_strm": bool(prune_orphan_strm),
    }

    def _on_queued_cancel() -> None:
        cancel_ev.set()
        with _MIGRATE_JOBS_LOCK:
            cur = _MIGRATE_JOBS.get(job_id)
            if cur is not None and not cur.get("finished"):
                cur["status"] = "paused"
                cur["stage"] = "paused"
                cur["paused"] = True
                cur["cancel_requested"] = True
                cur["finished"] = True
                cur["message"] = "迁移任务在排队阶段已安全暂停"
                cur["updated_at"] = _now_utc_z()
                cur["_finished_mono"] = time.monotonic()
            _MIGRATE_CANCEL_EVENTS.pop(job_id, None)

    try:
        background_job_manager.submit(
            "strm_platform_migrate",
            lambda ctx: _run_platform_migrate_job(job_id, params, cancel_ev, ctx),
            name="跨平台 STRM 原地改写" if mode == "rewrite_strm" else "旧平台本地元数据导入",
            max_concurrency=1,
            stoppable=True,
            job_id=job_id,
            cancel_event=cancel_ev,
            on_cancel=_on_queued_cancel,
        )
    except Exception as exc:
        with _MIGRATE_JOBS_LOCK:
            cur = _MIGRATE_JOBS.get(job_id)
            if cur is not None:
                cur["status"] = "failed"
                cur["stage"] = "failed"
                cur["finished"] = True
                cur["error"] = str(exc)[:400]
                cur["message"] = f"迁移任务提交失败：{exc}"
                cur["updated_at"] = _now_utc_z()
                cur["_finished_mono"] = time.monotonic()
            _MIGRATE_CANCEL_EVENTS.pop(job_id, None)
        raise
    return {"ok": True, "reused": False, "job_id": job_id, "job": snap, "message": "迁移任务已启动"}


def _run_platform_migrate_job(
    job_id: str,
    params: dict[str, Any],
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    mode = str(params["mode"])
    try:
        if mode == "rewrite_strm":
            return _execute_rewrite_strm_job(job_id, params, cancel_ev, ctx)
        return _execute_import_metadata_job(job_id, params, cancel_ev, ctx)
    except Exception as exc:
        logger.exception("跨平台 STRM/元数据迁移任务异常 job_id=%s mode=%s", job_id, mode)
        _update_job(
            job_id,
            status="failed",
            stage="failed",
            finished=True,
            error=str(exc)[:400],
            message=f"迁移失败：{exc}",
        )
        _write_migrate_oplog(mode=mode, status="failed", target=params.get("target_dir") or "", summary=f"迁移失败：{exc}", detail={"job_id": job_id})
        raise


def _write_migrate_oplog(*, mode: str, status: str, target: str, summary: str, detail: dict[str, Any]) -> None:
    try:
        from app.services import operation_logs

        with SessionLocal() as ldb:
            operation_logs.write_operation_log(
                ldb,
                module="strm_rewrite",
                action=f"platform_{mode}",
                status=status,
                trigger="manual",
                target_type="strm",
                target_name=target,
                summary=summary[:240],
                detail=detail,
            )
            ldb.commit()
    except Exception as exc:
        logger.warning("写入跨平台迁移运行日志失败: %s", exc)


def _execute_rewrite_strm_job(
    job_id: str,
    params: dict[str, Any],
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    strm = _facade()
    target_path = Path(params["target_dir"]).resolve()

    _update_job(job_id, status="running", stage="indexing", message="正在加载网盘本地目录缓存索引（0 网盘 API）...")
    with SessionLocal() as rdb:
        cfg = strm.load_effective_strm_config(rdb)
        eff_mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
        dl2_drives = cfg.get("dl2_strm_drives")
        url_token = str(cfg.get("dl2_url_token") or "").strip() or None
        embed_anchor = bool(cfg.get("strm_embed_fid_anchor", True)) and eff_mode == "independent"
        eff_strm_root = Path(str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm").resolve()
        cache_idx = _build_cache_match_index(
            rdb,
            cfg,
            account_ids=params.get("account_ids") or None,
            mode=eff_mode,
        )

    prefix_url = str(params["prefix_url"] or "").strip()
    _update_job(job_id, stage="scanning", message="正在扫描存量 .strm 文件并计算路径对齐...")
    disk_files: list[tuple[Path, str, str, str]] = []
    for fp, rel in _iter_disk_strm_files(target_path):
        if cancel_ev.is_set() or ctx.cancelled:
            break
        try:
            raw_text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.debug("read strm skipped path=%s err=%s", fp, exc)
            continue
        lines = raw_text.splitlines(keepends=True)
        if not lines:
            first_line, tail_text, ending = "", "", "\n"
        else:
            first_raw = lines[0]
            ending = "\r\n" if first_raw.endswith("\r\n") else ("\n" if first_raw.endswith("\n") else "")
            first_line = first_raw.rstrip("\r\n").strip()
            tail_text = "".join(lines[1:])
        disk_files.append((fp, rel, first_line, ending + tail_text))

    sample_rels = [rel for _, rel, _, _ in disk_files[:_SAMPLE_ALIGN_LIMIT]]
    best_strip, best_prepend, align_field = _detect_best_strm_alignment(
        sample_rels,
        cache_idx,
        explicit_strip=params.get("strip_prefix"),
        explicit_prepend=params.get("prepend_prefix"),
    )

    planned: list[tuple[Path, str, str]] = []
    already_migrated = 0
    ambiguous = 0
    unmatched = 0
    for fp, rel, first_line, rest_text in disk_files:
        strategy, ref = _match_single_strm(
            rel,
            first_line,
            cache_idx,
            strip_prefix=best_strip,
            prepend_prefix=best_prepend,
            align_field=align_field,
        )
        if ref is None:
            if strategy == "ambiguous":
                ambiguous += 1
            else:
                unmatched += 1
            continue
        new_url = _render_target_url(
            ref,
            prefix_url=prefix_url,
            eff_mode=eff_mode,
            dl2_drives=dl2_drives,
            url_token=url_token,
            embed_fid_anchor=embed_anchor,
        )
        if first_line == new_url:
            already_migrated += 1
            continue
        planned.append((fp, rel, f"{new_url}{rest_text}"))

    total_to_write = len(planned)
    backup_filename: str | None = None
    if params.get("backup", True) and total_to_write > 0 and not (cancel_ev.is_set() or ctx.cancelled):
        _update_job(
            job_id,
            stage="backing_up",
            total=total_to_write,
            already_migrated=already_migrated,
            ambiguous=ambiguous,
            unmatched=unmatched,
            message=f"正在打包备份 {total_to_write} 个旧 .strm（支持一键回滚）...",
        )
        backup_dir = Path(settings.resolved_app_data_dir).resolve() / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        short_hex = uuid.uuid4().hex[:4]
        backup_filename = f"strm-platform-migrate-{ts}-{short_hex}.zip"
        zip_path = backup_dir / backup_filename
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            meta = {
                "created_at": _now_utc_z(),
                "target_dir": target_path.as_posix(),
                "file_count": total_to_write,
            }
            zf.writestr(_BACKUP_META_MEMBER, json.dumps(meta, ensure_ascii=False))
            for fp, rel, _ in planned:
                zf.write(fp, arcname=rel)

    rewritten = 0
    failed = 0
    paused = False
    rewritten_map: dict[str, str] = {}
    _update_job(
        job_id,
        stage="rewriting",
        total=total_to_write,
        backup_filename=backup_filename,
        already_migrated=already_migrated,
        ambiguous=ambiguous,
        unmatched=unmatched,
        message=f"正在原子改写 .strm（0/{total_to_write}），所有本地 NFO/海报/字幕保持不动...",
    )

    for idx_i, (fp, rel, new_content) in enumerate(planned, start=1):
        if cancel_ev.is_set() or ctx.cancelled:
            paused = True
            break
        try:
            _atomic_write_text(fp, new_content)
            rewritten += 1
            rewritten_map[rel] = new_content
        except OSError as exc:
            logger.warning("原子改写 .strm 失败 path=%s err=%s", fp, exc)
            failed += 1
        if idx_i % 50 == 0 or idx_i == total_to_write:
            pct = int(round((idx_i / max(1, total_to_write)) * 100))
            _update_job(
                job_id,
                done=idx_i,
                percent=pct,
                rewritten=rewritten,
                failed=failed,
                message=f"正在改写 .strm（{idx_i}/{total_to_write}，已成功 {rewritten}）...",
            )
            ctx.update(stage="rewriting", message=f"{idx_i}/{total_to_write}", done=idx_i, total=total_to_write)

    # 若改写的是当前 strm_root_dir 或其子目录（如 /strm/115），持 _INCREMENTAL_MANIFEST_LOCK 合并更新根 Manifest/Hashes 并刷新审计缓存
    rewrite_rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root)
    if rewritten > 0 and rewrite_rel_prefix is not None:
        try:
            from app.services.dl302_strm_parts.incremental_ops import _INCREMENTAL_MANIFEST_LOCK

            with _INCREMENTAL_MANIFEST_LOCK:
                manifest_path = eff_strm_root / f"{strm._MANIFEST_PREFIX}{eff_mode}.json"
                hashes_path = eff_strm_root / f"{strm._HASHES_PREFIX}{eff_mode}.json"
                existing_manifest = set(strm._load_manifest(manifest_path))
                existing_hashes = strm._load_hashes_manifest(hashes_path)
                for rel_k, content_v in rewritten_map.items():
                    root_rel_k = _join_root_rel(rewrite_rel_prefix, rel_k)
                    existing_manifest.add(root_rel_k)
                    first_u = str(content_v or "").splitlines()[0].strip() if content_v else ""
                    existing_hashes[root_rel_k] = strm._hash_strm_url(first_u)
                _atomic_write_text(manifest_path, json.dumps(sorted(existing_manifest), ensure_ascii=False, separators=(",", ":")))
                _atomic_write_text(hashes_path, json.dumps(existing_hashes, ensure_ascii=False, separators=(",", ":")))
        except Exception as exc:
            logger.warning("合并更新 STRM Manifest 失败（不影响已改写文件）: %s", exc)
        strm.invalidate_strm_prefix_audit_cache()

    # v2.55.0: 可选清理目标目录中网盘已不存在的孤儿 .strm 与单版本空作品目录（严格完整性护卫 + ZIP 备份）
    pruned_orphans = 0
    pruned_sidecars = 0
    pruned_dirs_cnt = 0
    if not paused and bool(params.get("prune_orphan_strm", False)):
        with SessionLocal() as gdb:
            prune_ok, _guard_reason = _check_orphan_prune_guard(
                gdb, account_ids=params.get("account_ids") or None, cache_idx=cache_idx
            )
        if prune_ok:
            _update_job(job_id, stage="pruning", message="正在备份并清理网盘已不存在的孤儿 .strm 与空作品文件夹...")
            orphan_list, _empty_cnt, _ = _find_orphan_strm_targets(
                target_path,
                cache_idx=cache_idx,
                explicit_strip=params.get("strip_prefix"),
                explicit_prepend=params.get("prepend_prefix"),
            )
            prune_res = _prune_orphan_strms_with_backup(
                target_path,
                orphan_list,
                eff_strm_root=eff_strm_root,
                eff_mode=eff_mode,
                existing_backup_filename=backup_filename,
                create_backup=bool(params.get("backup", True)),
                trigger="platform_migrate.rewrite_strm",
            )
            pruned_orphans = int(prune_res.get("pruned_orphans") or 0)
            pruned_sidecars = int(prune_res.get("pruned_sidecars") or 0)
            pruned_dirs_cnt = len(prune_res.get("removed_dirs") or [])
            backup_filename = prune_res.get("backup_filename") or backup_filename

    # v2.55.0: 迁移完成后自动检查缺失 NFO 并排队 TMDB 后台补全
    missing_nfo_dirs = 0
    tmdb_backfill_queued = False
    tmdb_backfill_job_id: str | None = None
    tmdb_backfill_message = ""
    if not paused and bool(params.get("auto_queue_missing_nfo", True)):
        missing_nfo_dirs, _ = _collect_missing_nfo_strm_dirs(target_path)
        if missing_nfo_dirs > 0:
            bf = _queue_missing_nfo_tmdb_backfill(target_path=target_path, eff_strm_root=eff_strm_root)
            tmdb_backfill_queued = bool(bf.get("queued"))
            tmdb_backfill_job_id = bf.get("job_id")
            tmdb_backfill_message = str(bf.get("message") or "")

    final_status = "paused" if paused else "completed"
    extra_parts: list[str] = []
    if pruned_orphans > 0:
        extra_parts.append(f"清理孤儿 .strm {pruned_orphans}（联动清理 {pruned_sidecars} 伴随/{pruned_dirs_cnt} 目录）")
    if tmdb_backfill_queued:
        extra_parts.append(f"已自动排队 TMDB 补全 {missing_nfo_dirs} 个缺 NFO 作品")
    elif missing_nfo_dirs > 0 and tmdb_backfill_message:
        extra_parts.append(f"尚缺 {missing_nfo_dirs} 个 NFO 目录（{tmdb_backfill_message}）")
    summary = (
        f"{'已安全暂停' if paused else '原地改写完成'}：改写 {rewritten} 个 .strm，已就绪 {already_migrated} 个"
        f"（歧义跳过 {ambiguous}，未匹配 {unmatched}，失败 {failed}）"
        + (f"；{'；'.join(extra_parts)}" if extra_parts else "；原目录 NFO/海报/字幕 100% 保留")
    )
    _update_job(
        job_id,
        status=final_status,
        stage=final_status,
        finished=True,
        paused=paused,
        done=rewritten + failed,
        percent=100 if not paused else int(round(((rewritten + failed) / max(1, total_to_write)) * 100)),
        rewritten=rewritten,
        already_migrated=already_migrated,
        ambiguous=ambiguous,
        unmatched=unmatched,
        failed=failed,
        pruned_orphans=pruned_orphans,
        pruned_sidecars=pruned_sidecars,
        pruned_dirs=pruned_dirs_cnt,
        missing_nfo_dirs=missing_nfo_dirs,
        tmdb_backfill_queued=tmdb_backfill_queued,
        tmdb_backfill_job_id=tmdb_backfill_job_id,
        tmdb_backfill_message=tmdb_backfill_message,
        backup_filename=backup_filename,
        message=summary,
    )
    _write_migrate_oplog(
        mode="rewrite_strm",
        status="stopped" if paused else "success",
        target=target_path.as_posix(),
        summary=summary,
        detail={
            "job_id": job_id,
            "rewritten": rewritten,
            "already_migrated": already_migrated,
            "ambiguous": ambiguous,
            "unmatched": unmatched,
            "failed": failed,
            "pruned_orphans": pruned_orphans,
            "pruned_sidecars": pruned_sidecars,
            "missing_nfo_dirs": missing_nfo_dirs,
            "tmdb_backfill_queued": tmdb_backfill_queued,
            "backup_filename": backup_filename,
        },
    )
    return {
        "ok": True,
        "rewritten": rewritten,
        "pruned_orphans": pruned_orphans,
        "missing_nfo_dirs": missing_nfo_dirs,
        "tmdb_backfill_queued": tmdb_backfill_queued,
        "backup_filename": backup_filename,
        "paused": paused,
    }


def _execute_import_metadata_job(
    job_id: str,
    params: dict[str, Any],
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    src_path = Path(params["source_dir"]).resolve()
    dst_path = Path(params["target_dir"]).resolve()
    only_matched = bool(params.get("only_matched_strm_dirs", True))
    overwrite = bool(params.get("overwrite_existing", False))
    transfer_mode = str(params.get("transfer_mode") or "auto")

    _update_job(job_id, status="running", stage="scanning", message="正在单趟高速扫描目标 STRM 与旧平台源目录并计算对齐...")
    same_fs = False
    try:
        same_fs = os.stat(src_path).st_dev == os.stat(dst_path).st_dev
    except OSError as exc:
        logger.debug("stat st_dev compare skipped err=%s", exc)

    target_snap = _scan_target_strm_tree(dst_path)
    align_target_dirs = set(target_snap.direct_strm_dirs.keys()) | target_snap.show_parent_dirs
    all_meta = list(_iter_importable_metadata_files_fast(src_path))
    sample_src_dirs = _stratified_sample_dirs(
        (posixpath_dirname(rel) for _, rel, _ in all_meta),
        limit=_ALIGN_META_SAMPLE_LIMIT,
    )
    best_strip, best_prepend = _detect_best_metadata_dir_alignment(
        sample_src_dirs,
        align_target_dirs,
        dst_path,
        source_name=src_path.name,
        explicit_strip=params.get("strip_prefix"),
        explicit_prepend=params.get("prepend_prefix"),
        target_orig_dirs=target_snap.direct_strm_dirs.values(),
    )

    effective_action = "hardlink" if (transfer_mode == "auto" and same_fs) else "copy"
    planned = _plan_import_metadata_items(
        all_meta=all_meta,
        target_snap=target_snap,
        best_strip=best_strip,
        best_prepend=best_prepend,
        only_matched_strm_dirs=only_matched,
        overwrite_existing=overwrite,
        effective_action=effective_action,
        collect_plan_paths=True,
        dst_root=dst_path,
    )
    plan_counts = planned["counts"]
    skipped_existing = int(plan_counts["skipped_existing"])
    skipped_unmatched_dir = int(plan_counts["skipped_unmatched_dir"])
    show_parent_matched = int(plan_counts["show_parent_matched_count"])
    companion_subdir_matched = int(plan_counts["companion_subdir_matched_count"])
    unmatched_top_prefixes = list(planned["unmatched_top_prefixes"])
    skipped = skipped_existing + skipped_unmatched_dir

    plan: list[tuple[Path, Path, int]] = [
        (src_fp, dst_path / Path(canonical_rel), fsize)
        for src_fp, canonical_rel, fsize in planned["plan_items"]
    ]

    total = len(plan)
    copied = 0
    hardlinked = 0
    failed = 0
    bytes_done = 0
    paused = False
    _update_job(
        job_id,
        stage="importing",
        total=total,
        skipped=skipped,
        skipped_existing=skipped_existing,
        skipped_unmatched_dir=skipped_unmatched_dir,
        show_parent_matched_count=show_parent_matched,
        companion_subdir_matched_count=companion_subdir_matched,
        unmatched_top_prefixes=unmatched_top_prefixes,
        message=(
            f"正在导入本地元数据（0/{total}，已存在跳过 {skipped_existing} / 无对应目录跳过 {skipped_unmatched_dir}，源目录严格只读）..."
        ),
    )

    for idx_i, (src_fp, dst_fp, fsize) in enumerate(plan, start=1):
        if cancel_ev.is_set() or ctx.cancelled:
            paused = True
            break
        try:
            dst_fp.parent.mkdir(parents=True, exist_ok=True)
            linked = False
            if transfer_mode == "auto" and same_fs:
                if overwrite and dst_fp.exists():
                    dst_fp.unlink()
                try:
                    os.link(src_fp, dst_fp)
                    linked = True
                    hardlinked += 1
                except OSError as link_exc:
                    logger.debug("hardlink fallback to copy dst=%s err=%s", dst_fp, link_exc)
            if not linked:
                _atomic_copy_file(src_fp, dst_fp)
                copied += 1
            bytes_done += fsize
        except OSError as exc:
            logger.warning("导入本地元数据失败 src=%s dst=%s err=%s", src_fp, dst_fp, exc)
            failed += 1

        if idx_i % 50 == 0 or idx_i == total:
            pct = int(round((idx_i / max(1, total)) * 100))
            _update_job(
                job_id,
                done=idx_i,
                percent=pct,
                copied=copied,
                hardlinked=hardlinked,
                skipped=skipped,
                skipped_existing=skipped_existing,
                skipped_unmatched_dir=skipped_unmatched_dir,
                failed=failed,
                bytes_transferred=bytes_done,
                message=f"正在导入本地元数据（{idx_i}/{total}：复制 {copied} / 硬链 {hardlinked}）...",
            )
            ctx.update(stage="importing", message=f"{idx_i}/{total}", done=idx_i, total=total)

    # v2.55.0: 可选清理目标目录中网盘已不存在的孤儿 .strm 与空作品文件夹（源目录严格只读不动！）
    strm = _facade()
    with SessionLocal() as cdb:
        cfg_now = strm.load_effective_strm_config(cdb)
        eff_strm_root = Path(str(cfg_now.get("strm_root_dir") or "/strm").strip() or "/strm").resolve()
        eff_mode = strm._normalize_strm_mode(cfg_now.get("strm_mode"))

    pruned_orphans = 0
    pruned_sidecars = 0
    pruned_dirs_cnt = 0
    backup_filename: str | None = None
    if not paused and bool(params.get("prune_orphan_strm", False)):
        with SessionLocal() as pdb:
            cache_idx_imp = _build_cache_match_index(
                pdb,
                cfg_now,
                account_ids=params.get("account_ids") or None,
                mode=eff_mode,
            )
            prune_ok, _guard_reason = _check_orphan_prune_guard(
                pdb, account_ids=params.get("account_ids") or None, cache_idx=cache_idx_imp
            )
        if prune_ok:
            _update_job(job_id, stage="pruning", message="正在备份并清理目标目录中网盘已不存在的孤儿 .strm 与空文件夹...")
            orphan_list, _empty_cnt, _ = _find_orphan_strm_targets(dst_path, cache_idx=cache_idx_imp)
            prune_res = _prune_orphan_strms_with_backup(
                dst_path,
                orphan_list,
                eff_strm_root=eff_strm_root,
                eff_mode=eff_mode,
                create_backup=bool(params.get("backup", True)),
                trigger="platform_migrate.import_metadata",
            )
            pruned_orphans = int(prune_res.get("pruned_orphans") or 0)
            pruned_sidecars = int(prune_res.get("pruned_sidecars") or 0)
            pruned_dirs_cnt = len(prune_res.get("removed_dirs") or [])
            backup_filename = prune_res.get("backup_filename")

    # v2.55.0: 导入完成后自动检测缺失 NFO 并排队 TMDB 后台补全（missing_only=True，跳过已有；支持 /strm 子目录）
    missing_nfo_dirs = 0
    tmdb_backfill_queued = False
    tmdb_backfill_job_id: str | None = None
    tmdb_backfill_message = ""
    if not paused and bool(params.get("auto_queue_missing_nfo", True)):
        missing_nfo_dirs, _ = _collect_missing_nfo_strm_dirs(dst_path)
        if missing_nfo_dirs > 0:
            bf = _queue_missing_nfo_tmdb_backfill(target_path=dst_path, eff_strm_root=eff_strm_root)
            tmdb_backfill_queued = bool(bf.get("queued"))
            tmdb_backfill_job_id = bf.get("job_id")
            tmdb_backfill_message = str(bf.get("message") or "")

    final_status = "paused" if paused else "completed"
    extra_parts: list[str] = []
    if pruned_orphans > 0:
        extra_parts.append(f"清理目标孤儿 .strm {pruned_orphans}（联动清理 {pruned_sidecars} 伴随/{pruned_dirs_cnt} 目录）")
    if tmdb_backfill_queued:
        extra_parts.append(f"已自动排队 TMDB 补全 {missing_nfo_dirs} 个缺 NFO 作品")
    elif missing_nfo_dirs > 0 and tmdb_backfill_message:
        extra_parts.append(f"尚缺 {missing_nfo_dirs} 个 NFO 目录（{tmdb_backfill_message}）")
    skip_detail = f"已存在跳过 {skipped_existing} / 无对应目录跳过 {skipped_unmatched_dir}"
    summary = (
        f"{'已安全暂停' if paused else '本地元数据导入完成'}：导入 {copied + hardlinked} 个"
        f"（硬链 {hardlinked} / 复制 {copied}，{skip_detail}，失败 {failed}；源目录零修改）"
        + (f"；{'；'.join(extra_parts)}" if extra_parts else "")
    )
    _update_job(
        job_id,
        status=final_status,
        stage=final_status,
        finished=True,
        paused=paused,
        done=copied + hardlinked + failed,
        percent=100 if not paused else int(round(((copied + hardlinked + failed) / max(1, total)) * 100)),
        copied=copied,
        hardlinked=hardlinked,
        skipped=skipped,
        skipped_existing=skipped_existing,
        skipped_unmatched_dir=skipped_unmatched_dir,
        show_parent_matched_count=show_parent_matched,
        companion_subdir_matched_count=companion_subdir_matched,
        unmatched_top_prefixes=unmatched_top_prefixes,
        failed=failed,
        bytes_transferred=bytes_done,
        pruned_orphans=pruned_orphans,
        pruned_sidecars=pruned_sidecars,
        pruned_dirs=pruned_dirs_cnt,
        missing_nfo_dirs=missing_nfo_dirs,
        tmdb_backfill_queued=tmdb_backfill_queued,
        tmdb_backfill_job_id=tmdb_backfill_job_id,
        tmdb_backfill_message=tmdb_backfill_message,
        backup_filename=backup_filename,
        message=summary,
    )
    _write_migrate_oplog(
        mode="import_metadata",
        status="stopped" if paused else "success",
        target=dst_path.as_posix(),
        summary=summary,
        detail={
            "job_id": job_id,
            "source_dir": src_path.as_posix(),
            "target_dir": dst_path.as_posix(),
            "copied": copied,
            "hardlinked": hardlinked,
            "skipped": skipped,
            "skipped_existing": skipped_existing,
            "skipped_unmatched_dir": skipped_unmatched_dir,
            "show_parent_matched_count": show_parent_matched,
            "companion_subdir_matched_count": companion_subdir_matched,
            "unmatched_top_prefixes": unmatched_top_prefixes,
            "failed": failed,
            "bytes_transferred": bytes_done,
            "pruned_orphans": pruned_orphans,
            "pruned_sidecars": pruned_sidecars,
            "missing_nfo_dirs": missing_nfo_dirs,
            "tmdb_backfill_queued": tmdb_backfill_queued,
            "backup_filename": backup_filename,
        },
    )
    return {
        "ok": True,
        "copied": copied,
        "hardlinked": hardlinked,
        "skipped": skipped,
        "skipped_existing": skipped_existing,
        "skipped_unmatched_dir": skipped_unmatched_dir,
        "show_parent_matched_count": show_parent_matched,
        "companion_subdir_matched_count": companion_subdir_matched,
        "unmatched_top_prefixes": unmatched_top_prefixes,
        "pruned_orphans": pruned_orphans,
        "missing_nfo_dirs": missing_nfo_dirs,
        "tmdb_backfill_queued": tmdb_backfill_queued,
        "backup_filename": backup_filename,
        "paused": paused,
    }


def rollback_platform_strm_migration(
    db: Session,
    *,
    backup_filename: str,
    target_dir: str | None = None,
) -> dict[str, Any]:
    """从模式 1 自动生成的 ZIP 备份原子回滚旧 `.strm` 文件（严格防御 ZIP Slip）。"""
    clean_name = str(backup_filename or "").strip()
    if not _BACKUP_NAME_RE.match(clean_name):
        raise bad_request("STRM_MIGRATE_BACKUP_NOT_FOUND", "备份文件名格式无效")

    backup_dir = Path(settings.resolved_app_data_dir).resolve() / "backups"
    zip_path = (backup_dir / clean_name).resolve()
    if not is_path_within(zip_path, backup_dir, strict_child=True) or not zip_path.is_file():
        raise not_found("STRM_MIGRATE_BACKUP_NOT_FOUND", f"未找到备份文件：{clean_name}")

    meta_target = ""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if _BACKUP_META_MEMBER in zf.namelist():
                meta = json.loads(zf.read(_BACKUP_META_MEMBER).decode("utf-8"))
                meta_target = str(meta.get("target_dir") or "").strip()
    except Exception as exc:
        raise bad_request("STRM_MIGRATE_ROLLBACK_FAILED", f"读取备份包失败：{exc}") from exc

    strm = _facade()
    cfg = strm.load_effective_strm_config(db)
    eff_target_raw = str(target_dir or meta_target or cfg.get("strm_root_dir") or "/strm").strip()
    target_path = _validate_allowed_dir(eff_target_raw, field_name="回滚目标目录", must_exist=True)
    if not _check_dir_writable(target_path):
        raise bad_request("STRM_MIGRATE_DIR_READONLY", f"回滚目标目录不可写：{target_path.as_posix()}")

    restored = 0
    skipped = 0
    restored_map: dict[str, str] = {}
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                if member == _BACKUP_META_MEMBER or member.endswith("/"):
                    continue
                norm_member = member.replace("\\", "/")
                p_rel = PurePosixPath(norm_member)
                if p_rel.is_absolute() or ".." in p_rel.parts or not norm_member.lower().endswith(".strm"):
                    skipped += 1
                    continue
                dest = (target_path / Path(norm_member)).resolve()
                if not is_path_within(dest, target_path, strict_child=True):
                    skipped += 1
                    continue
                raw_bytes = zf.read(member)
                _atomic_write_bytes(dest, raw_bytes)
                restored_map[norm_member] = raw_bytes.decode("utf-8", errors="replace")
                restored += 1
    except Exception as exc:
        raise bad_request("STRM_MIGRATE_ROLLBACK_FAILED", f"回滚失败：{exc}") from exc

    # M-21: 回滚后同步刷新 Manifest 与 Hashes（持锁原子更新，支持 /strm 根及其子目录）
    eff_strm_root = Path(str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm").resolve()
    eff_mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
    rollback_rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root)
    if restored > 0 and rollback_rel_prefix is not None:
        try:
            from app.services.dl302_strm_parts.incremental_ops import _INCREMENTAL_MANIFEST_LOCK

            with _INCREMENTAL_MANIFEST_LOCK:
                manifest_path = eff_strm_root / f"{strm._MANIFEST_PREFIX}{eff_mode}.json"
                hashes_path = eff_strm_root / f"{strm._HASHES_PREFIX}{eff_mode}.json"
                existing_manifest = set(strm._load_manifest(manifest_path))
                existing_hashes = strm._load_hashes_manifest(hashes_path)
                for rel_k, content_v in restored_map.items():
                    root_rel_k = _join_root_rel(rollback_rel_prefix, rel_k)
                    existing_manifest.add(root_rel_k)
                    first_u = str(content_v or "").splitlines()[0].strip() if content_v else ""
                    existing_hashes[root_rel_k] = strm._hash_strm_url(first_u)
                _atomic_write_text(manifest_path, json.dumps(sorted(existing_manifest), ensure_ascii=False, separators=(",", ":")))
                _atomic_write_text(hashes_path, json.dumps(existing_hashes, ensure_ascii=False, separators=(",", ":")))
        except Exception as mf_exc:
            logger.warning("回滚后更新 STRM Manifest/Hashes 失败（不影响已还原文件）: %s", mf_exc)

    strm.invalidate_strm_prefix_audit_cache()
    summary = f"已从备份 {clean_name} 还原 {restored} 个旧 .strm 文件（跳过 {skipped}）"
    _write_migrate_oplog(
        mode="rollback",
        status="success",
        target=target_path.as_posix(),
        summary=summary,
        detail={"backup_filename": clean_name, "target_dir": target_path.as_posix(), "restored": restored, "skipped": skipped},
    )
    return {
        "ok": True,
        "backup_filename": clean_name,
        "target_dir": target_path.as_posix(),
        "restored": restored,
        "skipped": skipped,
        "message": summary,
    }
