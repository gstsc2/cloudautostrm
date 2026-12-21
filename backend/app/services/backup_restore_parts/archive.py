"""Bounded streaming verification before a restore can alter any database or credential (Phase 4-3 C-05)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any
import zipfile

from app.core.archive_safety import bounded_zip


def cas_backup_files(root: Path, limit: int) -> list[tuple[str, Path]]:
    """Only CAS assets are portable. Never follow a link into local engine state."""
    from app.core.net_safety import is_path_within

    def portable(path):
        return (path.name.casefold() not in {"strm-engine", "strm-quarantine"}
                and not path.is_symlink() and not getattr(path, "is_junction", lambda: False)())

    if not portable(root):
        return []
    root = root.resolve()
    files = []
    for directory, children, names in os.walk(root, followlinks=False):
        children[:] = [d for d in children if portable(Path(directory) / d)]
        for name in names:
            path = Path(directory) / name
            if path.suffix.lower() != ".cas" or not portable(path) or not path.is_file():
                continue
            if not is_path_within(path, root, strict_child=True):
                continue
            files.append(("cas_store/" + path.relative_to(root).as_posix(), path))
            if len(files) > limit:
                raise ValueError("安全限制：备份包成员数超出恢复上限")
    return sorted(files)


def open_backup_zip(target: Path | str):
    from app.services import backup_upload

    return bounded_zip(target, max_entries=backup_upload.MAX_BACKUP_ZIP_ENTRIES,
                       max_bytes=backup_upload.MAX_BACKUP_UNCOMPRESSED_BYTES,
                       max_member_bytes=backup_upload.MAX_BACKUP_MEMBER_BYTES)


def _scan_zip_directory_bounds(zf: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    from app.services.backup_restore import _validate_zip_member_path
    from app.services.backup_upload import MAX_BACKUP_MANIFEST_BYTES

    info_by_name = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        _validate_zip_member_path(info.filename, require_cas_store=info.filename.startswith("cas_store/"))
        info_by_name[info.filename] = info
    if "manifest.json" not in info_by_name:
        raise ValueError("备份包缺少 manifest.json，拒绝恢复")
    if info_by_name["manifest.json"].file_size > MAX_BACKUP_MANIFEST_BYTES:
        raise ValueError("安全限制：备份清单 manifest.json 体积超过上限")
    return info_by_name


def _stream_single_member(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    member_name: str,
    remaining_budget: int,
    *,
    member_cap: int,
    max_member_bytes: int,
    max_ratio: float,
    keep_bytes: bool = False,
    dest_file: Path | None = None,
) -> tuple[str, int, bytes | None]:
    cap = min(member_cap, max_member_bytes, max(0, remaining_budget))
    comp_size = max(1, int(info.compress_size or 0))
    hasher = hashlib.sha256()
    buf = bytearray() if keep_bytes else None
    got = 0
    out_fp = dest_file.open("wb") if dest_file is not None else None  # media-fs-perm: allowed-private-data
    try:
        with zf.open(info, "r") as fp:
            while True:
                chunk = fp.read(65536)
                if not chunk:
                    break
                got += len(chunk)
                if got > cap:
                    raise ValueError(f"安全限制：备份成员实际解压体积超过上限（{member_name}）")
                if got >= (1024 * 1024) and (got / comp_size) > max_ratio:
                    raise ValueError(f"安全限制：备份成员压缩比异常（{member_name}，疑似压缩炸弹）")
                hasher.update(chunk)
                if buf is not None:
                    buf.extend(chunk)
                if out_fp is not None:
                    out_fp.write(chunk)
    finally:
        if out_fp is not None:
            out_fp.close()
    if got != info.file_size:
        raise ValueError("备份成员实际解压体积与声明不符")
    return hasher.hexdigest(), got, (bytes(buf) if buf is not None else None)


def stream_verify_backup(
    target: Path | str,
    *,
    dry_run: bool = False,
    extract_dir: Path | None = None,
) -> dict[str, Any]:
    """Stream-verify ZIP members in 64 KiB chunks with bounded RSS, unified ratio/special-file/duplicate checks."""
    from app.services.backup_restore import _validate_zip_member_path
    from app.services.backup_upload import (
        MAX_BACKUP_COMPRESSION_RATIO as _MAX_RATIO,
        MAX_BACKUP_MANIFEST_BYTES as _MAX_ZIP_MANIFEST_BYTES,
        MAX_BACKUP_MEMBER_BYTES as _MAX_ZIP_MEMBER_BYTES,
        MAX_BACKUP_UNCOMPRESSED_BYTES as _MAX_ZIP_TOTAL_BYTES,
    )

    with open_backup_zip(target) as zf:
        info_by_name = _scan_zip_directory_bounds(zf)
        names = set(info_by_name.keys())
        actual_total_bytes = 0
        _, m_len, manifest_raw = _stream_single_member(
            zf,
            info_by_name["manifest.json"],
            "manifest.json",
            _MAX_ZIP_TOTAL_BYTES,
            member_cap=_MAX_ZIP_MANIFEST_BYTES,
            max_member_bytes=_MAX_ZIP_MEMBER_BYTES,
            max_ratio=_MAX_RATIO,
            keep_bytes=True,
        )
        assert manifest_raw is not None
        actual_total_bytes += m_len
        manifest = json.loads(manifest_raw.decode("utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("备份包 manifest.json 格式非法")
        expected_hashes = manifest.get("sha256")
        if not isinstance(expected_hashes, dict):
            raise ValueError("备份包 manifest.json 缺少 sha256 校验清单")

        unsigned_members = sorted(n for n in names if n != "manifest.json" and n not in expected_hashes)
        if unsigned_members:
            raise ValueError(f"备份包包含未纳入清单校验的成员：{unsigned_members[0]}")

        verified_files: list[str] = []
        verified_payloads: dict[str, bytes] = {}
        cas_store_files: dict[str, bytes] = {}
        cas_store_count = 0
        sqlite_path_out: Path | None = None
        dl302_path_out: Path | None = None
        mysql_json_path_out: Path | None = None
        member_sizes: dict[str, int] = {}

        small_in_mem = {"config_export.json", "secrets.json", "license.json", "license_device_key.json", "license_state.json"}
        for rel, exp in expected_hashes.items():
            rel_str = str(rel or "")
            _validate_zip_member_path(rel_str, require_cas_store=rel_str.startswith("cas_store/"))
            if rel_str not in names:
                raise ValueError(f"备份包缺失文件：{rel_str}")
            is_small = rel_str in small_in_mem or rel_str.startswith("license")
            keep_in_ram = is_small or (not dry_run and extract_dir is None)
            dest_path: Path | None = None
            if extract_dir is not None and rel_str in {"database.sqlite3", "dl302.sqlite3", "database.mysql.json"}:
                dest_path = extract_dir / rel_str
                keep_in_ram = False
            elif extract_dir is not None and rel_str.startswith("cas_store/"):
                if not dry_run:
                    rel_cas = rel_str[len("cas_store/"):]
                    dest_path = extract_dir / "cas_store" / rel_cas
                keep_in_ram = False

            if dest_path is not None and not dest_path.resolve().is_relative_to(extract_dir.resolve()):
                raise ValueError("备份成员超出解压目录")
            if dest_path is not None:
                dest_path.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
            actual_sha, size_n, raw_bytes = _stream_single_member(
                zf,
                info_by_name[rel_str],
                rel_str,
                _MAX_ZIP_TOTAL_BYTES - actual_total_bytes,
                member_cap=_MAX_ZIP_MEMBER_BYTES,
                max_member_bytes=_MAX_ZIP_MEMBER_BYTES,
                max_ratio=_MAX_RATIO,
                keep_bytes=keep_in_ram,
                dest_file=dest_path,
            )
            actual_total_bytes += size_n
            if actual_total_bytes > _MAX_ZIP_TOTAL_BYTES:
                raise ValueError("安全限制：备份包总解压体积超过上限，拒绝恢复")
            if not isinstance(exp, str) or actual_sha != exp:
                raise ValueError(f"备份文件校验失败（SHA256 不匹配）：{rel_str}")

            verified_files.append(rel_str)
            member_sizes[rel_str] = size_n
            if raw_bytes is not None:
                verified_payloads[rel_str] = raw_bytes
            if rel_str == "database.sqlite3" and dest_path is not None:
                sqlite_path_out = dest_path
            elif rel_str == "dl302.sqlite3" and dest_path is not None:
                dl302_path_out = dest_path
            elif rel_str == "database.mysql.json" and dest_path is not None:
                mysql_json_path_out = dest_path
            elif rel_str.startswith("cas_store/"):
                cas_store_count += 1
                if raw_bytes is not None:
                    cas_store_files[rel_str[len("cas_store/"):]] = raw_bytes

        config_data = (
            json.loads(verified_payloads["config_export.json"].decode("utf-8"))
            if "config_export.json" in verified_payloads
            else None
        )

    return {
        "manifest": manifest,
        "config_data": config_data,
        "verified_files": verified_files,
        "verified_payloads": verified_payloads,
        "member_sizes": member_sizes,
        "cas_store_files": cas_store_files,
        "cas_store_count": cas_store_count,
        "sqlite_path": sqlite_path_out,
        "dl302_path": dl302_path_out,
        "mysql_json_path": mysql_json_path_out,
        "has_db_snapshot": "database.sqlite3" in verified_files,
        "has_mysql_snapshot": "database.mysql.json" in verified_files,
        "has_dl302_snapshot": "dl302.sqlite3" in verified_files,
        "has_secrets": "secrets.json" in verified_files,
    }


def read_verified_backup(target, *, dry_run: bool = False):
    """Backwards-compatible wrapper over streaming verifier (bounded RAM when `dry_run=True`)."""
    res = stream_verify_backup(target, dry_run=dry_run)
    verified_payloads = res["verified_payloads"]
    return (
        verified_payloads.get("database.sqlite3"),
        verified_payloads.get("dl302.sqlite3"),
        verified_payloads.get("secrets.json"),
        res["cas_store_files"],
        verified_payloads,
        res["config_data"],
        res["manifest"],
    )
