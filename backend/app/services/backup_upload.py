"""本地 .zip 备份快照受权上传与深度安全校验服务（ZipSlip / 软链 / 魔数 / 体积硬门禁）。"""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import logging
import os
from pathlib import Path, PurePosixPath
import secrets
import stat
from typing import Any
import zipfile

from app.services import backup_restore

logger = logging.getLogger(__name__)

def _parse_env_mb(name: str, default_mb: int, *, lo: int = 16, hi: int = 8192) -> int:
    raw = str(os.getenv(name) or "").strip()
    if not raw:
        return default_mb * 1024 * 1024
    try:
        return max(lo, min(hi, int(raw))) * 1024 * 1024
    except ValueError:
        return default_mb * 1024 * 1024


MAX_BACKUP_UPLOAD_BYTES = _parse_env_mb("BACKUP_UPLOAD_MAX_MB", 512)  # 默认 512 MiB（可配，PM-19）
MAX_BACKUP_ZIP_ENTRIES = 10000
MAX_BACKUP_MEMBER_BYTES = _parse_env_mb("BACKUP_MAX_MEMBER_MB", 1024)  # 单成员上限默认 1 GiB（与 restore 共用契约）
MAX_BACKUP_UNCOMPRESSED_BYTES = _parse_env_mb("BACKUP_UPLOAD_MAX_UNCOMPRESSED_MB", 2048)  # 默认 2 GiB 防压缩炸弹（与 restore 共用契约）
MAX_BACKUP_MANIFEST_BYTES = 2 * 1024 * 1024  # 2 MiB manifest.json 上限
MAX_BACKUP_COMPRESSION_RATIO = 100.0  # 单成员 >1 MiB 时最大允许解压放大比，拦截 deflate 压缩炸弹
_READ_CHUNK_BYTES = 64 * 1024
_ZIP_LOCAL_HEADER_MAGIC = b"PK\x03\x04"
_KNOWN_BACKUP_PAYLOAD_FILES: frozenset[str] = frozenset(
    {"config_export.json", "database.sqlite3", "database.mysql.json", "dl302.sqlite3", "secrets.json"}
)


def read_bounded_zip_manifest(zf: zipfile.ZipFile, max_bytes: int = MAX_BACKUP_MANIFEST_BYTES) -> dict[str, Any]:
    """有界读取备份 ZIP 内 manifest.json（默认上限 2 MiB），防伪造头解压放大 OOM。"""
    with zf.open("manifest.json", "r") as mfp:
        raw = mfp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        return {}
    parsed = json.loads(raw.decode("utf-8"))
    return parsed if isinstance(parsed, dict) else {}


def _is_known_backup_member(norm_path: str) -> bool:
    if norm_path in _KNOWN_BACKUP_PAYLOAD_FILES:
        return True
    return norm_path.startswith("cas_store/") and norm_path.lower().endswith(".cas")


def _validate_zip_members_from_source(source: Any) -> list[str]:
    """严格校验 ZIP 成员路径、真实流式解压体积与合法备份快照结构（防 ZipSlip / 软链 / 篡改头压缩炸弹）。"""
    try:
        zf = zipfile.ZipFile(source, mode="r")
    except (zipfile.BadZipFile, RuntimeError, ValueError) as exc:
        raise ValueError(f"上传文件不是合法的 ZIP 压缩包：{exc}") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise ValueError("ZIP 压缩包为空，不包含任何备份文件")
        if len(infos) > MAX_BACKUP_ZIP_ENTRIES:
            raise ValueError(f"ZIP 内成员数量过多（>{MAX_BACKUP_ZIP_ENTRIES}），已拒绝")

        total_uncompressed = 0
        member_names: list[str] = []
        seen_names: set[str] = set()
        has_manifest = False
        has_payload_member = False

        for info in infos:
            name = str(info.filename or "")
            if not name or "\x00" in name:
                raise ValueError("ZIP 成员路径包含非法空字节")
            if name.startswith("/") or name.startswith("\\"):
                raise ValueError(f"ZIP 成员包含非法绝对路径：{name}")
            norm = name.replace("\\", "/")
            parts = PurePosixPath(norm).parts
            if not parts or any(part in ("..", "") for part in parts):
                raise ValueError(f"ZIP 成员包含路径穿越（..）：{name}")
            if ":" in parts[0]:
                raise ValueError(f"ZIP 成员包含非法盘符路径：{name}")

            unix_mode = (int(info.external_attr or 0) >> 16) & 0xFFFF
            file_type = stat.S_IFMT(unix_mode)
            if file_type == stat.S_IFLNK:
                raise ValueError(f"安全拦截：ZIP 内禁止包含符号链接成员（{name}）")
            if file_type and file_type not in (stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f"安全拦截：ZIP 内包含不支持的特殊文件类型（{name}）")

            if info.is_dir():
                continue
            if norm in seen_names:
                raise ValueError(f"安全拦截：ZIP 内包含重复成员名（{norm}）")
            seen_names.add(norm)

            # 流式分块读取真实解压字节（不信任中央目录中可能被篡改的 info.file_size）
            is_manifest = norm == "manifest.json"
            manifest_buf = bytearray() if is_manifest else None
            member_real_bytes = 0
            comp_size = max(1, int(info.compress_size or 0))
            try:
                with zf.open(info, "r") as zfp:
                    while True:
                        chunk = zfp.read(_READ_CHUNK_BYTES)
                        if not chunk:
                            break
                        member_real_bytes += len(chunk)
                        if member_real_bytes > MAX_BACKUP_MEMBER_BYTES:
                            raise ValueError(
                                f"安全拦截：ZIP 单成员体积超出恢复上限（{name} > {MAX_BACKUP_MEMBER_BYTES // (1024 * 1024)} MB）"
                            )
                        if member_real_bytes >= (1024 * 1024) and (member_real_bytes / comp_size) > MAX_BACKUP_COMPRESSION_RATIO:
                            raise ValueError(
                                f"安全拦截：ZIP 成员压缩比异常（{name}，疑似压缩炸弹），已拒绝"
                            )
                        total_uncompressed += len(chunk)
                        if total_uncompressed > MAX_BACKUP_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f"安全拦截：ZIP 真实解压后总体积超出安全上限（{MAX_BACKUP_UNCOMPRESSED_BYTES // (1024 * 1024)} MB）"
                            )
                        if is_manifest:
                            if member_real_bytes > MAX_BACKUP_MANIFEST_BYTES:
                                raise ValueError("安全拦截：manifest.json 真实解压体积超出上限（2 MB）")
                            assert manifest_buf is not None
                            manifest_buf.extend(chunk)
            except (zipfile.BadZipFile, RuntimeError) as exc:
                raise ValueError(f"ZIP 成员损坏或无法安全解压（{name}）：{exc}") from exc

            if is_manifest:
                try:
                    manifest_obj = json.loads(bytes(manifest_buf or b"").decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise ValueError(f"manifest.json 不是有效的 UTF-8 JSON：{exc}") from exc
                if not isinstance(manifest_obj, dict):
                    raise ValueError("manifest.json 顶层必须为 JSON 对象")
                has_manifest = True
            elif _is_known_backup_member(norm):
                has_payload_member = True

            member_names.append(norm)

        if not member_names:
            raise ValueError("ZIP 压缩包中未包含有效备份文件")
        if not has_manifest:
            raise ValueError("不是有效的 cloudautostrm 备份快照（缺少 manifest.json 清单）")
        if not has_payload_member:
            raise ValueError("备份快照缺少有效的配置或数据库成员（需包含 config_export.json / database.sqlite3 等）")
        return member_names


def _validate_zip_members(raw: bytes) -> list[str]:
    return _validate_zip_members_from_source(io.BytesIO(raw))


def save_uploaded_backup_zip_file(*, original_filename: str, temp_zip_path: Path, size_bytes: int) -> dict[str, Any]:
    """PM-19 流式零内存落盘版：直接从磁盘临时文件校验魔数与 ZIP 成员并原子移入受管 backups 目录。"""
    clean_orig = Path(str(original_filename or "").strip()).name
    if not clean_orig or not clean_orig.lower().endswith(".zip"):
        raise ValueError("仅允许上传 .zip 格式的备份压缩包")
    if size_bytes <= 0 or not temp_zip_path.exists():
        raise ValueError("上传的备份文件为空")
    if size_bytes > MAX_BACKUP_UPLOAD_BYTES:
        raise ValueError(f"备份压缩包体积超过上限（最大 {MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024)} MB）")
    with temp_zip_path.open("rb") as fp:
        head = fp.read(4)
    if head != _ZIP_LOCAL_HEADER_MAGIC:
        raise ValueError("文件魔数校验失败：不是有效的 ZIP 压缩包（缺少 PK\\x03\\x04 文件头）")

    members = _validate_zip_members_from_source(temp_zip_path)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    rand_tag = secrets.token_hex(4)
    safe_name = f"cloudautostrm-backup-{stamp}-up_{rand_tag}.zip"
    target = backup_restore.validate_backup_filename(safe_name)
    os.replace(str(temp_zip_path), str(target))
    try:
        os.chmod(target, 0o600)
    except OSError as exc:
        logger.debug("设置上传备份 600 权限略过: %s", exc)

    return {
        "ok": True,
        "filename": safe_name,
        "size_bytes": int(size_bytes),
        "files": members[:100],
        "has_database_snapshot": ("database.sqlite3" in members or "database.mysql.json" in members),
        "message": f"已上传备份快照 {safe_name}（共 {len(members)} 个文件）",
    }


def save_uploaded_backup_zip(*, original_filename: str, content: bytes) -> dict[str, Any]:
    """校验并落盘受权上传的本地 .zip 备份快照至受管 backups 目录。"""
    clean_orig = Path(str(original_filename or "").strip()).name
    if not clean_orig or not clean_orig.lower().endswith(".zip"):
        raise ValueError("仅允许上传 .zip 格式的备份压缩包")
    if not content:
        raise ValueError("上传的备份文件为空")
    if len(content) > MAX_BACKUP_UPLOAD_BYTES:
        raise ValueError(f"备份压缩包体积超过上限（最大 {MAX_BACKUP_UPLOAD_BYTES // (1024 * 1024)} MB）")
    if content[:4] != _ZIP_LOCAL_HEADER_MAGIC:
        raise ValueError("文件魔数校验失败：不是有效的 ZIP 压缩包（缺少 PK\\x03\\x04 文件头）")

    members = _validate_zip_members(content)

    root = backup_restore.backup_dir().resolve()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    rand_tag = secrets.token_hex(4)
    safe_name = f"cloudautostrm-backup-{stamp}-up_{rand_tag}.zip"
    target = backup_restore.validate_backup_filename(safe_name)
    tmp_name = f".tmpupload-{secrets.token_hex(6)}.zip"
    tmp_path = root / tmp_name

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o600)  # media-fs-perm: allowed-private-data
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(content)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError as exc:
            logger.debug("清理临时上传备份文件失败: %s", exc)
        raise

    return {
        "ok": True,
        "filename": safe_name,
        "size_bytes": len(content),
        "files": members[:100],
        "has_database_snapshot": ("database.sqlite3" in members or "database.mysql.json" in members),
        "message": f"已上传备份快照 {safe_name}（共 {len(members)} 个文件）",
    }
