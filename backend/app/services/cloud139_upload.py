"""v2.41.0: 纯 Python 中国移动云盘（139 云盘 `personal_new`）原生流式上传与秒传模块（零新依赖）。

完整对齐权威开源实现 `OpenListTeam/OpenList` (`drivers/139/driver.go` & `util.go`)：
1. 分片规划：`size > 30 GiB` 取 `512 MiB`，其余取 `100 MiB`；`/hcy/file/create` 首批携带前 `100` 个 `partInfos`；
2. 预上传与秒传：`POST /hcy/file/create`（`contentHash=SHA256`、`fileRenameMode="auto_rename"`、`parallelUpload=False`）：
   - `exist=true` 或 `rapidUpload=true`（无 `partInfos`）：秒传命中，零流量直接完成；
   - 否则返回 `fileId`、`uploadId` 与首批 `partInfos[].uploadUrl`；
3. 流式分片 PUT：逐片从源流读取至有界 `SpooledTemporaryFile`（内存上限 16 MiB，不把大视频整片落盘也不打爆 RAM），
   `PUT` 至对象存储 EOS `uploadUrl`，带 3 次退避重试、HTTP 403 `RequestExpired` 自动调 `/hcy/file/getUploadUrl` 续期、
   超 100 片按每批 100 片续签，并实时回调 `progress_cb` 与检查 `cancel_event`；
4. 合并收尾：`POST /hcy/file/complete`（携带 `fileId`、`uploadId`、`contentHash`、`contentHashAlgorithm="SHA256"`）；
5. 覆盖策略：若 `overwrite=True` 且云端因同名返回重命名后的 `fileName`，自动清理旧同名文件并改回目标名。
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import threading
import time
from typing import Any, Callable, Iterable

import requests

from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text, validate_outbound_url

logger = logging.getLogger(__name__)

_PART_SIZE_SMALL = 100 * 1024 * 1024  # 100 MiB (<= 30 GiB)
_PART_SIZE_LARGE = 512 * 1024 * 1024  # 512 MiB (> 30 GiB)
_LARGE_FILE_THRESHOLD = 30 * 1024 * 1024 * 1024
_MAX_PARTS_PER_BATCH = 100
_SPOOL_MAX_BYTES = 64 * 1024 * 1024  # 小文件 <= 64 MiB 单遍落临时文件免二遍读
_PART_MEM_SPOOL_BYTES = 16 * 1024 * 1024  # 单分片内存上限 16 MiB，超出自动落临时文件用完即删
_UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MiB 流式上传块
_PART_PUT_TIMEOUT = (20, 300)
_MAX_PART_RETRIES = 3


class Cloud139UploadError(RuntimeError):
    """中国移动 139 云盘上传或秒传协议异常。"""


class Cloud139UploadCancelled(Cloud139UploadError):
    """中国移动 139 云盘上传被用户取消。"""


class _UploadUrlExpiredError(Cloud139UploadError):
    """EOS 分片上传预签名 URL 过期（HTTP 403 RequestExpired）。"""


def plan_parts(
    file_size: int,
    *,
    part_size_override: int | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """按 OpenList 139 personal_new 协议计算单分片大小与完整 `partInfos` 列表。"""
    size = max(0, int(file_size or 0))
    if part_size_override is not None and int(part_size_override) > 0:
        part_size = int(part_size_override)
    else:
        part_size = _PART_SIZE_LARGE if size > _LARGE_FILE_THRESHOLD else _PART_SIZE_SMALL
    if size == 0:
        return part_size, [{"partNumber": 1, "partSize": 0, "parallelHashCtx": {"partOffset": 0}}]

    parts: list[dict[str, Any]] = []
    offset = 0
    part_no = 1
    while offset < size:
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
    return part_size, parts


def _ensure_adapter_ready(adapter: Any) -> None:
    ensure_auth = getattr(adapter, "_ensure_authenticated", None) or getattr(adapter, "_ensure_login", None)
    if callable(ensure_auth):
        ensure_auth()
    elif not getattr(adapter, "is_active", False):
        init_fn = getattr(adapter, "init", None)
        if callable(init_fn):
            init_fn()


def _kd_post(adapter: Any, path: str, body: dict[str, Any], sign_catalog_id: str = "/") -> dict[str, Any]:
    post_fn = getattr(adapter, "personal_kd_post", None) or getattr(adapter, "_personal_kd_post", None)
    if callable(post_fn):
        resp = post_fn(path, body, sign_catalog_id or "/")
    else:
        legacy_fn = getattr(adapter, "_personal_post", None) or getattr(adapter, "_post_hcy", None)
        if not callable(legacy_fn):
            raise Cloud139UploadError("移动云盘适配器未开放 hcy 个人云上传接口")
        resp = legacy_fn(path, body)
    if isinstance(resp, dict) and isinstance(resp.get("data"), dict):
        return resp["data"]
    if isinstance(resp, dict):
        return resp
    raise Cloud139UploadError(f"移动云盘 {path} 返回非字典响应")


def _extract_account_hint(adapter: Any) -> str:
    for attr in ("_username", "username", "_phone", "phone", "_account_name"):
        val = str(getattr(adapter, attr, "") or "").strip()
        if val:
            return val
    return ""


def _iter_file_chunks(fp: Any, *, chunk_size: int = _UPLOAD_CHUNK_BYTES) -> Iterable[bytes]:
    fp.seek(0)
    while True:
        buf = fp.read(chunk_size)
        if not buf:
            break
        yield buf


class _ChunkPuller:
    """从任意 Iterable[bytes] 精确切出指定字节长度写入分片缓冲（零多余复制）。"""

    def __init__(self, stream: Iterable[bytes], *, cancel_event: threading.Event | None = None) -> None:
        self._iter = iter(stream)
        self._buf = bytearray()
        self._eof = False
        self._cancel = cancel_event

    def read_into_file(self, dst_fp: Any, target_bytes: int) -> int:
        written = 0
        while written < target_bytes:
            if self._cancel is not None and self._cancel.is_set():
                raise Cloud139UploadCancelled("移动云盘上传已取消")
            if self._buf:
                need = target_bytes - written
                take = bytes(self._buf[:need])
                del self._buf[: len(take)]
                dst_fp.write(take)
                written += len(take)
                continue
            if self._eof:
                break
            try:
                chunk = next(self._iter)
            except StopIteration:
                self._eof = True
                break
            if not chunk:
                continue
            need = target_bytes - written
            if len(chunk) <= need:
                dst_fp.write(chunk)
                written += len(chunk)
            else:
                dst_fp.write(chunk[:need])
                written += need
                self._buf.extend(chunk[need:])
        return written


class _ProgressFileReader:
    """带实时进度上报与取消检查的只读文件包装器，供 requests.put 流式发送分片。"""

    def __init__(
        self,
        fp: Any,
        *,
        size: int,
        base_uploaded: int,
        total_file_size: int,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> None:
        self._fp = fp
        self._size = int(size)
        self._base = int(base_uploaded)
        self._total = int(total_file_size)
        self._sent = 0
        self._cancel = cancel_event
        self._cb = progress_cb

    def __len__(self) -> int:
        return self._size

    def read(self, n: int = -1) -> bytes:
        if self._cancel is not None and self._cancel.is_set():
            raise Cloud139UploadCancelled("移动云盘分片上传已取消")
        if n is None or n < 0:
            n = _UPLOAD_CHUNK_BYTES
        data = self._fp.read(min(n, _UPLOAD_CHUNK_BYTES))
        if data:
            self._sent += len(data)
            if callable(self._cb):
                try:
                    self._cb(self._base + self._sent, self._total)
                except Exception as cb_exc:
                    logger.debug("cloud139_upload progress_cb ignored: %s", cb_exc)
        return data


def _is_url_expired_403(status_code: int, body_text: str) -> bool:
    if status_code != 403:
        return False
    low = str(body_text or "").lower()
    return ("requestexpired" in low) or ("request has expired" in low)


def _put_single_part(
    upload_url: str,
    part_fp: Any,
    *,
    part_size: int,
    base_uploaded: int,
    total_file_size: int,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> None:
    validate_outbound_url(upload_url, resolve_dns=True)
    part_fp.seek(0)
    headers = {
        "Content-Type": "application/octet-stream",
        "Origin": "https://yun.139.com",
        "Referer": "https://yun.139.com/",
        "Content-Length": str(part_size),
    }
    body: Any = (
        b""
        if part_size == 0
        else _ProgressFileReader(
            part_fp,
            size=part_size,
            base_uploaded=base_uploaded,
            total_file_size=total_file_size,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
    )
    try:
        resp = requests.put(
            upload_url,
            data=body,
            headers=headers,
            timeout=_PART_PUT_TIMEOUT,
            allow_redirects=False,
        )
    except Cloud139UploadCancelled:
        raise
    except requests.RequestException as exc:
        raise Cloud139UploadError(f"移动云盘分片 PUT 网络异常：{humanize_adapter_error(exc)}") from exc

    try:
        if resp.status_code in (200, 201, 204):
            return
        body_snippet = ""
        try:
            body_snippet = (resp.text or "")[:300]
        except Exception as read_exc:
            logger.debug("read 139 put error body failed: %s", read_exc)
        if _is_url_expired_403(resp.status_code, body_snippet):
            raise _UploadUrlExpiredError("分片上传预签名 URL 已过期")
        raise Cloud139UploadError(f"移动云盘分片 PUT 失败（HTTP {resp.status_code}）")
    finally:
        resp.close()


def _fetch_upload_urls(
    adapter: Any,
    *,
    parent_fid: str,
    file_id: str,
    upload_id: str,
    parts: list[dict[str, Any]],
) -> dict[int, str]:
    payload: dict[str, Any] = {
        "fileId": file_id,
        "uploadId": upload_id,
        "partInfos": parts,
    }
    account_hint = _extract_account_hint(adapter)
    if account_hint:
        payload["commonAccountInfo"] = {"account": account_hint, "accountType": 1}
    data = _kd_post(adapter, "/hcy/file/getUploadUrl", payload, parent_fid)
    raw_infos = data.get("partInfos") or []
    url_map: dict[int, str] = {}
    for item in raw_infos:
        if isinstance(item, dict):
            pno = int(item.get("partNumber") or 0)
            url = str(item.get("uploadUrl") or "").strip()
            if pno > 0 and url:
                url_map[pno] = url
    return url_map


def _cleanup_overwrite_conflict(
    adapter: Any,
    *,
    parent_fid: str,
    desired_name: str,
    new_file_id: str,
    actual_name: str,
) -> bool:
    """对齐 OpenList 冲突覆盖策略：云端 auto_rename 生成新名时，清理旧同名文件并将新文件改回目标名。返回是否已成功改回 desired_name。"""
    if not actual_name or actual_name == desired_name or not new_file_id:
        return actual_name == desired_name
    try:
        ls_resp = adapter.ls_dir(parent_fid, max_items=0) or {}
        raw_list = ((ls_resp.get("data") or {}).get("list") or []) if isinstance(ls_resp, dict) else []
        old_fids = [
            str(e.get("fid") or e.get("fileId") or "")
            for e in raw_list
            if isinstance(e, dict)
            and str(e.get("file_name") or e.get("name") or "") == desired_name
            and str(e.get("fid") or e.get("fileId") or "") != new_file_id
        ]
        old_fids = [f for f in old_fids if f]
        if old_fids:
            rm_fn = getattr(adapter, "delete", None) or getattr(adapter, "delete_files", None)
            if callable(rm_fn):
                rm_resp = rm_fn(old_fids)
                if isinstance(rm_resp, dict) and rm_resp.get("code") not in (None, 0, "0"):
                    logger.warning(
                        "cloud139_upload overwrite delete old conflict failed desired=%s resp=%s",
                        desired_name,
                        rm_resp,
                    )
                    return False
        rename_fn = getattr(adapter, "rename", None)
        if callable(rename_fn):
            ren_resp = rename_fn(new_file_id, desired_name)
            if isinstance(ren_resp, dict) and ren_resp.get("code") not in (None, 0, "0"):
                logger.warning(
                    "cloud139_upload overwrite rename failed desired=%s resp=%s",
                    desired_name,
                    ren_resp,
                )
                return False
            return True
        return False
    except Exception as exc:
        logger.warning("cloud139_upload overwrite rename cleanup failed desired=%s actual=%s err=%s", desired_name, actual_name, exc)
        return False


def rapid_upload_file(
    adapter: Any,
    *,
    parent_folder_id: str,
    file_name: str,
    file_size: int,
    file_sha256: str,
    overwrite: bool = False,
) -> dict[str, Any]:
    """尝试使用已知全文件 SHA-256 直接秒传至移动 139 云盘（不传输字节流）。"""
    sha256_hex = str(file_sha256 or "").strip().lower()
    if len(sha256_hex) != 64:
        return {"matched": False, "reason": "缺少有效的 64 位 SHA256 哈希"}
    _ensure_adapter_ready(adapter)
    parent_fid = "/" if str(parent_folder_id or "").strip() in ("", "0", "/") else str(parent_folder_id).strip()
    size = max(0, int(file_size or 0))
    _ps, all_parts = plan_parts(size)
    payload = {
        "parentFileId": parent_fid,
        "name": file_name,
        "type": "file",
        "size": size,
        "fileRenameMode": "auto_rename",
        "contentHash": sha256_hex,
        "contentHashAlgorithm": "SHA256",
        "contentType": "application/octet-stream",
        "parallelUpload": False,
        "partInfos": all_parts[:_MAX_PARTS_PER_BATCH],
    }
    data = _kd_post(adapter, "/hcy/file/create", payload, parent_fid)
    file_id = str(data.get("fileId") or data.get("file_id") or data.get("id") or "").strip()
    actual_name = str(data.get("fileName") or data.get("name") or file_name).strip() or file_name
    part_resp = data.get("partInfos")
    if (data.get("exist") or data.get("rapidUpload") or (file_id and not part_resp)):
        if overwrite and not data.get("exist") and actual_name != file_name:
            _cleanup_overwrite_conflict(
                adapter,
                parent_fid=parent_fid,
                desired_name=file_name,
                new_file_id=file_id,
                actual_name=actual_name,
            )
        return {
            "matched": True,
            "rapid": True,
            "reused": bool(data.get("exist")),
            "file_id": file_id,
            "file_name": actual_name,
            "sha256": sha256_hex,
            "size": size,
        }
    return {"matched": False, "reason": "移动云盘未命中秒传"}


def upload_stream(
    adapter: Any,
    *,
    parent_folder_id: str,
    file_name: str,
    file_size: int,
    stream: Iterable[bytes] | None,
    file_sha256: str = "",
    stream_reopener: Callable[[], Iterable[bytes]] | None = None,
    overwrite: bool = False,
    part_size_override: int | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """将任意字节流以边读边传的方式原生上传至移动 139 云盘（支持秒传命中、大文件分片、洗码、取消与进度回调）。"""
    started = time.monotonic()
    _ensure_adapter_ready(adapter)
    parent_fid = "/" if str(parent_folder_id or "").strip() in ("", "0", "/") else str(parent_folder_id).strip()
    actual_size = max(0, int(file_size or 0))
    sha256_hex = str(file_sha256 or "").strip().lower()
    active_stream = stream
    spool_fp: Any | None = None

    try:
        # 1. 若未预知 SHA256，单遍流式计算（<=64 MiB 落临时文件免二遍读；>64 MiB 借助 stream_reopener 零整片落盘）
        if len(sha256_hex) != 64:
            if active_stream is None and callable(stream_reopener):
                active_stream = stream_reopener()
            if active_stream is None:
                raise Cloud139UploadError("缺少上传数据流且未提供文件 SHA256")

            use_spool = (0 < actual_size <= _SPOOL_MAX_BYTES) or (actual_size <= 0 and not callable(stream_reopener))
            if actual_size <= 0 and callable(stream_reopener):
                use_spool = True
            if use_spool:
                spool_fp = tempfile.TemporaryFile()

            h = hashlib.sha256()
            counted = 0
            for chunk in active_stream:
                if cancel_event is not None and cancel_event.is_set():
                    raise Cloud139UploadCancelled("移动云盘计算 SHA256 阶段已取消")
                if not chunk:
                    continue
                h.update(chunk)
                if spool_fp is not None:
                    if (counted + len(chunk) > _SPOOL_MAX_BYTES) and callable(stream_reopener):
                        try:
                            spool_fp.close()
                        except OSError as sp_exc:
                            logger.debug("drop oversized cloud139 spool failed: %s", sp_exc)
                        spool_fp = None
                    else:
                        spool_fp.write(chunk)
                counted += len(chunk)

            if actual_size > 0 and counted != actual_size:
                raise Cloud139UploadError(
                    f"移动云盘上传源流不完整（期望 {actual_size} B，实际读取 {counted} B），已中止上传"
                )
            sha256_hex = h.hexdigest().lower()
            actual_size = counted
            if spool_fp is not None:
                active_stream = _iter_file_chunks(spool_fp)
            else:
                active_stream = None

        # 2. /hcy/file/create：优先秒传判定，否则返回 uploadId + 首批 <=100 分片上传 URL
        _part_size, all_parts = plan_parts(actual_size, part_size_override=part_size_override)
        first_parts = all_parts[:_MAX_PARTS_PER_BATCH]
        create_payload = {
            "parentFileId": parent_fid,
            "name": file_name,
            "type": "file",
            "size": actual_size,
            "fileRenameMode": "auto_rename",
            "contentHash": sha256_hex,
            "contentHashAlgorithm": "SHA256",
            "contentType": "application/octet-stream",
            "parallelUpload": False,
            "partInfos": first_parts,
        }
        create_data = _kd_post(adapter, "/hcy/file/create", create_payload, parent_fid)
        file_id = str(create_data.get("fileId") or create_data.get("file_id") or create_data.get("id") or "").strip()
        upload_id = str(create_data.get("uploadId") or "").strip()
        actual_name = str(create_data.get("fileName") or create_data.get("name") or file_name).strip() or file_name
        raw_resp_parts = create_data.get("partInfos")

        if create_data.get("exist") or create_data.get("rapidUpload") or (file_id and not raw_resp_parts):
            final_name = actual_name
            if overwrite and not create_data.get("exist") and actual_name != file_name:
                if _cleanup_overwrite_conflict(
                    adapter,
                    parent_fid=parent_fid,
                    desired_name=file_name,
                    new_file_id=file_id,
                    actual_name=actual_name,
                ):
                    final_name = file_name
            if callable(progress_cb):
                try:
                    progress_cb(actual_size, actual_size)
                except Exception as cb_exc:
                    logger.debug("cloud139_upload rapid progress_cb ignored: %s", cb_exc)
            logger.info("cloud139_upload 秒传命中 name=%s size=%s elapsed=%.2fs", final_name, actual_size, time.monotonic() - started)
            return {
                "ok": True,
                "rapid": True,
                "reused": bool(create_data.get("exist")),
                "file_id": file_id,
                "file_name": final_name,
                "sha256": sha256_hex,
                "size": actual_size,
                "parts": 0,
            }

        if not file_id or not upload_id:
            safe_resp = scrub_sensitive_text(str(create_data), max_len=240)
            raise Cloud139UploadError(f"移动云盘 /hcy/file/create 未返回 fileId/uploadId resp={safe_resp}")

        # 3. 逐分片流式 PUT 上传至 EOS（超 100 片按每批 100 片调 /hcy/file/getUploadUrl）
        if active_stream is None:
            if callable(stream_reopener):
                active_stream = stream_reopener()
            else:
                raise Cloud139UploadError("移动云盘未命中秒传且无法重新打开源数据流执行上传")

        url_map: dict[int, str] = {}
        for item in (raw_resp_parts or []):
            if isinstance(item, dict):
                pno = int(item.get("partNumber") or 0)
                u = str(item.get("uploadUrl") or "").strip()
                if pno > 0 and u:
                    url_map[pno] = u

        puller = _ChunkPuller(active_stream, cancel_event=cancel_event)
        uploaded_total = 0

        for batch_start in range(0, len(all_parts), _MAX_PARTS_PER_BATCH):
            batch = all_parts[batch_start : batch_start + _MAX_PARTS_PER_BATCH]
            if batch_start > 0:
                refreshed = _fetch_upload_urls(
                    adapter,
                    parent_fid=parent_fid,
                    file_id=file_id,
                    upload_id=upload_id,
                    parts=batch,
                )
                url_map.update(refreshed)

            for idx_in_batch, part in enumerate(batch):
                if cancel_event is not None and cancel_event.is_set():
                    raise Cloud139UploadCancelled("移动云盘分片上传已取消")
                pno = int(part["partNumber"])
                psize = int(part["partSize"])
                upload_url = url_map.get(pno, "")
                if not upload_url:
                    refreshed = _fetch_upload_urls(
                        adapter,
                        parent_fid=parent_fid,
                        file_id=file_id,
                        upload_id=upload_id,
                        parts=batch[idx_in_batch:],
                    )
                    url_map.update(refreshed)
                    upload_url = url_map.get(pno, "")
                if not upload_url:
                    raise Cloud139UploadError(f"移动云盘未获取到第 {pno} 分片上传地址")

                with tempfile.SpooledTemporaryFile(max_size=_PART_MEM_SPOOL_BYTES) as part_fp:
                    got = puller.read_into_file(part_fp, psize)
                    if got != psize:
                        raise Cloud139UploadError(
                            f"移动云盘第 {pno} 分片流数据不足（期望 {psize} B，实际 {got} B）"
                        )
                    url_refreshed = False
                    last_err: Exception | None = None
                    for attempt in range(1, _MAX_PART_RETRIES + 1):
                        try:
                            _put_single_part(
                                upload_url,
                                part_fp,
                                part_size=psize,
                                base_uploaded=uploaded_total,
                                total_file_size=actual_size,
                                cancel_event=cancel_event,
                                progress_cb=progress_cb,
                            )
                            last_err = None
                            break
                        except _UploadUrlExpiredError as exp_exc:
                            last_err = exp_exc
                            if url_refreshed:
                                break
                            url_refreshed = True
                            refreshed = _fetch_upload_urls(
                                adapter,
                                parent_fid=parent_fid,
                                file_id=file_id,
                                upload_id=upload_id,
                                parts=batch[idx_in_batch:],
                            )
                            url_map.update(refreshed)
                            upload_url = url_map.get(pno, "")
                            if not upload_url:
                                raise Cloud139UploadError(f"续签移动云盘第 {pno} 分片地址失败") from exp_exc
                        except Cloud139UploadCancelled:
                            raise
                        except Exception as put_exc:
                            last_err = put_exc
                            if attempt >= _MAX_PART_RETRIES:
                                break
                            time.sleep(min(4.0, 0.8 * attempt))
                    if last_err is not None:
                        raise Cloud139UploadError(f"移动云盘上传第 {pno} 分片失败：{last_err}") from last_err

                uploaded_total += psize
                if callable(progress_cb):
                    try:
                        progress_cb(uploaded_total, actual_size)
                    except Exception as cb_exc:
                        logger.debug("cloud139_upload part progress_cb ignored: %s", cb_exc)

        # 4. /hcy/file/complete 提交合并
        complete_payload = {
            "contentHash": sha256_hex,
            "contentHashAlgorithm": "SHA256",
            "fileId": file_id,
            "uploadId": upload_id,
        }
        _kd_post(adapter, "/hcy/file/complete", complete_payload, parent_fid)

        final_name = actual_name
        if overwrite and actual_name != file_name:
            if _cleanup_overwrite_conflict(
                adapter,
                parent_fid=parent_fid,
                desired_name=file_name,
                new_file_id=file_id,
                actual_name=actual_name,
            ):
                final_name = file_name

        logger.info(
            "cloud139_upload 上传完成 name=%s bytes=%s parts=%s fid=%s elapsed=%.2fs",
            final_name,
            uploaded_total,
            len(all_parts),
            file_id,
            time.monotonic() - started,
        )
        return {
            "ok": True,
            "rapid": False,
            "reused": False,
            "file_id": file_id,
            "file_name": final_name,
            "sha256": sha256_hex,
            "size": uploaded_total,
            "parts": len(all_parts),
        }
    finally:
        if spool_fp is not None:
            try:
                spool_fp.close()
            except OSError as close_exc:
                logger.debug("close cloud139 spool failed: %s", close_exc)


__all__ = [
    "Cloud139UploadCancelled",
    "Cloud139UploadError",
    "plan_parts",
    "rapid_upload_file",
    "upload_stream",
]
