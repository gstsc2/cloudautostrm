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
_audit_cache_gen: int = 0
_audit_inflight: dict[tuple[Any, ...], threading.Event] = {}


def _audit_cache_ttl_for(cached_result: dict[str, Any] | None) -> float:
    if isinstance(cached_result, dict) and bool(cached_result.get("truncated")):
        return _AUDIT_TRUNCATED_CACHE_TTL_SEC
    return _AUDIT_CACHE_TTL_SEC


def _lookup_audit_cache_entry_locked(
    cache_key: tuple[Any, ...],
    full_cache_key: tuple[Any, ...],
    now: float,
) -> tuple[dict[str, Any] | None, bool]:
    entries: dict[Any, tuple[float, dict[str, Any]]] = _audit_cache.setdefault("entries", {})
    best_stale: tuple[float, dict[str, Any]] | None = None
    for k in (full_cache_key, cache_key):
        hit = entries.get(k)
        if hit is not None:
            at_val, res_val = hit
            at_f = float(at_val or 0.0)
            if (now - at_f) < _audit_cache_ttl_for(res_val):
                return res_val, True
            if best_stale is None or at_f > best_stale[0]:
                best_stale = (at_f, res_val)
    if best_stale is not None:
        return best_stale[1], False
    return None, False


def _lookup_audit_cache_locked(cache_key: tuple[Any, ...], full_cache_key: tuple[Any, ...], now: float) -> dict[str, Any] | None:
    res_val, is_fresh = _lookup_audit_cache_entry_locked(cache_key, full_cache_key, now)
    return res_val if is_fresh else None


def _store_audit_cache_locked(cache_key: tuple[Any, ...], result: dict[str, Any], now: float) -> None:
    entries: dict[Any, tuple[float, dict[str, Any]]] = _audit_cache.setdefault("entries", {})
    entries[cache_key] = (now, result)
    while len(entries) > _AUDIT_CACHE_MAX_SLOTS:
        oldest_key = min(entries.items(), key=lambda kv: kv[1][0])[0]
        entries.pop(oldest_key, None)
    _audit_cache["key"] = cache_key
    _audit_cache["result"] = result
    _audit_cache["at"] = now


def _trigger_swr_audit_refresh(
    eff_config: dict[str, Any],
    *,
    cache_key: tuple[Any, ...],
    max_files: int,
    max_seconds: float,
    gen_at_submit: int,
) -> None:
    """后台单飞刷新过期 STRM 前缀审计缓存，绝不阻塞调用线程。"""
    try:
        from app.services.background_jobs import background_job_manager, managed_job_registry

        if getattr(background_job_manager, "_shutdown_flag", False) or getattr(background_job_manager, "_shutdown", False):
            return
        dedup = f"swr:{cache_key[0]}:{cache_key[1]}:{cache_key[2]}"

        def _bg_worker(_cancel_ev: Any) -> dict[str, Any]:
            result = _facade()._audit_strm_prefixes_impl(
                eff_config,
                root_dir=None,
                max_files=max_files,
                max_seconds=max_seconds,
            )
            with _audit_cache_lock:
                if _audit_cache_gen == gen_at_submit:
                    _store_audit_cache_locked(cache_key, result, time.monotonic())
            return result

        managed_job_registry.submit(
            _PREFIX_AUDIT_JOB_NAMESPACE,
            _bg_worker,
            name="STRM 前缀审计缓存后台刷新",
            dedup_key=dedup,
        )
    except Exception as exc:
        logger.debug("trigger swr strm prefix audit refresh skipped: %s", exc)


def audit_strm_prefixes_cached(
    *,
    force: bool = False,
    max_files: int = _AUDIT_ROUTE_MAX_FILES,
    max_seconds: float = 8.0,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """F-057 / P0-2 / P2-2 (M-21) / M-16 / P1-R5: Stale-While-Revalidate + Single-Flight 前缀审计（扫盘零持锁）。"""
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

    wait_ev: threading.Event | None = None
    own_ev: threading.Event | None = None
    stale_to_return: dict[str, Any] | None = None
    gen_now = 0
    with _audit_cache_lock:
        now = time.monotonic()
        gen_now = _audit_cache_gen
        if not force:
            cached_val, is_fresh = _lookup_audit_cache_entry_locked(cache_key, full_cache_key, now)
            if cached_val is not None:
                if is_fresh:
                    return cached_val
                stale_to_return = cached_val
            else:
                existing_ev = _audit_inflight.get(cache_key)
                if existing_ev is not None:
                    wait_ev = existing_ev
                else:
                    own_ev = threading.Event()
                    _audit_inflight[cache_key] = own_ev

    if stale_to_return is not None:
        _trigger_swr_audit_refresh(
            eff_config,
            cache_key=cache_key,
            max_files=max_files,
            max_seconds=max_seconds,
            gen_at_submit=gen_now,
        )
        return stale_to_return

    if wait_ev is not None:
        wait_ev.wait(timeout=max(2.0, float(max_seconds or 8.0) + 5.0))
        with _audit_cache_lock:
            cached_val, _ = _lookup_audit_cache_entry_locked(cache_key, full_cache_key, time.monotonic())
            if cached_val is not None:
                return cached_val
            gen_now = _audit_cache_gen
            if not force and _audit_inflight.get(cache_key) is None:
                own_ev = threading.Event()
                _audit_inflight[cache_key] = own_ev

    # 锁外执行磁盘扫描，避免持锁阻塞其他前缀槽位或 invalidate；绝不劫持仍在途的 leader Event
    try:
        result = _facade()._audit_strm_prefixes_impl(
            eff_config,
            root_dir=None,
            max_files=max_files,
            max_seconds=max_seconds,
        )
        with _audit_cache_lock:
            if _audit_cache_gen == gen_now:
                _store_audit_cache_locked(cache_key, result, time.monotonic())
        return result
    finally:
        if own_ev is not None:
            with _audit_cache_lock:
                if _audit_inflight.get(cache_key) is own_ev:
                    _audit_inflight.pop(cache_key, None)
            own_ev.set()


def invalidate_strm_prefix_audit_cache() -> None:
    """前缀迁移/重写、配置修改或 STRM 重建后丢弃审计缓存。"""
    global _audit_cache_gen
    with _audit_cache_lock:
        _audit_cache_gen += 1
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


def _iter_audit_candidates(eff_root: Path, *, mode: str, limit: int, deadline: float | None):
    """优先从 DB `strm_manifest_entries` 按主键游标 O(1) 读取已纳管相对路径，避免大库全盘 scandir；无 DB 记录时回退磁盘遍历。"""
    from app.core.net_safety import is_path_within
    from app.db.session import SessionLocal
    from app.services.dl302_strm_parts import manifest_store as mstore

    if eff_root.is_dir():
        try:
            with SessionLocal() as db:
                rels = mstore.iter_db_manifest_rel_paths(db, root_dir=eff_root, mode=mode, limit=limit + 1)
            if rels:
                resolved_root = eff_root.resolve()
                for rel in rels:
                    if deadline is not None and time.monotonic() >= deadline:
                        return
                    cand = (resolved_root / rel).resolve()
                    if cand.is_file() and is_path_within(cand, resolved_root, strict_child=True):
                        yield cand, rel
                return
        except Exception as exc:
            logger.debug("audit_strm_prefixes DB manifest fastpath fallback to scandir: %s", exc)
    yield from _iter_safe_strm_files(eff_root, deadline=deadline)


def _audit_strm_prefixes_impl(
    config: dict[str, Any],
    *,
    root_dir: str | None,
    max_files: int,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    eff_root = Path(str(root_dir or config.get("strm_root_dir") or "/strm").strip() or "/strm")
    eff_mode = str(config.get("strm_mode") or "independent").strip().lower() or "independent"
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
    for fpath, rel in _iter_audit_candidates(eff_root, mode=eff_mode, limit=limit, deadline=deadline):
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

    from app.core.path_utils import write_world_readable_text

    samples: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    scanned = changed = unchanged = skipped_count = 0
    backup_path: str | None = None
    zf: zipfile.ZipFile | None = None

    def record_skip(path: str, reason: str) -> None:
        nonlocal skipped_count
        skipped_count += 1
        if len(skipped) < 50:
            skipped.append({"path": path, "reason": reason})

    try:
        for fpath, rel in _iter_safe_strm_files(eff_root):
            scanned += 1
            try:
                raw_text = fpath.read_text(encoding="utf-8")
            except OSError as exc:
                record_skip(rel, f"read_error: {exc}")
                continue
            if not raw_text.strip():
                record_skip(rel, "empty_file")
                continue
            lines = raw_text.splitlines(keepends=True)
            first = lines[0]
            first_stripped = first.rstrip("\r\n").strip()
            m = _STRM_BASE_RE.match(first_stripped)
            if not m:
                record_skip(rel, "invalid_url")
                continue
            cur_base = m.group("base")
            if (old_base and cur_base != old_base) or cur_base == new_base:
                unchanged += 1
                continue
            after_first = f"{new_base}{m.group('rest')}"
            if len(samples) < 5:
                samples.append({"path": rel, "before": first_stripped, "after": after_first})
            if dry_run:
                changed += 1
                continue

            ending = "\r\n" if first.endswith("\r\n") else ("\n" if first.endswith("\n") else "")
            after_full = after_first + ending + "".join(lines[1:])
            if backup:
                if zf is None:
                    backup_dir = Path(settings.resolved_app_data_dir) / "backups"
                    backup_dir.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
                    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
                    zip_file = backup_dir / f"strm-backup-{ts}.zip"
                    zf = zipfile.ZipFile(zip_file, "w", compression=zipfile.ZIP_DEFLATED)
                    backup_path = str(zip_file)
                zf.write(fpath, arcname=rel)
            try:
                write_world_readable_text(fpath, after_full)
            except OSError as exc:
                record_skip(rel, f"write_error: {exc}")
                continue
            changed += 1
    finally:
        if zf is not None:
            zf.close()

    if not dry_run and apply_to_config:
        _facade().update_dl302_setting(db, payload={"strm_prefix_url": new_base})

    summary = (
        f"{'[预览] ' if dry_run else ''}替换 {changed}/{scanned} 个 .strm 播放地址前缀 → {new_base}"
        + (f"（未变 {unchanged}，跳过 {skipped_count}）" if unchanged or skipped_count else "")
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
                "skipped_count": skipped_count,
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
        "skipped": skipped,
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
