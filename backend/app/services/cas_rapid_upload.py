"""v2.32.0: 自研多网盘原生秒传（Rapid Upload）协议调度器（零 Go dl302 依赖）。

已实现协议：
- `cloud189`（天翼云盘）：复用 `cloud189_upload.rapid_upload_file()`（`initMultiUpload(lazyCheck=0)` 命中 `fileDataExists=1` 后直接 `commitMultiUploadFile`）；
- `quark` / `uc`（夸克/UC 网盘）：`/1/clouddrive/file/upload/pre` + `/1/clouddrive/file/update/hash`（`md5` + `sha1`）；
- `123pan`（123 云盘）：`/b/api/file/upload_request`（`etag=md5` + `size`，命中 `reuse=True`）；
- `cloud139`（中国移动云盘）：`/hcy/file/create`（`contentHash=sha256` + `size`，命中 `rapidUpload=True`）；
- `115`（115 网盘）：`uplb.115.com/4.0/initupload.php`（`sha1` + `pre_sha1` + 按需 Range 区间二次校验）；
- `aliyun`（阿里云盘）：`v2/file/create_with_proof`（`sha1` + `proof_code` 命中 `rapid_upload=True`）。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import logging
import mimetypes
import time
from typing import Any
from urllib.parse import quote

import requests

from app.services import cloud189_upload

logger = logging.getLogger(__name__)

RAPID_UPLOAD_DRIVES = ("cloud189", "115", "cloud139", "123pan", "quark", "uc", "aliyun")


@dataclass(frozen=True, slots=True)
class FileHashes:
    size: int
    md5: str
    sha1: str
    sha256: str
    pre_sha1: str
    pre_md5: str
    slice_md5: str


@dataclass(frozen=True, slots=True)
class RapidUploadResult:
    drive_type: str
    matched: bool
    file_id: str = ""
    remote_path: str = ""
    reason: str = ""
    reused: bool = False


@dataclass(frozen=True, slots=True)
class RapidProbeResult:
    """只读秒传试算结果（严格不落文件、不建目录）。"""

    drive_type: str
    probe_mode: str  # "protocol_check_only" | "read_only_precheck" | "unsupported"
    matched: bool | None  # True/False 表示协议级真实探查结果；None 表示该盘命中即原子写文件，只读试算不写盘
    ready: bool
    file_created: bool = False
    required_hashes: tuple[str, ...] = ()
    missing_hashes: tuple[str, ...] = ()
    reason: str = ""


_DRIVE_REQUIRED_HASHES: dict[str, tuple[str, ...]] = {
    "cloud189": ("md5", "slice_md5"),
    "quark": ("md5", "sha1"),
    "uc": ("md5", "sha1"),
    "123pan": ("md5",),
    "cloud139": ("sha256",),
    "115": ("sha1", "pre_sha1"),
    "aliyun": ("sha1",),
}


def _extract_fid_from_result(res: Any) -> str:
    if isinstance(res, str):
        return res.strip()
    if not isinstance(res, dict):
        return ""
    fid = str(res.get("fid") or res.get("id") or res.get("file_id") or "").strip()
    if fid:
        return fid
    data = res.get("data")
    if isinstance(data, dict):
        fid = str(data.get("fid") or data.get("id") or data.get("file_id") or "").strip()
        if fid:
            return fid
    return ""


def _fetch_bounded_range(url: str, headers: dict[str, str], start: int, end: int, *, timeout: int = 20) -> bytes:
    """流式按 Range 限字节读取，防止上游忽略 Range 返回 200 整文件触发 OOM。"""
    max_bytes = max(1, int(end) - int(start) + 1)
    r_hdrs = dict(headers or {})
    r_hdrs["Range"] = f"bytes={int(start)}-{int(end)}"
    with requests.get(url, headers=r_hdrs, stream=True, timeout=timeout) as r_piece:
        if r_piece.status_code == 206 or (r_piece.status_code == 200 and int(start) == 0):
            chunks: list[bytes] = []
            got = 0
            for chunk in r_piece.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                need = max_bytes - got
                if need <= 0:
                    break
                chunks.append(chunk[:need])
                got += min(len(chunk), need)
                if got >= max_bytes:
                    break
            return b"".join(chunks)
    return b""


def _ensure_remote_dir(adapter: Any, dir_path: str) -> str:
    """确保目标网盘目录存在并返回其 fid（兼容各适配器 mkdir / get_fids 接口，非根路径失败时显式报错不落根目录）。"""
    clean = "/" + str(dir_path or "").strip().strip("/")
    if clean == "/":
        adapter_cls_l = type(adapter).__name__.lower()
        adapter_dt = str(getattr(adapter, "DRIVE_TYPE", "") or "").lower()
        if "189" in adapter_cls_l or adapter_dt == "cloud189":
            return "-11"
        if "139" in adapter_cls_l or adapter_dt == "cloud139":
            return "/"
        return "0"
    mkdir_fn = getattr(adapter, "mkdir", None)
    if callable(mkdir_fn):
        try:
            res = mkdir_fn(clean)
            fid = _extract_fid_from_result(res)
            if fid:
                return fid
        except Exception as exc:
            logger.debug("cas_rapid_upload mkdir(%s) failed: %s", clean, exc)
    get_fids = getattr(adapter, "get_fids", None)
    if callable(get_fids):
        try:
            rows = get_fids([clean])
            if isinstance(rows, list) and rows:
                fid = _extract_fid_from_result(rows[0])
                if fid:
                    return fid
        except Exception as exc:
            logger.debug("cas_rapid_upload get_fids(%s) failed: %s", clean, exc)
    raise RuntimeError(f"无法创建或定位目标目录 {clean}（为防止文件误落根目录已中止秒传）")


def _rapid_cloud189(
    adapter: Any,
    *,
    parent_path: str,
    file_name: str,
    hashes: FileHashes,
    overwrite: bool = False,
) -> RapidUploadResult:
    parent_fid = _ensure_remote_dir(adapter, parent_path)
    res = cloud189_upload.rapid_upload_file(
        adapter,
        parent_folder_id=parent_fid,
        file_name=file_name,
        file_size=hashes.size,
        file_md5=hashes.md5,
        slice_md5=hashes.slice_md5 or hashes.md5,
        overwrite=overwrite,
    )
    if res.get("matched"):
        remote_path = f"{parent_path.rstrip('/')}/{file_name}"
        return RapidUploadResult(
            drive_type="cloud189",
            matched=True,
            file_id=str(res.get("file_id") or ""),
            remote_path=remote_path,
        )
    return RapidUploadResult(
        drive_type="cloud189",
        matched=False,
        reason=str(res.get("reason") or "未命中天翼秒传"),
    )


def _rapid_quark_like(
    adapter: Any,
    drive_type: str,
    *,
    parent_path: str,
    file_name: str,
    hashes: FileHashes,
) -> RapidUploadResult:
    base_url = str(getattr(adapter, "BASE_URL", "") or (
        "https://drive-pc.quark.cn" if drive_type == "quark" else "https://pc-api.uc.cn"
    )).rstrip("/")
    pr = "ucpro" if drive_type == "quark" else "UCBrowser"
    parent_fid = _ensure_remote_dir(adapter, parent_path)
    if not parent_fid:
        parent_fid = "0"
    mime = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
    now_ms = int(time.time() * 1000)
    headers = dict(getattr(adapter, "headers", None) or {})
    cookie = str(getattr(adapter, "cookie", "") or "").strip()
    if cookie and "Cookie" not in headers and "cookie" not in headers:
        headers["Cookie"] = cookie
    headers.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
    headers.setdefault("Content-Type", "application/json")
    params = {"pr": pr, "fr": "pc"}
    pre_payload = {
        "ccp_hash_update": True,
        "dir_name": "",
        "file_name": file_name,
        "format_type": mime,
        "l_created_at": now_ms,
        "l_updated_at": now_ms,
        "pdir_fid": parent_fid,
        "size": hashes.size,
    }
    resp = requests.post(f"{base_url}/1/clouddrive/file/upload/pre", params=params, json=pre_payload, headers=headers, timeout=15)
    if resp.status_code != 200:
        return RapidUploadResult(drive_type=drive_type, matched=False, reason=f"upload/pre HTTP {resp.status_code}")
    data = (resp.json() or {}).get("data") or {}
    if data.get("finish"):
        return RapidUploadResult(
            drive_type=drive_type,
            matched=True,
            file_id=str(data.get("fid") or ""),
            remote_path=f"{parent_path.rstrip('/')}/{file_name}",
        )
    task_id = str(data.get("task_id") or "").strip()
    if not task_id:
        return RapidUploadResult(drive_type=drive_type, matched=False, reason="upload/pre 未返回 task_id")
    hash_resp = requests.post(
        f"{base_url}/1/clouddrive/file/update/hash",
        params=params,
        json={"md5": hashes.md5.lower(), "sha1": hashes.sha1.lower(), "task_id": task_id},
        headers=headers,
        timeout=15,
    )
    if hash_resp.status_code != 200:
        return RapidUploadResult(drive_type=drive_type, matched=False, reason=f"update/hash HTTP {hash_resp.status_code}")
    hdata = (hash_resp.json() or {}).get("data") or {}
    if hdata.get("finish"):
        return RapidUploadResult(
            drive_type=drive_type,
            matched=True,
            file_id=str(hdata.get("fid") or data.get("fid") or ""),
            remote_path=f"{parent_path.rstrip('/')}/{file_name}",
        )
    return RapidUploadResult(drive_type=drive_type, matched=False, reason="云端无匹配秒传指纹")


def _rapid_123pan(
    adapter: Any,
    *,
    parent_path: str,
    file_name: str,
    hashes: FileHashes,
) -> RapidUploadResult:
    ensure_login = getattr(adapter, "_ensure_login", None)
    if callable(ensure_login):
        ensure_login()
    token = str(getattr(adapter, "_access_token", "") or getattr(adapter, "access_token", "") or "").strip()
    if not token:
        return RapidUploadResult(drive_type="123pan", matched=False, reason="123 云盘缺少访问令牌")
    parent_fid = _ensure_remote_dir(adapter, parent_path)
    parent_id = int(parent_fid) if str(parent_fid).isdigit() else 0
    headers = {
        "Authorization": f"Bearer {token}",
        "Platform": "web",
        "App-Version": "3",
        "Content-Type": "application/json",
    }
    payload = {
        "driveId": 0,
        "etag": hashes.md5.lower(),
        "fileName": file_name,
        "parentFileId": parent_id,
        "size": hashes.size,
        "type": 0,
        "duplicate": 2,
    }
    resp = requests.post("https://www.123pan.com/b/api/file/upload_request", json=payload, headers=headers, timeout=15)
    if resp.status_code != 200:
        return RapidUploadResult(drive_type="123pan", matched=False, reason=f"upload_request HTTP {resp.status_code}")
    body = resp.json() or {}
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    if data.get("Reuse") or data.get("reuse"):
        fid = str(data.get("FileId") or data.get("fileId") or "")
        return RapidUploadResult(
            drive_type="123pan",
            matched=True,
            file_id=fid,
            remote_path=f"{parent_path.rstrip('/')}/{file_name}",
        )
    return RapidUploadResult(drive_type="123pan", matched=False, reason="123 云端未命中秒传")


_CLOUD139_PART_SIZE_SMALL = 100 * 1024 * 1024  # 100 MiB（<= 30 GiB）
_CLOUD139_PART_SIZE_LARGE = 512 * 1024 * 1024  # 512 MiB（> 30 GiB，如 50GB+ 蓝光原盘）
_CLOUD139_LARGE_FILE_THRESHOLD = 30 * 1024 * 1024 * 1024
_CLOUD139_MAX_INIT_PARTS = 100


def _build_cloud139_part_infos(file_size: int) -> list[dict[str, Any]]:
    """按移动云盘个人云 /hcy/file/create 协议构造分片元数据。

    协议来源与边界（核对自 OpenListTeam/OpenList `drivers/139/driver.go`）：
    - `size > 30 GiB` 时单分片取 `512 MiB`，其余取 `100 MiB`；
    - `/hcy/file/create` 初始请求按上游接口上限固定仅携带前 `100` 个 `partInfos`
      （`firstPartInfos = partInfos[:100]`）；
    - 本模块仅做秒传判定（云端按全文件 `contentHash` SHA-256 与 `size` 命中后直接返回
      `exist=true` / `rapidUpload=true`，不会进入非秒传的分批 `/file/getUploadUrl` 实体上传流程）。
      注：`> 50 GiB`（超过 100×512 MiB）超大文件在 139 线上秒传尚未实机验证。
    """
    size = max(0, int(file_size or 0))
    if size == 0:
        return [{"partNumber": 1, "partSize": 0, "parallelHashCtx": {"partOffset": 0}}]
    part_size = _CLOUD139_PART_SIZE_LARGE if size > _CLOUD139_LARGE_FILE_THRESHOLD else _CLOUD139_PART_SIZE_SMALL
    parts: list[dict[str, Any]] = []
    offset = 0
    part_no = 1
    while offset < size and len(parts) < _CLOUD139_MAX_INIT_PARTS:
        cur_size = min(part_size, size - offset)
        parts.append(
            {
                "partNumber": part_no,
                "partSize": cur_size,
                "parallelHashCtx": {"partOffset": offset},
            }
        )
        offset += cur_size
        part_no += 1
    return parts


def _rapid_cloud139(
    adapter: Any,
    *,
    parent_path: str,
    file_name: str,
    hashes: FileHashes,
) -> RapidUploadResult:
    ensure_auth = getattr(adapter, "_ensure_authenticated", None) or getattr(adapter, "_ensure_login", None)
    if callable(ensure_auth):
        ensure_auth()
    elif not getattr(adapter, "is_active", False):
        init_fn = getattr(adapter, "init", None)
        if callable(init_fn):
            init_fn()
    parent_fid = _ensure_remote_dir(adapter, parent_path) or "/"
    if parent_fid in ("", "0"):
        parent_fid = "/"
    kd_post = getattr(adapter, "_personal_kd_post", None)
    legacy_post = getattr(adapter, "_personal_post", None) or getattr(adapter, "_post_hcy", None)
    if not callable(kd_post) and not callable(legacy_post):
        return RapidUploadResult(drive_type="cloud139", matched=False, reason="移动云盘适配器未开放 hcy 创建接口")
    file_size = int(hashes.size)
    part_infos = _build_cloud139_part_infos(file_size)
    payload = {
        "parentFileId": parent_fid,
        "name": file_name,
        "type": "file",
        "size": file_size,
        "fileRenameMode": "auto_rename",
        "contentHash": hashes.sha256.lower(),
        "contentHashAlgorithm": "SHA256",
        "contentType": "application/octet-stream",
        "parallelUpload": False,
        "partInfos": part_infos,
    }
    try:
        if callable(kd_post):
            resp = kd_post("/hcy/file/create", payload, parent_fid)
        else:
            resp = legacy_post("/hcy/file/create", payload)
    except Exception as exc:
        err_text = str(exc).strip() or type(exc).__name__
        return RapidUploadResult(
            drive_type="cloud139",
            matched=False,
            reason=f"移动云盘 /hcy/file/create 失败：{err_text[:240]}",
        )
    data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else (resp if isinstance(resp, dict) else {})
    file_id = str(data.get("fileId") or data.get("file_id") or data.get("id") or "").strip()
    if (data.get("rapidUpload") or data.get("exist")) and file_id:
        actual_name = str(data.get("fileName") or data.get("name") or file_name).strip() or file_name
        clean_parent = "/" + str(parent_path or "").strip().strip("/")
        remote_path = f"/{actual_name}" if clean_parent == "/" else f"{clean_parent}/{actual_name}"
        return RapidUploadResult(
            drive_type="cloud139",
            matched=True,
            file_id=file_id,
            remote_path=remote_path,
            reused=bool(data.get("exist")),
        )
    # 透出上游原始 code / desc / message，便于排障区分“云端无指纹”与“协议/参数报错”
    up_code = str((resp.get("code") if isinstance(resp, dict) else "") or data.get("code") or "").strip()
    up_desc = str(
        (resp.get("desc") if isinstance(resp, dict) else "")
        or (resp.get("message") if isinstance(resp, dict) else "")
        or data.get("desc")
        or data.get("message")
        or ""
    ).strip()
    extra = f"（code={up_code} {up_desc}）".strip() if (up_code or up_desc) else "（rapidUpload=false，云端无匹配 SHA256 指纹）"
    return RapidUploadResult(drive_type="cloud139", matched=False, reason=f"移动云盘未命中秒传{extra}")


def _rapid_115(
    adapter: Any,
    *,
    parent_path: str,
    file_name: str,
    hashes: FileHashes,
    source_url: str = "",
    source_headers: dict[str, str] | None = None,
    source_url_resolver: Any = None,
) -> RapidUploadResult:
    from app.services import cloud115_upload

    cookie = str(getattr(adapter, "cookie", "") or "").strip()
    if not cookie:
        return RapidUploadResult(drive_type="115", matched=False, reason="115 缺少 cookie")
    parent_fid = _ensure_remote_dir(adapter, parent_path) or "0"

    def _resolve_source() -> tuple[str, dict[str, str]]:
        nonlocal source_url, source_headers
        if not source_url and callable(source_url_resolver):
            try:
                u, h = source_url_resolver()
                if u:
                    source_url = u
                    source_headers = dict(h or {})
            except Exception as exc:
                logger.debug("cas_rapid_upload 115 lazy source_url resolve failed: %s", exc)
        return source_url, dict(source_headers or {})

    def _range_reader(start: int, end: int) -> bytes:
        u, hdrs = _resolve_source()
        if not u:
            return b""
        return _fetch_bounded_range(u, hdrs, start, end, timeout=20)

    res = cloud115_upload.rapid_upload_file(
        adapter,
        parent_folder_id=parent_fid,
        file_name=file_name,
        file_size=int(hashes.size or 0),
        file_sha1=hashes.sha1,
        pre_sha1=hashes.pre_sha1,
        sign_range_reader=_range_reader if (source_url or callable(source_url_resolver)) else None,
    )
    if res.get("matched"):
        return RapidUploadResult(
            drive_type="115",
            matched=True,
            file_id=str(res.get("file_id") or res.get("pick_code") or ""),
            remote_path=f"{parent_path.rstrip('/')}/{file_name}",
        )
    return RapidUploadResult(
        drive_type="115",
        matched=False,
        reason=str(res.get("reason") or "115 未命中秒传"),
    )


def _rapid_aliyun(
    adapter: Any,
    *,
    parent_path: str,
    file_name: str,
    hashes: FileHashes,
    source_url: str = "",
    source_headers: dict[str, str] | None = None,
    source_url_resolver: Any = None,
) -> RapidUploadResult:
    token = str(getattr(adapter, "_access_token", "") or getattr(adapter, "access_token", "") or "").strip()
    drive_id = str(getattr(adapter, "default_drive_id", "") or getattr(adapter, "drive_id", "") or "").strip()
    if not token or not drive_id:
        return RapidUploadResult(drive_type="aliyun", matched=False, reason="阿里云盘缺少 access_token 或 drive_id")
    parent_fid = _ensure_remote_dir(adapter, parent_path) or "root"
    proof_code = ""
    if not source_url and callable(source_url_resolver) and hashes.size > 0:
        try:
            u, h = source_url_resolver()
            if u:
                source_url = u
                source_headers = dict(h or {})
        except Exception as exc:
            logger.debug("aliyun lazy source_url resolve failed: %s", exc)
    if source_url and hashes.size > 0:
        try:
            md5_int = int(hashlib.md5(token.encode("utf-8")).hexdigest()[:16], 16)
            offset = md5_int % hashes.size
            end = min(hashes.size - 1, offset + 7)
            piece = _fetch_bounded_range(source_url, dict(source_headers or {}), offset, end, timeout=15)
            if piece:
                proof_code = base64.b64encode(piece).decode("ascii")
        except Exception as exc:
            logger.debug("aliyun proof_code range fetch failed: %s", exc)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload: dict[str, Any] = {
        "drive_id": drive_id,
        "parent_file_id": parent_fid,
        "name": file_name,
        "type": "file",
        "check_name_mode": "auto_rename",
        "size": hashes.size,
        "content_hash": hashes.sha1.upper(),
        "content_hash_name": "sha1",
        "proof_version": "v1",
    }
    if proof_code:
        payload["proof_code"] = proof_code
    resp = requests.post("https://api.aliyundrive.com/adrive/v2/file/create_with_proof", json=payload, headers=headers, timeout=15)
    if resp.status_code not in (200, 201):
        return RapidUploadResult(drive_type="aliyun", matched=False, reason=f"aliyun create_with_proof HTTP {resp.status_code}")
    data = resp.json() or {}
    if data.get("rapid_upload"):
        return RapidUploadResult(
            drive_type="aliyun",
            matched=True,
            file_id=str(data.get("file_id") or ""),
            remote_path=f"{parent_path.rstrip('/')}/{file_name}",
        )
    return RapidUploadResult(drive_type="aliyun", matched=False, reason="阿里云盘未命中秒传")


def _find_existing_remote_replica(
    adapter: Any,
    *,
    parent_path: str,
    file_name: str,
    expected_size: int,
    expected_md5: str = "",
    strict_hash: bool = True,
) -> str | None:
    """D-21 / D-29: 落副本前查目标目录是否已存在同内容副本。

    - 判等优先级：`md5/etag/content_hash` 精确一致 → 复用；`md5` 不一致 → 拒绝复用；
    - D-29 默认 `strict_hash=True`：当目标上游未返回 `md5/etag/content_hash` 时，绝不仅凭「同目录+同名+同体积」
      静默复用旧文件（降级返回 None 走真实秒传/上传校验）；仅当显式 `strict_hash=False` 时才允许按体积判等复用。
    """
    clean_parent = "/" + str(parent_path or "").strip().strip("/")
    clean_name = str(file_name or "").strip()
    if not clean_name or int(expected_size or 0) <= 0:
        return None
    full_path = f"{clean_parent.rstrip('/')}/{clean_name}" if clean_parent != "/" else f"/{clean_name}"
    want_md5 = str(expected_md5 or "").strip().lower()

    def _entry_matches(item: Any) -> str | None:
        if not isinstance(item, dict):
            return None
        if item.get("dir") is True or item.get("is_dir") is True:
            return None
        name = str(item.get("file_name") or item.get("name") or item.get("filename") or "").strip()
        if name and name != clean_name:
            return None
        fid = str(item.get("fid") or item.get("id") or item.get("file_id") or "").strip()
        if not fid:
            return None
        raw_size = item.get("size") if item.get("size") is not None else item.get("file_size")
        try:
            sz = int(raw_size) if raw_size is not None else 0
        except (TypeError, ValueError):
            sz = 0
        if sz > 0 and sz != int(expected_size):
            return None
        remote_md5 = str(item.get("md5") or item.get("etag") or item.get("content_hash") or "").strip().lower()
        if want_md5:
            if remote_md5:
                if len(remote_md5) == len(want_md5) and remote_md5 == want_md5:
                    return fid
                return None
            # D-29: strict_hash=True 时，上游不给哈希不得仅按同目录同名同体积盲目复用
            if strict_hash:
                return None
        # 非严格模式（或未提供期望 md5）下：仅当确认体积匹配时才复用
        if sz == int(expected_size) or (raw_size is None and not name):
            return fid
        return None

    # 1) 优先查目标路径 get_fids（单次轻量查询，不建目录）
    get_fids = getattr(adapter, "get_fids", None)
    if callable(get_fids):
        try:
            rows = get_fids([full_path])
            if isinstance(rows, list) and rows:
                matched_fid = _entry_matches(rows[0])
                if matched_fid:
                    return matched_fid
                # 某些适配器 get_fids 只返回 {"fid": "...", "file_path": ...} 不带 size：再列父目录核对 size
                parent_rows = get_fids([clean_parent]) if clean_parent != "/" else []
                parent_fid = ""
                if isinstance(parent_rows, list) and parent_rows and isinstance(parent_rows[0], dict):
                    parent_fid = str(parent_rows[0].get("fid") or parent_rows[0].get("id") or "").strip()
                ls_dir = getattr(adapter, "ls_dir", None)
                if parent_fid and callable(ls_dir):
                    raw_ls = ls_dir(parent_fid)
                    entries = (
                        raw_ls
                        if isinstance(raw_ls, list)
                        else (
                            (raw_ls.get("data") or {}).get("list")
                            if isinstance(raw_ls, dict) and isinstance(raw_ls.get("data"), dict)
                            else (raw_ls.get("list") or raw_ls.get("items") or [] if isinstance(raw_ls, dict) else [])
                        )
                    )
                    for e in entries or []:
                        matched_fid = _entry_matches(e)
                        if matched_fid:
                            return matched_fid
        except Exception as exc:
            logger.debug("cas_rapid_upload dedupe check skipped path=%s err=%s", full_path, exc)
    return None


def attempt_rapid_upload(
    adapter: Any,
    drive_type: str,
    *,
    parent_path: str,
    file_name: str,
    hashes: FileHashes,
    source_url: str = "",
    source_headers: dict[str, str] | None = None,
    source_url_resolver: Any = None,
    overwrite: bool = False,
    dedupe: bool = True,
    dedupe_strict: bool = True,
) -> RapidUploadResult:
    """统一多网盘原生秒传入口（默认按哈希严格判重复用已有副本，绝不抛未捕获异常）。"""
    dt = str(drive_type or "").strip().lower()
    try:
        if dedupe and not overwrite:
            existing_fid = _find_existing_remote_replica(
                adapter,
                parent_path=parent_path,
                file_name=file_name,
                expected_size=hashes.size,
                expected_md5=hashes.md5,
                strict_hash=dedupe_strict,
            )
            if existing_fid:
                remote_path = f"{parent_path.rstrip('/')}/{file_name}"
                return RapidUploadResult(
                    drive_type=dt,
                    matched=True,
                    file_id=existing_fid,
                    remote_path=remote_path,
                    reused=True,
                    reason="目标目录已存在同哈希副本，直接复用（避免重复落盘）" if dedupe_strict else "目标目录已存在同体积副本，直接复用（非严格模式）",
                )
        if dt == "cloud189":
            return _rapid_cloud189(adapter, parent_path=parent_path, file_name=file_name, hashes=hashes, overwrite=overwrite)
        if dt in ("quark", "uc"):
            return _rapid_quark_like(adapter, dt, parent_path=parent_path, file_name=file_name, hashes=hashes)
        if dt == "123pan":
            return _rapid_123pan(adapter, parent_path=parent_path, file_name=file_name, hashes=hashes)
        if dt == "cloud139":
            return _rapid_cloud139(adapter, parent_path=parent_path, file_name=file_name, hashes=hashes)
        if dt == "115":
            return _rapid_115(
                adapter,
                parent_path=parent_path,
                file_name=file_name,
                hashes=hashes,
                source_url=source_url,
                source_headers=source_headers,
                source_url_resolver=source_url_resolver,
            )
        if dt == "aliyun":
            return _rapid_aliyun(
                adapter,
                parent_path=parent_path,
                file_name=file_name,
                hashes=hashes,
                source_url=source_url,
                source_headers=source_headers,
                source_url_resolver=source_url_resolver,
            )
        return RapidUploadResult(drive_type=dt, matched=False, reason=f"驱动 {dt} 暂不支持原生秒传")
    except Exception as exc:
        logger.warning("cas_rapid_upload drive=%s name=%s failed: %s", dt, file_name, exc)
        return RapidUploadResult(drive_type=dt, matched=False, reason=f"{type(exc).__name__}: {exc}")


def probe_rapid_upload_readonly(
    adapter: Any,
    drive_type: str,
    *,
    file_name: str,
    hashes: FileHashes,
) -> RapidProbeResult:
    """v2.36.2: 单文件只读秒传试算（严格保证不建目录、不落文件）。

    - `cloud189`：协议本身区分 `initMultiUpload(lazyCheck=0)` 与 `commitMultiUploadFile`，只读试算
      可真打 `initMultiUpload` 返回真实的 `matched=True/False` 且 `file_created=False`；
    - `quark`/`uc`/`123pan`/`cloud139`/`115`/`aliyun`：上游秒传接口命中即原子创建文件，只读试算
      绝不调用落盘端点，改为校验所需哈希完备性与适配器凭据就绪状态并返回 `matched=None`（如实区分）。
    """
    dt = str(drive_type or "").strip().lower()
    req_hashes = _DRIVE_REQUIRED_HASHES.get(dt)
    if req_hashes is None:
        return RapidProbeResult(
            drive_type=dt,
            probe_mode="unsupported",
            matched=None,
            ready=False,
            file_created=False,
            required_hashes=(),
            missing_hashes=(),
            reason=f"驱动 {dt} 暂不支持原生秒传",
        )

    missing = tuple(h for h in req_hashes if not str(getattr(hashes, h, "") or "").strip())
    if missing or int(hashes.size or 0) <= 0:
        return RapidProbeResult(
            drive_type=dt,
            probe_mode="read_only_precheck",
            matched=None,
            ready=False,
            file_created=False,
            required_hashes=req_hashes,
            missing_hashes=missing,
            reason=f"缺少秒传所需指纹或文件大小（缺失: {', '.join(missing) or 'size'}）",
        )

    if dt == "cloud189":
        try:
            res = cloud189_upload.rapid_upload_file(
                adapter,
                parent_folder_id="-11",
                file_name=file_name,
                file_size=hashes.size,
                file_md5=hashes.md5,
                slice_md5=hashes.slice_md5 or hashes.md5,
                dry_run=True,
            )
            return RapidProbeResult(
                drive_type="cloud189",
                probe_mode="protocol_check_only",
                matched=bool(res.get("matched")),
                ready=True,
                file_created=False,
                required_hashes=req_hashes,
                missing_hashes=(),
                reason=str(res.get("reason") or ""),
            )
        except Exception as exc:
            logger.warning("cas rapid dry-run cloud189 failed name=%s err=%s", file_name, exc)
            return RapidProbeResult(
                drive_type="cloud189",
                probe_mode="protocol_check_only",
                matched=None,
                ready=False,
                file_created=False,
                required_hashes=req_hashes,
                missing_hashes=(),
                reason=f"天翼只读探查失败：{type(exc).__name__}: {exc}",
            )

    # 其余 6 盘：上游接口命中即原子创建文件，只读试算仅做凭据与哈希完备性预检（零远端写入）
    try:
        if dt in ("quark", "uc"):
            cookie = str(getattr(adapter, "cookie", "") or "").strip()
            headers = dict(getattr(adapter, "headers", None) or {})
            has_cred = bool(cookie or headers.get("Cookie") or headers.get("cookie"))
            if not has_cred:
                return RapidProbeResult(
                    drive_type=dt,
                    probe_mode="read_only_precheck",
                    matched=None,
                    ready=False,
                    file_created=False,
                    required_hashes=req_hashes,
                    missing_hashes=(),
                    reason=f"{dt} 缺少有效 Cookie，无法执行秒传",
                )
        elif dt == "115":
            cookie = str(getattr(adapter, "cookie", "") or "").strip()
            uid = str(getattr(adapter, "user_id", "") or getattr(adapter, "uid", "") or "").strip()
            if not cookie or not uid:
                return RapidProbeResult(
                    drive_type=dt,
                    probe_mode="read_only_precheck",
                    matched=None,
                    ready=False,
                    file_created=False,
                    required_hashes=req_hashes,
                    missing_hashes=(),
                    reason="115 缺少 cookie 或 user_id",
                )
        elif dt == "123pan":
            ensure_login = getattr(adapter, "_ensure_login", None)
            if callable(ensure_login):
                ensure_login()
            token = str(getattr(adapter, "_access_token", "") or getattr(adapter, "access_token", "") or "").strip()
            if not token:
                return RapidProbeResult(
                    drive_type=dt,
                    probe_mode="read_only_precheck",
                    matched=None,
                    ready=False,
                    file_created=False,
                    required_hashes=req_hashes,
                    missing_hashes=(),
                    reason="123 云盘缺少访问令牌",
                )
        elif dt == "aliyun":
            token = str(getattr(adapter, "_access_token", "") or getattr(adapter, "access_token", "") or "").strip()
            drive_id = str(getattr(adapter, "default_drive_id", "") or getattr(adapter, "drive_id", "") or "").strip()
            if not token or not drive_id:
                return RapidProbeResult(
                    drive_type=dt,
                    probe_mode="read_only_precheck",
                    matched=None,
                    ready=False,
                    file_created=False,
                    required_hashes=req_hashes,
                    missing_hashes=(),
                    reason="阿里云盘缺少 access_token 或 drive_id",
                )
        elif dt == "cloud139":
            req_fn = (
                getattr(adapter, "_personal_kd_post", None)
                or getattr(adapter, "_personal_post", None)
                or getattr(adapter, "_post_hcy", None)
            )
            if not callable(req_fn):
                return RapidProbeResult(
                    drive_type=dt,
                    probe_mode="read_only_precheck",
                    matched=None,
                    ready=False,
                    file_created=False,
                    required_hashes=req_hashes,
                    missing_hashes=(),
                    reason="移动云盘适配器未开放 hcy 秒传接口",
                )
    except Exception as exc:
        return RapidProbeResult(
            drive_type=dt,
            probe_mode="read_only_precheck",
            matched=None,
            ready=False,
            file_created=False,
            required_hashes=req_hashes,
            missing_hashes=(),
            reason=f"{dt} 凭据预检失败：{type(exc).__name__}: {exc}",
        )

    return RapidProbeResult(
        drive_type=dt,
        probe_mode="read_only_precheck",
        matched=None,
        ready=True,
        file_created=False,
        required_hashes=req_hashes,
        missing_hashes=(),
        reason=f"{dt} 秒传接口命中即原子落文件，只读试算不触发写入；哈希完备（{', '.join(req_hashes)}）且凭据已就绪",
    )
