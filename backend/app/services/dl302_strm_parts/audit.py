"""STRM `.strm` 文件地址前缀审计、原地批量重写与后台异步全量不抽样审计作业。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse
import zipfile

from sqlalchemy.orm import Session

from app.core.settings import settings

logger = logging.getLogger(__name__)


def _facade():
    from app.services import dl302_strm

    return dl302_strm

_STRM_BASE_RE = re.compile(r"^(?P<base>https?://[^/\s]+)(?P<rest>/.*)$")


def _normalize_strm_base(raw: str) -> str:
    text = str(raw or "").strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("地址前缀必须是有效的 http://host[:port] 或 https://域名 格式")
    return f"{parsed.scheme}://{parsed.netloc}"


def iter_safe_strm_files(root: Path, *, deadline: float | None = None):
    """v2.55.0 / M-16: 真正流式 O(深度) 内存的 `os.scandir` DFS 遍历，并在目录与条目双层检查 deadline 防超大非 .strm 伴随目录超时。"""
    from app.core.net_safety import is_path_within

    if not root.exists() or not root.is_dir():
        return
    resolved_root = root.resolve()
    stack: list[Path] = [resolved_root]
    checked_entries = 0
    while stack:
        if deadline is not None and time.monotonic() >= deadline:
            return
        cur_dir = stack.pop()
        try:
            entries = sorted(os.scandir(cur_dir), key=lambda e: e.name)
        except OSError as exc:
            logger.debug("流式扫描 .strm 目录跳过 dir=%s err=%s", cur_dir, exc)
            continue
        subdirs: list[Path] = []
        for entry in entries:
            checked_entries += 1
            if deadline is not None and (checked_entries & 63) == 0 and time.monotonic() >= deadline:
                return
            name = entry.name
            if not name or name.startswith(".") or name == ".trash":
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    child_resolved = Path(entry.path).resolve()
                    if is_path_within(child_resolved, resolved_root, strict_child=True):
                        subdirs.append(child_resolved)
                    continue
                if not name.lower().endswith(".strm") or not entry.is_file(follow_symlinks=False):
                    continue
                resolved = Path(entry.path).resolve()
            except OSError as exc:
                logger.debug("解析 .strm 路径失败 path=%s err=%s", entry.path, exc)
                continue
            if not is_path_within(resolved, resolved_root, strict_child=True):
                continue
            yield resolved, resolved.relative_to(resolved_root).as_posix()
        # 逆序入栈保持按目录名正序遍历
        for sd in reversed(subdirs):
            stack.append(sd)


_iter_safe_strm_files = iter_safe_strm_files


_AUDIT_MAX_FILES = 20000
_AUDIT_ROUTE_MAX_FILES = 5000
_AUDIT_CACHE_TTL_SEC = 120.0
_AUDIT_TRUNCATED_CACHE_TTL_SEC = 20.0
_AUDIT_CACHE_MAX_SLOTS = 4
_audit_cache_lock = threading.Lock()
_audit_cache: dict[str, Any] = {"at": 0.0, "key": None, "result": None, "entries": {}}


def _audit_cache_ttl_for(cached_result: dict[str, Any] | None) -> float:
    if isinstance(cached_result, dict) and bool(cached_result.get("truncated")):
        return _AUDIT_TRUNCATED_CACHE_TTL_SEC
    return _AUDIT_CACHE_TTL_SEC


def _lookup_audit_cache_locked(cache_key: tuple[Any, ...], full_cache_key: tuple[Any, ...], now: float) -> dict[str, Any] | None:
    entries: dict[Any, tuple[float, dict[str, Any]]] = _audit_cache.setdefault("entries", {})
    for k in (full_cache_key, cache_key):
        hit = entries.get(k)
        if hit is not None:
            at_val, res_val = hit
            if (now - float(at_val or 0.0)) < _audit_cache_ttl_for(res_val):
                return res_val
    return None


def _store_audit_cache_locked(cache_key: tuple[Any, ...], result: dict[str, Any], now: float) -> None:
    entries: dict[Any, tuple[float, dict[str, Any]]] = _audit_cache.setdefault("entries", {})
    entries[cache_key] = (now, result)
    while len(entries) > _AUDIT_CACHE_MAX_SLOTS:
        oldest_key = min(entries.items(), key=lambda kv: kv[1][0])[0]
        entries.pop(oldest_key, None)
    _audit_cache["key"] = cache_key
    _audit_cache["result"] = result
    _audit_cache["at"] = now


def audit_strm_prefixes_cached(
    *,
    force: bool = False,
    max_files: int = _AUDIT_ROUTE_MAX_FILES,
    max_seconds: float = 8.0,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """F-057 / P0-2 / P2-2 (M-21) / M-16 / P1-R5: 多槽位配置敏感 TTL 缓存 + Single-Flight 的前缀审计（0 占用 DB 连接池）。"""
    from app.db.session import SessionLocal

    if config is None:
        with SessionLocal() as short_db:
            eff_config = _facade().load_effective_strm_config(short_db)
    else:
        eff_config = config
    cfg_prefix = str(eff_config.get("strm_prefix_url") or "").strip().rstrip("/")
    cfg_root = str(eff_config.get("strm_root_dir") or "/strm").strip() or "/strm"
    cache_key = (cfg_prefix, cfg_root, int(max_files))
    full_cache_key = (cfg_prefix, cfg_root, "full")

    with _audit_cache_lock:
        now = time.monotonic()
        if not force:
            hit = _lookup_audit_cache_locked(cache_key, full_cache_key, now)
            if hit is not None:
                return hit
        result = _facade()._audit_strm_prefixes_impl(
            eff_config,
            root_dir=None,
            max_files=max_files,
            max_seconds=max_seconds,
        )
        _store_audit_cache_locked(cache_key, result, time.monotonic())
        return result


def invalidate_strm_prefix_audit_cache() -> None:
    """前缀迁移/重写、配置修改或 STRM 重建后丢弃审计缓存。"""
    with _audit_cache_lock:
        _audit_cache["key"] = None
        _audit_cache["result"] = None
        _audit_cache["at"] = 0.0
        _audit_cache["entries"] = {}


def audit_strm_prefixes(
    db: Session,
    *,
    root_dir: str | None = None,
    max_files: int = _AUDIT_MAX_FILES,
) -> dict[str, Any]:
    """F-057: 扫描磁盘上现有 .strm 文件的首行地址前缀分布并与当前配置比对。"""
    config = _facade().load_effective_strm_config(db)
    return _facade()._audit_strm_prefixes_impl(config, root_dir=root_dir, max_files=max_files)


def _audit_strm_prefixes_impl(
    config: dict[str, Any],
    *,
    root_dir: str | None,
    max_files: int,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    eff_root = Path(str(root_dir or config.get("strm_root_dir") or "/strm").strip() or "/strm")
    configured_raw = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    configured_base = ""
    if configured_raw:
        try:
            configured_base = _normalize_strm_base(configured_raw)
        except ValueError:
            configured_base = configured_raw

    buckets: dict[str, dict[str, Any]] = {}
    total_files = 0
    invalid_files = 0
    truncated = False
    limit = max(1, int(max_files))
    deadline = (time.monotonic() + float(max_seconds)) if (max_seconds is not None and float(max_seconds) > 0) else None
    for fpath, rel in _iter_safe_strm_files(eff_root, deadline=deadline):
        if total_files >= limit or (deadline is not None and time.monotonic() >= deadline):
            truncated = True
            break
        total_files += 1
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline().strip()
        except OSError:
            invalid_files += 1
            continue
        m = _STRM_BASE_RE.match(first_line)
        if not m:
            invalid_files += 1
            continue
        base = m.group("base")
        entry = buckets.setdefault(base, {"base": base, "count": 0, "sample_paths": []})
        entry["count"] += 1
        if len(entry["sample_paths"]) < 3:
            entry["sample_paths"].append(rel)

    if deadline is not None and time.monotonic() >= deadline:
        truncated = True

    entries = sorted(buckets.values(), key=lambda x: (-int(x["count"]), str(x["base"])))
    mismatch = bool(configured_base and any(e["base"] != configured_base for e in entries))
    return {
        "root_dir": str(eff_root),
        "total_files": total_files,
        "invalid_files": invalid_files,
        "entries": entries,
        "configured_prefix": configured_base or configured_raw,
        "mismatch": mismatch,
        "truncated": truncated,
    }


def rewrite_strm_prefix(
    db: Session,
    *,
    new_prefix: str,
    old_prefix: str | None = None,
    root_dir: str | None = None,
    dry_run: bool = True,
    backup: bool = True,
    apply_to_config: bool = False,
) -> dict[str, Any]:
    """F-057: 原地替换 .strm 首行 scheme://host[:port] 前缀（幂等、不读缓存、不动 manifest）。"""
    new_base = _normalize_strm_base(new_prefix)
    old_base = _normalize_strm_base(old_prefix) if str(old_prefix or "").strip() else None

    config = _facade().load_effective_strm_config(db)
    eff_root = Path(str(root_dir or config.get("strm_root_dir") or "/strm").strip() or "/strm")
    if not eff_root.exists() or not eff_root.is_dir():
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "root_dir": str(eff_root),
            "scanned": 0,
            "changed": 0,
            "unchanged": 0,
            "skipped": [],
            "samples": [],
            "backup_path": None,
            "message": f"STRM 目录不存在：{eff_root}",
        }

    planned_changes: list[tuple[Path, str, str, str]] = []
    skipped: list[dict[str, str]] = []
    scanned = 0
    unchanged = 0
    for fpath, rel in _iter_safe_strm_files(eff_root):
        scanned += 1
        try:
            raw_text = fpath.read_text(encoding="utf-8")
        except OSError as exc:
            skipped.append({"path": rel, "reason": f"read_error: {exc}"})
            continue
        if not raw_text.strip():
            skipped.append({"path": rel, "reason": "empty_file"})
            continue
        lines = raw_text.splitlines(keepends=True)
        first = lines[0]
        ending = "\r\n" if first.endswith("\r\n") else ("\n" if first.endswith("\n") else "")
        first_stripped = first.rstrip("\r\n").strip()
        m = _STRM_BASE_RE.match(first_stripped)
        if not m:
            skipped.append({"path": rel, "reason": "invalid_url"})
            continue
        cur_base = m.group("base")
        rest = m.group("rest")
        if old_base and cur_base != old_base:
            unchanged += 1
            continue
        if cur_base == new_base:
            unchanged += 1
            continue
        after_first = f"{new_base}{rest}"
        after_full = after_first + ending + "".join(lines[1:])
        planned_changes.append((fpath, rel, first_stripped, after_first if dry_run else after_full))

    backup_path: str | None = None
    changed = len(planned_changes)
    samples = [
        {"path": rel, "before": before, "after": (after.splitlines()[0] if after else "")}
        for _, rel, before, after in planned_changes[:5]
    ]

    if not dry_run and changed > 0:
        if backup:
            backup_dir = Path(settings.resolved_app_data_dir) / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            zip_file = backup_dir / f"strm-backup-{ts}.zip"
            with zipfile.ZipFile(zip_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fpath, rel, _, _ in planned_changes:
                    zf.write(fpath, arcname=rel)
            backup_path = str(zip_file)

        for fpath, rel, _, new_content in planned_changes:
            try:
                fpath.write_text(new_content, encoding="utf-8")
            except OSError as exc:
                skipped.append({"path": rel, "reason": f"write_error: {exc}"})
                changed -= 1

    if not dry_run and apply_to_config:
        _facade().update_dl302_setting(db, payload={"strm_prefix_url": new_base})

    summary = (
        f"{'[预览] ' if dry_run else ''}替换 {changed}/{scanned} 个 .strm 播放地址前缀 → {new_base}"
        + (f"（未变 {unchanged}，跳过 {len(skipped)}）" if unchanged or skipped else "")
    )
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="strm_rewrite",
            action="dry_run" if dry_run else "apply",
            status="success",
            trigger="manual",
            target_type="strm",
            target_name=str(eff_root),
            summary=summary,
            detail={
                "new_prefix": new_base,
                "old_prefix": old_base,
                "scanned": scanned,
                "changed": changed,
                "unchanged": unchanged,
                "skipped_count": len(skipped),
                "backup_path": backup_path,
                "apply_to_config": bool(apply_to_config),
            },
        )
    except Exception:
        logger.warning("写入 strm_rewrite 运行日志失败", exc_info=True)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "root_dir": str(eff_root),
        "new_prefix": new_base,
        "old_prefix": old_base,
        "scanned": scanned,
        "changed": changed,
        "unchanged": unchanged,
        "skipped": skipped[:50],
        "samples": samples,
        "backup_path": backup_path,
        "applied_to_config": bool(not dry_run and apply_to_config),
        "message": summary,
    }


_PREFIX_AUDIT_JOB_NAMESPACE = "strm_prefix_audit"


def _run_full_strm_prefix_audit_job(ctx: Any, *, root_dir: str | None = None) -> dict[str, Any]:
    """v2.45.7: 后台异步全量不抽样 .strm 前缀审计作业（0 DB 长连接、流式 O(1) 内存、可取消）。"""
    from app.db.session import SessionLocal

    with SessionLocal() as short_db:
        config = _facade().load_effective_strm_config(short_db)

    eff_root = Path(str(root_dir or config.get("strm_root_dir") or "/strm").strip() or "/strm")
    configured_raw = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    configured_base = ""
    if configured_raw:
        try:
            configured_base = _normalize_strm_base(configured_raw)
        except ValueError:
            configured_base = configured_raw

    buckets: dict[str, dict[str, Any]] = {}
    total_files = 0
    invalid_files = 0
    cancelled = False

    ctx.update(stage="scanning", done=0, total=0, message=f"正在全量审计 {eff_root} ...")
    for fpath, rel in _iter_safe_strm_files(eff_root):
        if ctx.cancelled:
            cancelled = True
            break
        total_files += 1
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline().strip()
        except OSError:
            invalid_files += 1
        else:
            m = _STRM_BASE_RE.match(first_line)
            if not m:
                invalid_files += 1
            else:
                base = m.group("base")
                entry = buckets.setdefault(base, {"base": base, "count": 0, "sample_paths": []})
                entry["count"] += 1
                if len(entry["sample_paths"]) < 5:
                    entry["sample_paths"].append(rel)

        if total_files % 500 == 0:
            ctx.update(
                stage="scanning",
                done=total_files,
                total=0,
                message=f"已扫描 {total_files} 个 .strm（发现 {len(buckets)} 种前缀）",
            )

    entries = sorted(buckets.values(), key=lambda x: (-int(x["count"]), str(x["base"])))
    mismatch = bool(configured_base and any(e["base"] != configured_base for e in entries))
    result = {
        "root_dir": str(eff_root),
        "total_files": total_files,
        "invalid_files": invalid_files,
        "entries": entries,
        "configured_prefix": configured_base or configured_raw,
        "mismatch": mismatch,
        "truncated": False,
        "full_scan": True,
        "cancelled": cancelled,
    }
    if not cancelled and root_dir is None:
        with _audit_cache_lock:
            _store_audit_cache_locked(
                (
                    configured_raw,
                    str(config.get("strm_root_dir") or "/strm").strip() or "/strm",
                    "full",
                ),
                result,
                time.monotonic(),
            )

    ctx.update(
        stage="cancelled" if cancelled else "done",
        done=total_files,
        total=total_files,
        message=(
            f"全量审计已取消（已扫 {total_files} 个）"
            if cancelled
            else f"全量审计完成：共 {total_files} 个 .strm，{len(entries)} 种前缀"
        ),
    )
    return result


def submit_strm_prefix_audit_job(*, root_dir: str | None = None) -> dict[str, Any]:
    """提交 PB 级后台全量不抽样 STRM 前缀审计作业（单飞防重入，返回 job 快照）。"""
    from app.services.background_jobs import background_job_manager

    clean_root = str(root_dir or "").strip() or None
    dedup = f"root:{clean_root or 'default'}"
    snap = background_job_manager.submit(
        _PREFIX_AUDIT_JOB_NAMESPACE,
        lambda ctx: _run_full_strm_prefix_audit_job(ctx, root_dir=clean_root),
        name="STRM 全量前缀审计",
        dedup_key=dedup,
        on_duplicate="return_existing",
        max_concurrency=1,
        timeout_seconds=7200.0,
        stoppable=True,
        persist_oplog=False,
    )
    return {"ok": True, "async": True, **snap}


def get_strm_prefix_audit_job(job_id: str) -> dict[str, Any] | None:
    """查询后台 STRM 全量前缀审计作业进度与结果。"""
    from app.services.background_jobs import background_job_manager

    return background_job_manager.get(_PREFIX_AUDIT_JOB_NAMESPACE, str(job_id or "").strip())


def cancel_strm_prefix_audit_job(job_id: str) -> dict[str, Any] | None:
    """取消运行中或排队中的后台 STRM 全量前缀审计作业。"""
    from app.services.background_jobs import background_job_manager

    return background_job_manager.cancel(_PREFIX_AUDIT_JOB_NAMESPACE, str(job_id or "").strip())
