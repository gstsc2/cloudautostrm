"""F-152 天翼云盘网页端自研流式分片上传（v2.28.0）。

协议流程（Cloud189 Web Multi-Part Upload，AES-128-ECB + RSA-PKCS1v15 参数签名）：
1. 获取 `sessionKey`（`getUserBriefInfo.action`）与动态 RSA 公钥（`generateRsaKey.action`，带过期缓存）。
2. `GET https://upload.cloud.189.cn/person/initMultiUpload`（`lazyCheck=1`，无需先落盘算全文件 MD5）。
3. 按 10 MiB 分片读取流：逐片计算分片 MD5（hex 大写 + base64），调
   `GET /person/getMultiUploadUrls` 获取预签名直传地址与请求头，直接 `PUT` 到天翼对象存储节点（瞬断自动重试）。
4. 全部写入完成后调 `GET /person/commitMultiUploadFile`，携带全文件 `fileMd5` 与分片聚合 `sliceMd5` 提交落盘。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import threading
import time
import uuid
import weakref
from typing import Any, Callable, Iterable
from urllib.parse import quote_plus, unquote

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import requests
import rsa

logger = logging.getLogger(__name__)

UPLOAD_HOST = "https://upload.cloud.189.cn"
CLOUD_HOST = "https://cloud.189.cn"
DEFAULT_SLICE_SIZE = 10 * 1024 * 1024  # 10 MiB
DEFAULT_PART_RETRIES = 3
_RSA_KEY_CACHE_LOCK = threading.Lock()
_RSA_KEY_CACHE: weakref.WeakKeyDictionary[Any, tuple[str, str, float]] = weakref.WeakKeyDictionary()


class Cloud189UploadError(RuntimeError):
    """天翼云盘分片上传异常。"""


class Cloud189UploadCancelled(Cloud189UploadError):
    """上传被用户主动取消。"""


def aes_ecb_encrypt_hex(plaintext: str, key: bytes) -> str:
    """AES-128-ECB + PKCS7 填充，返回小写十六进制串（对齐 OpenList drivers/189/util.go）。"""
    if len(key) not in (16, 24, 32):
        raise ValueError(f"invalid AES key length: {len(key)}")
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plaintext.encode("utf-8")) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    encryptor = cipher.encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()
    return ct.hex()


def _load_rsa_public_key(pub_key_b64: str) -> rsa.PublicKey:
    clean_pub = str(pub_key_b64 or "").strip()
    if not clean_pub:
        raise Cloud189UploadError("天翼 RSA 公钥为空")
    if "BEGIN PUBLIC KEY" in clean_pub:
        pem = clean_pub.encode("utf-8")
    else:
        pem = f"-----BEGIN PUBLIC KEY-----\n{clean_pub}\n-----END PUBLIC KEY-----".encode("utf-8")
    return rsa.PublicKey.load_pkcs1_openssl_pem(pem)


def rsa_encrypt_b64(data: bytes, pub_key_b64: str) -> str:
    """使用天翼 `generateRsaKey.action` 返回的 Base64 SPKI 公钥做 RSA-PKCS1v15 加密并输出标准 Base64。"""
    pub = _load_rsa_public_key(pub_key_b64)
    encrypted = rsa.encrypt(data, pub)
    return base64.b64encode(encrypted).decode("ascii")


def rsa_encrypt_hex(data: bytes, pub_key_b64: str) -> str:
    """使用天翼 SPKI 公钥做 RSA-PKCS1v15 加密并输出小写 Hex（向后兼容导出）。"""
    pub = _load_rsa_public_key(pub_key_b64)
    encrypted = rsa.encrypt(data, pub)
    return encrypted.hex()


def _generate_upload_secret() -> str:
    """生成长度 16..31 的小写十六进制随机密钥串（对齐 OpenList Random 规则）。"""
    length = 16 + secrets.randbelow(16)
    return uuid.uuid4().hex[:length]


def sign_upload_request(
    *,
    session_key: str,
    uri: str,
    params_str: str,
    pub_key: str,
    pk_id: str,
    aes_key: bytes | str | None = None,
    timestamp_ms: int | None = None,
) -> tuple[str, dict[str, str]]:
    """构造天翼 `upload.cloud.189.cn` 加密查询参数与签名请求头（完全对齐 OpenList drivers/189）。

    协议要点：
    - 随机密钥 `l` 为 16..31 位小写十六进制 ASCII 串；
    - `params` = `AES-128-ECB(params_str, l[:16])` 的**小写 hex**；
    - `Signature` = `HMAC-SHA1(key=l, msg=SessionKey=...&Operate=GET&RequestURI=...&Date=...&params=...)` 的**小写 hex**；
    - `EncryptionText` = `Base64(RSA-PKCS1v15(pubKey, l))`（标准 Base64，非 hex）。
    """
    if aes_key is None:
        secret_bytes = _generate_upload_secret().encode("ascii")
    elif isinstance(aes_key, str):
        secret_bytes = aes_key.encode("utf-8")
    else:
        secret_bytes = bytes(aes_key)
    if len(secret_bytes) < 16:
        raise ValueError(f"upload secret length must be >= 16, got {len(secret_bytes)}")

    encrypted_params = aes_ecb_encrypt_hex(params_str, secret_bytes[:16])
    req_date = str(int(timestamp_ms if timestamp_ms is not None else time.time() * 1000))
    sign_payload = (
        f"SessionKey={session_key}&Operate=GET&RequestURI={uri}"
        f"&Date={req_date}&params={encrypted_params}"
    )
    signature = hmac.new(secret_bytes, sign_payload.encode("utf-8"), hashlib.sha1).hexdigest()
    encryption_text = rsa_encrypt_b64(secret_bytes, pub_key)
    headers = {
        "Accept": "application/json;charset=UTF-8",
        "SessionKey": session_key,
        "Signature": signature,
        "X-Request-Date": req_date,
        "X-Request-ID": str(uuid.uuid4()),
        "EncryptionText": encryption_text,
        "PkId": str(pk_id),
        "Referer": f"{CLOUD_HOST}/",
    }
    return encrypted_params, headers


def parse_upload_headers(raw_headers: Any) -> dict[str, str]:
    """解析天翼 `getMultiUploadUrls` 返回的 `requestHeader`（先 URL 解码再按 `&`/换行拆分）。"""
    if isinstance(raw_headers, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw_headers.items() if str(k).strip()}
    text = str(raw_headers or "").strip()
    if not text:
        return {}
    # 天翼返回通常为 URL 编码后的 `&` 分隔串（如 `Host%3D...%26Content-MD5%3D...`），对齐 OpenList decodeURIComponent
    decoded = unquote(text)
    result: dict[str, str] = {}
    lines = decoded.splitlines() if ("\n" in decoded or "\r" in decoded) else decoded.split("&")
    for line in lines:
        item = line.strip()
        if not item:
            continue
        if "=" in item:
            k, v = item.split("=", 1)
        elif ":" in item:
            k, v = item.split(":", 1)
        else:
            continue
        key = k.strip()
        if key:
            result[key] = v.strip()
    return result


def _get_session_key(adapter: Any, session: requests.Session) -> str:
    cached = str(getattr(adapter, "_upload_session_key", "") or getattr(adapter, "session_key", "") or "").strip()
    if cached:
        return cached
    urls = (
        f"{CLOUD_HOST}/v2/getUserBriefInfo.action",
        f"{CLOUD_HOST}/api/portal/v2/getUserBriefInfo.action",
    )
    last_err = ""
    for url in urls:
        try:
            resp = session.get(url, params={"noCache": str(time.time())}, timeout=15)
            data = resp.json() if resp.status_code == 200 else {}
            if isinstance(data, dict):
                sk = str(data.get("sessionKey") or "").strip()
                if sk:
                    setattr(adapter, "_upload_session_key", sk)
                    return sk
                last_err = str(data.get("errorMsg") or data.get("res_message") or f"status={resp.status_code}")
        except Exception as exc:
            last_err = str(exc)
            logger.warning("cloud189_upload 获取 sessionKey 失败 url=%s err=%s", url, exc)
    raise Cloud189UploadError(f"获取天翼 sessionKey 失败：{last_err or '响应缺少 sessionKey'}")


def _get_rsa_key(adapter: Any, session: requests.Session, *, force_refresh: bool = False) -> tuple[str, str]:
    now = time.time()
    if not force_refresh:
        with _RSA_KEY_CACHE_LOCK:
            try:
                hit = _RSA_KEY_CACHE.get(session)
            except TypeError:
                hit = None
            if hit and hit[2] > now + 60:
                return hit[0], hit[1]
    url = f"{CLOUD_HOST}/api/security/generateRsaKey.action"
    resp = session.get(url, params={"noCache": str(now)}, timeout=15)
    if resp.status_code != 200:
        raise Cloud189UploadError(f"获取天翼上传 RSA 公钥失败：HTTP {resp.status_code}")
    data = resp.json()
    if not isinstance(data, dict) or not str(data.get("pubKey") or "").strip() or not str(data.get("pkId") or "").strip():
        raise Cloud189UploadError(f"天翼上传 RSA 公钥响应异常：{str(data)[:200]}")
    pub_key = str(data["pubKey"]).strip()
    pk_id = str(data["pkId"]).strip()
    expire_raw = float(data.get("expire") or 0)
    expire_ts = expire_raw / 1000.0 if expire_raw > 1e12 else (expire_raw if expire_raw > now else now + 1800.0)
    with _RSA_KEY_CACHE_LOCK:
        try:
            _RSA_KEY_CACHE[session] = (pub_key, pk_id, expire_ts)
        except TypeError as exc:
            logger.debug("cloud189_upload rsa weakref cache skipped: %s", exc)
    return pub_key, pk_id


def _upload_api_get(
    adapter: Any,
    session: requests.Session,
    *,
    session_key: str,
    pub_key: str,
    pk_id: str,
    uri: str,
    params_str: str,
    timeout: float = 30.0,
    _allow_rsa_retry: bool = True,
) -> dict[str, Any]:
    encrypted_params, headers = sign_upload_request(
        session_key=session_key,
        uri=uri,
        params_str=params_str,
        pub_key=pub_key,
        pk_id=pk_id,
    )
    url = f"{UPLOAD_HOST}{uri}?params={encrypted_params}"
    req_fn = getattr(adapter, "_request_with_retry", None)
    if callable(req_fn):
        resp = req_fn(
            "GET",
            url,
            session=session,
            headers=headers,
            timeout=timeout,
        )
    else:
        resp = session.get(url, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        body_preview = resp.text[:200]
        if _allow_rsa_retry and resp.status_code == 403 and any(
            kw in body_preview.lower() for kw in ("pkid", "rsa", "expire", "encryptiontext")
        ):
            logger.warning("cloud189_upload 疑似 RSA 公钥过期，刷新公钥后重试一次 uri=%s", uri)
            fresh_pub, fresh_pk_id = _get_rsa_key(adapter, session, force_refresh=True)
            return _upload_api_get(
                adapter,
                session,
                session_key=session_key,
                pub_key=fresh_pub,
                pk_id=fresh_pk_id,
                uri=uri,
                params_str=params_str,
                timeout=timeout,
                _allow_rsa_retry=False,
            )
        raise Cloud189UploadError(f"天翼上传接口 {uri} 返回 HTTP {resp.status_code}: {body_preview}")
    try:
        payload = resp.json()
    except Exception as exc:
        raise Cloud189UploadError(f"天翼上传接口 {uri} 响应非 JSON: {resp.text[:200]}") from exc
    if not isinstance(payload, dict):
        raise Cloud189UploadError(f"天翼上传接口 {uri} 返回结构异常")
    code = str(payload.get("code") or "").strip().upper()
    if code and code not in {"SUCCESS", "0"}:
        msg = str(payload.get("message") or payload.get("msg") or payload.get("errorMsg") or code)
        raise Cloud189UploadError(f"天翼上传接口 {uri} 失败（code={code}）：{msg}")
    return payload


def _iter_fixed_chunks(stream: Any, slice_size: int) -> Iterable[bytes]:
    """将任意文件对象（含 `.read`）或字节迭代器规整为精确 `slice_size` 大小的分片（末片可小于 `slice_size`）。"""
    buf = bytearray()
    if hasattr(stream, "read") and callable(stream.read):
        while True:
            need = slice_size - len(buf)
            piece = stream.read(min(need, 1024 * 1024))
            if not piece:
                break
            buf.extend(piece)
            if len(buf) >= slice_size:
                yield bytes(buf[:slice_size])
                del buf[:slice_size]
    else:
        for piece in stream:
            if not piece:
                continue
            buf.extend(piece)
            while len(buf) >= slice_size:
                yield bytes(buf[:slice_size])
                del buf[:slice_size]
    if buf:
        yield bytes(buf)


def _put_part_with_retry(
    put_session: requests.Session,
    *,
    upload_url: str,
    headers: dict[str, str],
    chunk: bytes,
    part_num: int,
    max_retries: int = DEFAULT_PART_RETRIES,
    timeout: float = 120.0,
) -> None:
    last_exc: Exception | None = None
    # 避免把外层 Cookie 或冲突 Host 带到对象存储直传节点
    clean_headers = {k: v for k, v in headers.items() if k.lower() != "content-length"}
    for attempt in range(1, max(1, int(max_retries)) + 1):
        try:
            resp = put_session.put(upload_url, data=chunk, headers=clean_headers, timeout=timeout)
            if resp.status_code in (200, 201, 204):
                return
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                wait = 0.8 * (2 ** (attempt - 1))
                logger.warning(
                    "cloud189_upload 分片 PUT 瞬断重试 part=%s status=%s attempt=%s/%s wait=%.1fs",
                    part_num,
                    resp.status_code,
                    attempt,
                    max_retries,
                    wait,
                )
                time.sleep(wait)
                continue
            raise Cloud189UploadError(f"分片 {part_num} PUT 上传失败 HTTP {resp.status_code}: {resp.text[:200]}")
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_exc = exc
            if attempt >= max_retries:
                break
            wait = 0.8 * (2 ** (attempt - 1))
            logger.warning(
                "cloud189_upload 分片 PUT 网络异常重试 part=%s attempt=%s/%s wait=%.1fs err=%s",
                part_num,
                attempt,
                max_retries,
                wait,
                type(exc).__name__,
            )
            time.sleep(wait)
    raise Cloud189UploadError(f"分片 {part_num} PUT 重试耗尽：{last_exc}")


def upload_stream(
    adapter: Any,
    *,
    parent_folder_id: str,
    file_name: str,
    file_size: int,
    stream: Any,
    slice_size: int = DEFAULT_SLICE_SIZE,
    overwrite: bool = False,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    put_session: requests.Session | None = None,
) -> dict[str, Any]:
    """流式上传单个文件到天翼云盘指定目录。

    Parameters
    ----------
    adapter:
        已登录的 `Cloud189Adapter` 实例（内部持有 `_session` 与 `_ensure_login()`）。
    parent_folder_id:
        天翼目标父目录 ID（根目录为 `"-11"`，可通过 `adapter.mkdir(path)` 获取）。
    file_name:
        上传后的文件名。
    file_size:
        文件总字节数（用于 `initMultiUpload` 及进度回调）。
    stream:
        可读字节流（`file-like.read()` 或 `Iterable[bytes]`，如 `requests.Response.iter_content`）。
    slice_size:
        分片大小，默认 10 MiB。
    overwrite:
        目标重名时是否覆盖（`opertype=3` 覆盖，`1` 保留重命名）。
    """
    started = time.monotonic()
    ensure_login = getattr(adapter, "_ensure_login", None)
    if callable(ensure_login):
        ensure_login()
    session = getattr(adapter, "_session", None)
    if session is None:
        raise Cloud189UploadError("天翼适配器缺少有效 HTTP 会话")

    clean_name = str(file_name or "").strip()
    if not clean_name:
        raise Cloud189UploadError("上传文件名不能为空")
    folder_id = str(parent_folder_id or "-11").strip() or "-11"
    if folder_id == "0":
        folder_id = "-11"
    part_size = max(1 * 1024 * 1024, int(slice_size or DEFAULT_SLICE_SIZE))
    expected_size = max(0, int(file_size or 0))

    session_key = _get_session_key(adapter, session)

    # 1. initMultiUpload（lazyCheck=1 流式上传，仅对 fileName 做 URL 编码，其余字段原样拼入待加密串）
    init_params = (
        f"parentFolderId={folder_id}"
        f"&fileName={quote_plus(clean_name)}"
        f"&fileSize={expected_size}"
        f"&sliceSize={part_size}"
        f"&lazyCheck=1"
    )
    # 每次调用从缓存取当前有效 RSA 公钥（若中途因 403 自动刷新，后续分片自动复用新公钥）
    pub_key, pk_id = _get_rsa_key(adapter, session)
    init_resp = _upload_api_get(
        adapter,
        session,
        session_key=session_key,
        pub_key=pub_key,
        pk_id=pk_id,
        uri="/person/initMultiUpload",
        params_str=init_params,
    )
    init_data = init_resp.get("data") if isinstance(init_resp.get("data"), dict) else init_resp
    upload_file_id = str(init_data.get("uploadFileId") or "").strip()
    if not upload_file_id:
        raise Cloud189UploadError(f"initMultiUpload 缺少 uploadFileId：{str(init_resp)[:200]}")

    # 2. 逐片获取预签名 URL 并 PUT（10 MiB 分片）
    file_md5 = hashlib.md5()
    slice_md5s: list[str] = []
    uploaded_bytes = 0
    parts_uploaded = 0
    own_put_session = put_session is None
    uploader = put_session or requests.Session()
    try:
        for part_num, chunk in enumerate(_iter_fixed_chunks(stream, part_size), start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise Cloud189UploadCancelled("上传已取消")
            md5_obj = hashlib.md5(chunk)
            part_md5_hex = md5_obj.hexdigest().upper()
            part_md5_b64 = base64.b64encode(md5_obj.digest()).decode("ascii")
            file_md5.update(chunk)
            slice_md5s.append(part_md5_hex)

            # 对齐 OpenList drivers/189：partInfo 中的 Base64 原样拼入待加密串，不做额外 URL 转义
            part_info = f"{part_num}-{part_md5_b64}"
            url_params = f"partInfo={part_info}&uploadFileId={upload_file_id}"
            pub_key, pk_id = _get_rsa_key(adapter, session)
            url_resp = _upload_api_get(
                adapter,
                session,
                session_key=session_key,
                pub_key=pub_key,
                pk_id=pk_id,
                uri="/person/getMultiUploadUrls",
                params_str=url_params,
            )
            upload_urls = url_resp.get("uploadUrls")
            if not isinstance(upload_urls, dict) and isinstance(url_resp.get("data"), dict):
                upload_urls = url_resp["data"].get("uploadUrls")
            part_entry = (upload_urls or {}).get(f"partNumber_{part_num}") if isinstance(upload_urls, dict) else None
            if not isinstance(part_entry, dict) or not str(part_entry.get("requestURL") or "").strip():
                raise Cloud189UploadError(f"getMultiUploadUrls 缺少分片 {part_num} 的上传地址")

            req_url = str(part_entry["requestURL"]).strip()
            from app.core.net_safety import validate_outbound_url

            try:
                validate_outbound_url(req_url, allow_private_networks=False, allow_loopback=False)
            except ValueError as url_exc:
                raise Cloud189UploadError(f"天翼分片上传地址不安全（已拦截）：{url_exc}") from url_exc
            req_headers = parse_upload_headers(part_entry.get("requestHeader"))
            _put_part_with_retry(
                uploader,
                upload_url=req_url,
                headers=req_headers,
                chunk=chunk,
                part_num=part_num,
            )
            uploaded_bytes += len(chunk)
            parts_uploaded = part_num
            if progress_cb is not None:
                try:
                    progress_cb(uploaded_bytes, expected_size or uploaded_bytes)
                except Exception as exc:
                    logger.debug("cloud189_upload progress_cb 异常（忽略）: %s", exc)
    finally:
        if own_put_session:
            uploader.close()

    if cancel_event is not None and cancel_event.is_set():
        raise Cloud189UploadCancelled("上传已取消")

    # P1-4 (M-29): 提交前强制校验已上传总字节数与预期一致，防止源流提前中断提交残缺文件
    if expected_size and expected_size > 0 and uploaded_bytes != expected_size:
        raise Cloud189UploadError(
            f"天翼分片上传字节数不匹配：已传 {uploaded_bytes} != 预期 {expected_size}，已中止提交"
        )

    # 3. commitMultiUploadFile（分片列表为大写 hex，提交的 fileMd5/sliceMd5 为小写 hex，对齐 OpenList）
    file_md5_hex = file_md5.hexdigest()
    if len(slice_md5s) > 1:
        slice_md5_hex = hashlib.md5("\n".join(slice_md5s).encode("utf-8")).hexdigest()
    else:
        slice_md5_hex = file_md5_hex

    opertype = "3" if overwrite else "1"
    commit_params = (
        f"uploadFileId={upload_file_id}"
        f"&fileMd5={file_md5_hex}"
        f"&sliceMd5={slice_md5_hex}"
        f"&lazyCheck=1"
        f"&opertype={opertype}"
    )
    pub_key, pk_id = _get_rsa_key(adapter, session)
    commit_resp = _upload_api_get(
        adapter,
        session,
        session_key=session_key,
        pub_key=pub_key,
        pk_id=pk_id,
        uri="/person/commitMultiUploadFile",
        params_str=commit_params,
    )
    file_obj = commit_resp.get("file") if isinstance(commit_resp.get("file"), dict) else {}
    remote_fid = str(file_obj.get("userFileId") or file_obj.get("id") or commit_resp.get("userFileId") or "").strip()
    elapsed = round(time.monotonic() - started, 3)
    logger.info(
        "cloud189_upload 上传完成 name=%s bytes=%s parts=%s fid=%s elapsed=%.2fs",
        clean_name,
        uploaded_bytes,
        parts_uploaded,
        remote_fid or "-",
        elapsed,
    )
    return {
        "ok": True,
        "upload_file_id": upload_file_id,
        "file_id": remote_fid,
        "file_name": clean_name,
        "file_size": uploaded_bytes,
        "parts": parts_uploaded,
        "file_md5": file_md5_hex,
        "slice_md5": slice_md5_hex,
        "elapsed_s": elapsed,
    }


def rapid_upload_file(
    adapter: Any,
    *,
    parent_folder_id: str,
    file_name: str,
    file_size: int,
    file_md5: str,
    slice_md5: str,
    slice_size: int = DEFAULT_SLICE_SIZE,
    overwrite: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """v2.32.0: 天翼云盘网页端原生秒传（零流量探测 `fileDataExists == 1` 并按需 commit）。

    当 `dry_run=True` 时仅调用 `initMultiUpload(lazyCheck=0)` 探查云端指纹存在性，绝不调用
    `commitMultiUploadFile`、绝不在目标网盘创建任何文件。
    返回 `{"matched": True, "file_id": ..., "upload_file_id": ...}` 或 `{"matched": False, "reason": ...}`。
    绝不执行分片 PUT 上传。
    """
    ensure_login = getattr(adapter, "_ensure_login", None)
    if callable(ensure_login):
        ensure_login()
    session = getattr(adapter, "_session", None)
    if session is None:
        raise Cloud189UploadError("天翼适配器缺少有效 HTTP 会话")

    clean_name = str(file_name or "").strip()
    md5_lower = str(file_md5 or "").strip().lower()
    slice_lower = str(slice_md5 or md5_lower).strip().lower()
    expected_size = max(0, int(file_size or 0))
    if not clean_name or not md5_lower or expected_size <= 0:
        return {"matched": False, "reason": "缺少秒传所需的文件名、大小或 MD5"}

    folder_id = str(parent_folder_id or "-11").strip() or "-11"
    if folder_id == "0":
        folder_id = "-11"
    part_size = max(1 * 1024 * 1024, int(slice_size or DEFAULT_SLICE_SIZE))
    session_key = _get_session_key(adapter, session)
    pub_key, pk_id = _get_rsa_key(adapter, session)

    init_params = (
        f"parentFolderId={folder_id}"
        f"&fileName={quote_plus(clean_name)}"
        f"&fileSize={expected_size}"
        f"&sliceSize={part_size}"
        f"&fileMd5={md5_lower}"
        f"&sliceMd5={slice_lower}"
        f"&lazyCheck=0"
    )
    init_resp = _upload_api_get(
        adapter,
        session,
        session_key=session_key,
        pub_key=pub_key,
        pk_id=pk_id,
        uri="/person/initMultiUpload",
        params_str=init_params,
    )
    init_data = init_resp.get("data") if isinstance(init_resp.get("data"), dict) else init_resp
    upload_file_id = str(init_data.get("uploadFileId") or "").strip()
    file_exists_flag = init_data.get("fileDataExists")
    upload_type = init_data.get("uploadType")
    exists = str(file_exists_flag or "").strip() in {"1", "true", "True"} or str(upload_type or "").strip() == "1"
    if not exists or not upload_file_id:
        return {
            "matched": False,
            "dry_run": bool(dry_run),
            "file_created": False,
            "upload_file_id": upload_file_id,
            "reason": "天翼云端暂无匹配秒传指纹（fileDataExists=0）",
        }

    if dry_run:
        return {
            "matched": True,
            "dry_run": True,
            "file_created": False,
            "upload_file_id": upload_file_id,
            "file_id": "",
            "file_name": clean_name,
            "file_size": expected_size,
            "reason": "天翼云端命中秒传指纹（只读试算未调用 commit，未落文件）",
        }

    opertype = "3" if overwrite else "1"
    commit_params = (
        f"uploadFileId={upload_file_id}"
        f"&fileMd5={md5_lower}"
        f"&sliceMd5={slice_lower}"
        f"&lazyCheck=0"
        f"&opertype={opertype}"
    )
    pub_key, pk_id = _get_rsa_key(adapter, session)
    commit_resp = _upload_api_get(
        adapter,
        session,
        session_key=session_key,
        pub_key=pub_key,
        pk_id=pk_id,
        uri="/person/commitMultiUploadFile",
        params_str=commit_params,
    )
    file_obj = commit_resp.get("file") if isinstance(commit_resp.get("file"), dict) else {}
    remote_fid = str(file_obj.get("userFileId") or file_obj.get("id") or commit_resp.get("userFileId") or "").strip()
    logger.info(
        "cloud189_upload 秒传命中 name=%s size=%s fid=%s",
        clean_name,
        expected_size,
        remote_fid or "-",
    )
    return {
        "matched": True,
        "upload_file_id": upload_file_id,
        "file_id": remote_fid,
        "file_name": clean_name,
        "file_size": expected_size,
    }


__all__ = [
    "Cloud189UploadError",
    "Cloud189UploadCancelled",
    "DEFAULT_SLICE_SIZE",
    "aes_ecb_encrypt_hex",
    "rsa_encrypt_b64",
    "rsa_encrypt_hex",
    "sign_upload_request",
    "parse_upload_headers",
    "upload_stream",
    "rapid_upload_file",
]
