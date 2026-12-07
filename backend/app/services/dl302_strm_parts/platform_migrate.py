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
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import threading
import time
from typing import Any, Iterator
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
_SAMPLE_ALIGN_LIMIT = 300
_MAX_PREVIEW_SAMPLES = 15
_MAX_UNMATCHED_SAMPLES = 20

_METADATA_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tbn"})
_METADATA_SUBTITLE_EXTS = frozenset({".ass", ".ssa", ".srt", ".vtt", ".sub", ".idx", ".sup", ".lrc"})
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


def _facade():
    from app.services import dl302_strm

    return dl302_strm


def _now_utc_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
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
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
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
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}.{threading.get_ident()}")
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


def _iter_disk_strm_files(root: Path) -> Iterator[tuple[Path, str]]:
    """安全迭代目标目录下全部真实 `.strm` 文件（跳过 `.trash` 与符号链接逃逸）。"""
    resolved_root = root.resolve()
    stack = [resolved_root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            logger.debug("scandir skipped cur=%s err=%s", cur, exc)
            continue
        subdirs: list[Path] = []
        for entry in entries:
            if entry.name in {".trash", "@eaDir", "#recycle"} or entry.name.startswith(".dl302_strm_"):
                continue
            if entry.is_symlink():
                continue
            p = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                subdirs.append(p)
            elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".strm"):
                try:
                    resolved = p.resolve()
                except OSError as exc:
                    logger.debug("resolve strm failed path=%s err=%s", p, exc)
                    continue
                if is_path_within(resolved, resolved_root, strict_child=True):
                    yield resolved, resolved.relative_to(resolved_root).as_posix()
        for sd in reversed(subdirs):
            stack.append(sd)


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


def _is_importable_metadata_file(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    name = path.name
    if not name or name.startswith(".") or name.startswith(".dl302_strm_"):
        return False
    low = name.lower()
    ext = path.suffix.lower()
    if ext in _VIDEO_SKIP_EXTS:
        return False
    if ext == ".nfo" or ext in _METADATA_IMAGE_EXTS or ext in _METADATA_SUBTITLE_EXTS:
        return True
    if low.endswith("-mediainfo.json"):
        return True
    return False


_SEASON_SUBDIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|specials|第\s*\d+\s*季|特别篇|番外篇?)$",
    re.IGNORECASE,
)


def _collect_strm_parent_dirs(root: Path) -> set[str]:
    """收集目标目录内包含至少一个 .strm 文件的相对目录集合（小写键）；
    M-21: 若直接父目录为季子目录（Season 01 / Specials / 第1季），自动纳入其上一级剧集根目录以保留 tvshow.nfo 与海报。
    """
    dirs: set[str] = set()
    for _fp, rel in _iter_disk_strm_files(root):
        parent = posixpath_dirname(rel)
        dirs.add(parent.lower())
        if parent:
            leaf = parent.rsplit("/", 1)[-1].strip()
            if _SEASON_SUBDIR_RE.match(leaf):
                grand = posixpath_dirname(parent)
                if grand:
                    dirs.add(grand.lower())
    return dirs


def posixpath_dirname(rel_posix: str) -> str:
    clean = str(rel_posix or "").replace("\\", "/").strip("/")
    parent, _, _ = clean.rpartition("/")
    return parent


def _iter_importable_metadata_files(src_root: Path) -> Iterator[tuple[Path, str, int]]:
    resolved_root = src_root.resolve()
    stack = [resolved_root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            logger.debug("metadata scandir skipped cur=%s err=%s", cur, exc)
            continue
        subdirs: list[Path] = []
        for entry in entries:
            if entry.name in {".trash", "@eaDir", "#recycle"} or entry.name.startswith("."):
                continue
            if entry.is_symlink():
                continue
            p = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                subdirs.append(p)
            elif entry.is_file(follow_symlinks=False) and _is_importable_metadata_file(p):
                try:
                    resolved = p.resolve()
                    st = resolved.stat()
                except OSError as exc:
                    logger.debug("metadata stat failed path=%s err=%s", p, exc)
                    continue
                if is_path_within(resolved, resolved_root, strict_child=True):
                    yield resolved, resolved.relative_to(resolved_root).as_posix(), int(st.st_size or 0)
        for sd in reversed(subdirs):
            stack.append(sd)


def _detect_best_metadata_dir_alignment(
    sample_src_dirs: list[str],
    target_strm_dirs_lower: set[str],
    target_root: Path,
    *,
    source_name: str,
    explicit_strip: str | None = None,
    explicit_prepend: str | None = None,
) -> tuple[str, str]:
    strip_override = _normalize_prefix_seg(explicit_strip) if explicit_strip is not None and str(explicit_strip).strip() else None
    prepend_override = _normalize_prefix_seg(explicit_prepend) if explicit_prepend is not None and str(explicit_prepend).strip() else None
    if strip_override is not None or prepend_override is not None:
        return strip_override or "", prepend_override or ""

    if not target_strm_dirs_lower:
        return "", ""

    strip_cands: list[str] = [""]
    top_src: Counter[str] = Counter()
    for d in sample_src_dirs:
        parts = [p for p in d.split("/") if p]
        if len(parts) >= 2:
            top_src[f"{parts[0]}/"] += 1
    for pref, _ in top_src.most_common(4):
        if pref not in strip_cands:
            strip_cands.append(pref)

    prepend_cands: list[str] = [""]
    if source_name:
        prepend_cands.append(f"{source_name}/")
    try:
        with os.scandir(target_root) as it:
            for e in it:
                if not e.name.startswith(".") and e.is_dir(follow_symlinks=False):
                    cand = f"{e.name}/"
                    if cand not in prepend_cands:
                        prepend_cands.append(cand)
    except OSError as exc:
        logger.debug("scan target top dirs skipped root=%s err=%s", target_root, exc)

    best_score = -1
    best_pair = ("", "")
    for s_val in strip_cands:
        s_low = s_val.lower()
        for p_val in prepend_cands:
            p_low = p_val.lower()
            hits = 0
            for d in sample_src_dirs:
                dl = d.lower()
                if s_low:
                    if not dl.startswith(s_low):
                        continue
                    dl = dl[len(s_low) :]
                cand = f"{p_low}{dl}".strip("/")
                if cand in target_strm_dirs_lower:
                    hits += 1
            tie_bonus = (0 if s_val else 2) + (0 if p_val else 1)
            score = hits * 10 + tie_bonus
            if hits > 0 and score > best_score:
                best_score = score
                best_pair = (s_val, p_val)
    return best_pair


def _map_rel_path(rel_posix: str, strip_prefix: str, prepend_prefix: str) -> str:
    clean = str(rel_posix or "").replace("\\", "/").strip("/")
    if strip_prefix and clean.lower().startswith(strip_prefix.lower()):
        clean = clean[len(strip_prefix) :].lstrip("/")
    if prepend_prefix:
        clean = f"{prepend_prefix.rstrip('/')}/{clean}" if clean else prepend_prefix.rstrip("/")
    return clean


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


def _dir_has_nfo_file(dir_path: Path) -> bool:
    try:
        with os.scandir(dir_path) as it:
            for e in it:
                if e.name.lower().endswith(".nfo") and e.is_file(follow_symlinks=False):
                    return True
    except OSError as exc:
        logger.debug("check dir nfo skipped dir=%s err=%s", dir_path, exc)
    return False


def _collect_missing_nfo_strm_dirs(
    target_root: Path,
    *,
    planned_import_nfo_dirs_lower: set[str] | None = None,
    excluded_strm_rels: set[str] | None = None,
) -> tuple[int, list[str]]:
    """v2.55.0: 统计目标 STRM 目录下仍缺少 .nfo 的作品目录数与样本（自动识别 Season 父目录 tvshow.nfo 及即将导入的 NFO）。"""
    from app.services.strm_scrape.batch_engine import is_season_dir_name

    resolved_root = target_root.resolve()
    excluded = {str(r).strip("/") for r in (excluded_strm_rels or set())}
    planned_nfo = planned_import_nfo_dirs_lower or set()

    # 收集所有尚存 .strm 的父目录（按小写去重保留原始相对路径）
    strm_dirs: dict[str, str] = {}
    for _fp, rel in _iter_disk_strm_files(resolved_root):
        if rel.strip("/") in excluded:
            continue
        pdir = posixpath_dirname(rel)
        key = pdir.lower()
        if key not in strm_dirs:
            strm_dirs[key] = pdir

    missing_dirs: list[str] = []
    dir_nfo_cache: dict[Path, bool] = {}

    def _has_nfo_cached(p: Path) -> bool:
        val = dir_nfo_cache.get(p)
        if val is None:
            val = _dir_has_nfo_file(p)
            dir_nfo_cache[p] = val
        return val

    for low_key, orig_rel in sorted(strm_dirs.items()):
        if low_key in planned_nfo:
            continue
        dir_abs = (resolved_root / Path(orig_rel)).resolve() if orig_rel else resolved_root
        if orig_rel and not is_path_within(dir_abs, resolved_root, strict_child=True):
            continue
        if _has_nfo_cached(dir_abs):
            continue
        # 若是季目录（如 Show/Season 01），同时检查上级剧集目录是否已有或将导入 tvshow.nfo
        last_seg = orig_rel.rsplit("/", 1)[-1] if orig_rel else ""
        if orig_rel and is_season_dir_name(last_seg):
            parent_rel = posixpath_dirname(orig_rel)
            if parent_rel.lower() in planned_nfo:
                continue
            parent_abs = (resolved_root / Path(parent_rel)).resolve() if parent_rel else resolved_root
            if parent_abs != resolved_root and is_path_within(parent_abs, resolved_root, strict_child=True):
                if (parent_abs / "tvshow.nfo").is_file():
                    continue
        missing_dirs.append(orig_rel or "(根目录)")
    return len(missing_dirs), missing_dirs[:15]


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

    if pruned_orphans > 0 and target_path == eff_strm_root:
        try:
            with _INCREMENTAL_MANIFEST_LOCK:
                manifest_path = target_path / f"{strm._MANIFEST_PREFIX}{eff_mode}.json"
                hashes_path = target_path / f"{strm._HASHES_PREFIX}{eff_mode}.json"
                existing_manifest = set(strm._load_manifest(manifest_path))
                existing_hashes = strm._load_hashes_manifest(hashes_path)
                for rel_k in removed_rels:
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
                for start_idx in range(0, len(removed_rels), 300):
                    chunk = removed_rels[start_idx : start_idx + 300]
                    sdb.execute(sa_delete(StrmScrapeItem).where(StrmScrapeItem.rel_path.in_(chunk)))
                sdb.commit()
        except Exception as exc:
            logger.debug("孤儿清理同步删除 StrmScrapeItem 跳过: %s", exc)
        strm.invalidate_strm_prefix_audit_cache()
        if removed_dirs:
            try:
                from app.services.dl302_strm_parts.media_refresh import schedule_async_dirty_dir_media_refresh

                with SessionLocal() as mdb:
                    mcfg = strm.load_effective_strm_config(mdb)
                if bool(mcfg.get("strm_auto_refresh_media")):
                    schedule_async_dirty_dir_media_refresh(
                        root_dir=str(target_path),
                        changed_dirs=[],
                        removed_dirs=sorted(removed_dirs),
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
    """v2.55.0: 迁移结束后将仍缺 NFO 的作品自动排队到 TMDB 后台异步刮削（missing_only=True，绝不覆盖已有 NFO）。"""
    if target_path != eff_strm_root:
        return {
            "queued": False,
            "job_id": None,
            "message": "目标目录不是当前生效的 STRM 根目录，跳过自动排队 TMDB 补全",
        }
    with SessionLocal() as tdb:
        if not _is_tmdb_configured_for_backfill(tdb):
            return {
                "queued": False,
                "job_id": None,
                "message": "未配置 TMDB API Key，已跳过自动排队补全（配置后可在「NFO 与海报刮削」一键补齐）",
            }
    try:
        from app.services.strm_scrape import scraper as strm_scraper

        res = strm_scraper.submit_scrape_job(
            mode="missing_only",
            download_images=True,
            download_episode_thumbs=False,
            auto_refresh_index=True,
        )
        return {
            "queued": bool(res.get("ok")),
            "job_id": res.get("job_id"),
            "reused": bool(res.get("reused")),
            "message": str(res.get("message") or "已自动排队 TMDB 后台补全缺失 NFO"),
        }
    except Exception as exc:
        logger.warning("迁移后自动排队 TMDB 补全缺失 NFO 失败: %s", exc)
        return {
            "queued": False,
            "job_id": None,
            "message": f"自动排队 TMDB 补全失败：{exc}",
        }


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
) -> dict[str, Any]:
    """预演分析（Dry-Run，零写盘、零删文件，短会话读缓存后立即释放 DB 连接再执行磁盘遍历）。"""
    strm = _facade()

    def _load_db_inputs(
        sdb: Session,
    ) -> tuple[dict[str, Any], str, _CacheMatchIndex | None, bool, tuple[bool, str]]:
        loaded_cfg = strm.load_effective_strm_config(sdb)
        loaded_prefix = ""
        loaded_idx: _CacheMatchIndex | None = None
        need_cache = (mode == "rewrite_strm") or bool(prune_orphan_strm)
        if need_cache:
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

    if mode == "rewrite_strm":
        target_path = _validate_allowed_dir(target_dir or eff_strm_root, field_name="目标 STRM 目录", must_exist=True)
        writable = _check_dir_writable(target_path)
        prefix_url = loaded_prefix
        if not prefix_url:
            raise bad_request("STRM_PREFIX_INVALID", "请先在「STRM 开关与配置」中设置有效的 STRM 前缀 URL")
        eff_mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
        dl2_drives = cfg.get("dl2_strm_drives")
        url_token = str(cfg.get("dl2_url_token") or "").strip() or None
        embed_anchor = bool(cfg.get("strm_embed_fid_anchor", False)) and eff_mode == "independent"

        cache_idx = loaded_idx if loaded_idx is not None else _CacheMatchIndex()

        disk_entries: list[tuple[Path, str, str]] = []
        source_dist: Counter[str] = Counter()
        for fp, rel in _iter_disk_strm_files(target_path):
            try:
                with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                    first_line = fh.readline().rstrip("\r\n").strip()
            except OSError as exc:
                logger.debug("read strm preview skipped path=%s err=%s", fp, exc)
                first_line = ""
            disk_entries.append((fp, rel, first_line))
            source_dist[classify_strm_source_url(first_line, prefix_url)] += 1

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

        for _fp, rel, first_line in disk_entries:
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
            extra_hints.append(
                f"将自动排队 TMDB 补全 {missing_nfo_count} 个缺 NFO 作品目录"
                if tmdb_configured
                else f"发现 {missing_nfo_count} 个缺 NFO 作品目录（配置 TMDB API Key 后可自动补全）"
            )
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

        target_strm_dirs_lower = _collect_strm_parent_dirs(dst_path) if only_matched_strm_dirs else set()
        # 若不过滤也仍收集少量用于自动探测对齐
        align_target_dirs = target_strm_dirs_lower if only_matched_strm_dirs else _collect_strm_parent_dirs(dst_path)

        all_meta = list(_iter_importable_metadata_files(src_path))
        sample_src_dirs = list(dict.fromkeys(posixpath_dirname(rel) for _, rel, _ in all_meta))[:_SAMPLE_ALIGN_LIMIT]
        best_strip, best_prepend = _detect_best_metadata_dir_alignment(
            sample_src_dirs,
            align_target_dirs,
            dst_path,
            source_name=src_path.name,
            explicit_strip=strip_prefix,
            explicit_prepend=prepend_prefix,
        )

        counts = {
            "scanned": len(all_meta),
            "will_import": 0,
            "nfo_count": 0,
            "image_count": 0,
            "subtitle_count": 0,
            "other_meta_count": 0,
            "skipped_existing": 0,
            "skipped_unmatched_dir": 0,
            "total_bytes": 0,
            "missing_nfo_dirs": 0,
            "orphan_strm_count": 0,
            "orphan_empty_dirs_count": 0,
        }
        samples: list[dict[str, Any]] = []
        planned_nfo_dirs_lower: set[str] = set()
        effective_action = "hardlink" if (transfer_mode == "auto" and same_fs) else "copy"

        for src_fp, rel, fsize in all_meta:
            mapped_rel = _map_rel_path(rel, best_strip, best_prepend)
            if not mapped_rel:
                continue
            dst_parent_lower = posixpath_dirname(mapped_rel).lower()
            # M-21: 目标目录尚无 .strm 且勾选 only_matched_strm_dirs=True 时必须严格拦截跳过，绝不退化为全量导入
            if only_matched_strm_dirs and (not align_target_dirs or dst_parent_lower not in align_target_dirs):
                counts["skipped_unmatched_dir"] += 1
                continue
            dst_fp = (dst_path / Path(mapped_rel)).resolve()
            if not is_path_within(dst_fp, dst_path, strict_child=True):
                continue
            if not overwrite_existing and dst_fp.exists():
                counts["skipped_existing"] += 1
                continue
            counts["will_import"] += 1
            counts["total_bytes"] += fsize
            ext = src_fp.suffix.lower()
            if ext == ".nfo":
                counts["nfo_count"] += 1
                planned_nfo_dirs_lower.add(dst_parent_lower)
            elif ext in _METADATA_IMAGE_EXTS:
                counts["image_count"] += 1
            elif ext in _METADATA_SUBTITLE_EXTS:
                counts["subtitle_count"] += 1
            else:
                counts["other_meta_count"] += 1
            if len(samples) < _MAX_PREVIEW_SAMPLES:
                samples.append(
                    {
                        "source_rel": rel,
                        "target_rel": mapped_rel,
                        "size_bytes": fsize,
                        "action": effective_action,
                    }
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
            _collect_missing_nfo_strm_dirs(
                dst_path,
                planned_import_nfo_dirs_lower=planned_nfo_dirs_lower,
                excluded_strm_rels=orphan_rels,
            )
            if auto_queue_missing_nfo
            else (0, [])
        )
        counts["missing_nfo_dirs"] = missing_nfo_count

        warning = ""
        if not dst_writable:
            warning = f"目标 STRM 目录 {dst_path.as_posix()} 不可写，请检查容器挂载权限。"
        elif only_matched_strm_dirs and not align_target_dirs:
            warning = f"目标目录 {dst_path.as_posix()} 中尚未检测到 .strm 文件，请先完成一次 STRM 同步，或取消勾选「仅导入目标已有 .strm 的作品目录」。"
        elif prune_orphan_strm and not prune_allowed and prune_guard_reason:
            warning = prune_guard_reason

        extra_hints = []
        if auto_queue_missing_nfo and missing_nfo_count > 0:
            extra_hints.append(
                f"导入后将自动排队 TMDB 补全 {missing_nfo_count} 个缺 NFO 作品目录"
                if tmdb_configured
                else f"导入后仍有 {missing_nfo_count} 个缺 NFO 作品目录（配置 TMDB 后可自动补全）"
            )
        if prune_orphan_strm and prune_allowed and len(orphan_rels) > 0:
            extra_hints.append(f"将备份并清理目标目录 {len(orphan_rels)} 个失联孤儿 .strm（含 {orphan_empty_dirs_count} 个空目录）")

        return {
            "ok": True,
            "mode": "import_metadata",
            "source_dir": src_path.as_posix(),
            "target_dir": dst_path.as_posix(),
            "writable": dst_writable,
            "same_filesystem": same_fs,
            "effective_action": effective_action,
            "tmdb_configured": tmdb_configured,
            "orphan_prune_allowed": bool(prune_orphan_strm and prune_allowed),
            "orphan_prune_guard_reason": prune_guard_reason if prune_orphan_strm else "",
            "warning": warning,
            "alignment": {
                "strip_prefix": best_strip,
                "prepend_prefix": best_prepend,
            },
            "target_strm_dir_count": len(align_target_dirs),
            "counts": counts,
            "samples": samples,
            "missing_nfo_samples": missing_nfo_samples,
            "orphan_samples": orphan_samples,
            "message": (
                f"发现 {counts['scanned']} 个本地元数据文件：待导入 {counts['will_import']} 个"
                f"（NFO {counts['nfo_count']} / 图片 {counts['image_count']} / 字幕 {counts['subtitle_count']}），"
                f"跳过已存在 {counts['skipped_existing']} 个、跳过无对应 STRM 目录 {counts['skipped_unmatched_dir']} 个"
                f"（方式：{'同卷零空间硬链接' if effective_action == 'hardlink' else '跨卷差量复制'}，源目录严格只读）"
                + (f"；{'，'.join(extra_hints)}" if extra_hints else "")
            ),
        }

    raise bad_request("STRM_MIGRATE_DIR_INVALID", f"不支持的迁移模式：{mode}")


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
        embed_anchor = bool(cfg.get("strm_embed_fid_anchor", False)) and eff_mode == "independent"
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

    # 若改写的是当前 strm_root_dir，持 _INCREMENTAL_MANIFEST_LOCK 合并更新 Manifest/Hashes 并刷新审计缓存
    if rewritten > 0 and target_path == eff_strm_root:
        try:
            from app.services.dl302_strm_parts.incremental_ops import _INCREMENTAL_MANIFEST_LOCK

            with _INCREMENTAL_MANIFEST_LOCK:
                manifest_path = target_path / f"{strm._MANIFEST_PREFIX}{eff_mode}.json"
                hashes_path = target_path / f"{strm._HASHES_PREFIX}{eff_mode}.json"
                existing_manifest = set(strm._load_manifest(manifest_path))
                existing_hashes = strm._load_hashes_manifest(hashes_path)
                existing_manifest.update(rewritten_map.keys())
                for rel_k, content_v in rewritten_map.items():
                    first_u = str(content_v or "").splitlines()[0].strip() if content_v else ""
                    existing_hashes[rel_k] = strm._hash_strm_url(first_u)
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

    _update_job(job_id, status="running", stage="scanning", message="正在扫描源目录本地 NFO/海报/字幕并计算目录对齐...")
    same_fs = False
    try:
        same_fs = os.stat(src_path).st_dev == os.stat(dst_path).st_dev
    except OSError as exc:
        logger.debug("stat st_dev compare skipped err=%s", exc)

    align_target_dirs = _collect_strm_parent_dirs(dst_path)
    all_meta = list(_iter_importable_metadata_files(src_path))
    sample_src_dirs = list(dict.fromkeys(posixpath_dirname(rel) for _, rel, _ in all_meta))[:_SAMPLE_ALIGN_LIMIT]
    best_strip, best_prepend = _detect_best_metadata_dir_alignment(
        sample_src_dirs,
        align_target_dirs,
        dst_path,
        source_name=src_path.name,
        explicit_strip=params.get("strip_prefix"),
        explicit_prepend=params.get("prepend_prefix"),
    )

    plan: list[tuple[Path, Path, int]] = []
    skipped = 0
    for src_fp, rel, fsize in all_meta:
        mapped_rel = _map_rel_path(rel, best_strip, best_prepend)
        if not mapped_rel:
            skipped += 1
            continue
        if only_matched and (not align_target_dirs or posixpath_dirname(mapped_rel).lower() not in align_target_dirs):
            skipped += 1
            continue
        dst_fp = (dst_path / Path(mapped_rel)).resolve()
        if not is_path_within(dst_fp, dst_path, strict_child=True):
            skipped += 1
            continue
        if not overwrite and dst_fp.exists():
            skipped += 1
            continue
        plan.append((src_fp, dst_fp, fsize))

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
        message=f"正在导入本地元数据（0/{total}，跳过 {skipped}，源目录严格只读）...",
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

    # v2.55.0: 导入完成后自动检测缺失 NFO 并排队 TMDB 后台补全（missing_only=True，跳过已有）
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
    summary = (
        f"{'已安全暂停' if paused else '本地元数据导入完成'}：导入 {copied + hardlinked} 个"
        f"（硬链 {hardlinked} / 复制 {copied}，跳过 {skipped}，失败 {failed}；源目录零修改）"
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

    # M-21: 回滚后同步刷新 Manifest 与 Hashes（持锁原子更新），防止后续全量增量同步误判哈希未变
    eff_strm_root = Path(str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm").resolve()
    eff_mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
    if restored > 0 and target_path == eff_strm_root:
        try:
            from app.services.dl302_strm_parts.incremental_ops import _INCREMENTAL_MANIFEST_LOCK

            with _INCREMENTAL_MANIFEST_LOCK:
                manifest_path = target_path / f"{strm._MANIFEST_PREFIX}{eff_mode}.json"
                hashes_path = target_path / f"{strm._HASHES_PREFIX}{eff_mode}.json"
                existing_manifest = set(strm._load_manifest(manifest_path))
                existing_hashes = strm._load_hashes_manifest(hashes_path)
                existing_manifest.update(restored_map.keys())
                for rel_k, content_v in restored_map.items():
                    first_u = str(content_v or "").splitlines()[0].strip() if content_v else ""
                    existing_hashes[rel_k] = strm._hash_strm_url(first_u)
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
