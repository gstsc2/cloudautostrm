"""v2.37.0 / D-37: 纯 Python 115 网盘原生上传与秒传模块（ECDH P-224 4.0 initupload + 阿里云 OSS 直传/分片上传，零新依赖）。

完整对齐权威开源实现 `SheltonZhu/115driver`：
1. `POST https://proapi.115.com/app/uploadinfo` 获取 `user_id` / `userkey` / `size_limit`；
2. `POST https://uplb.115.com/4.0/initupload.php?k_ec=<token>`（ECDH P-224 + AES-128-CBC + LZ4 block 解压）：
   - `status == 2`：秒传命中，零流量直接完成；
   - `status == 7`：按 `sign_check="start-end"` 计算区间 SHA1 二次校验；
   - `status == 1`：返回阿里云 OSS `bucket` / `object` / `callback` / `callback_var`；
3. `GET https://uplb.115.com/3.0/gettoken.php` 获取 STS 临时凭证；
4. 小文件（<= 10 MiB）单次 `PutObject`，大文件（> 10 MiB）走顺序 `MultipartUpload`（带 `sequential`、分片重试、STS 定期续期与 `x-oss-callback` 回调入库）。
"""

from __future__ import annotations

import base64
from email.utils import formatdate
import hashlib
import hmac
import json
import logging
import math
import os
import struct
import tempfile
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlencode, urlparse
from xml.etree import ElementTree as ET
import zlib

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import requests

logger = logging.getLogger(__name__)

API_UPLOAD_INFO = "https://proapi.115.com/app/uploadinfo"
API_UPLOAD_ENDPOINT = "https://uplb.115.com/3.0/getuploadinfo.php"
API_UPLOAD_INIT = "https://uplb.115.com/4.0/initupload.php"
API_UPLOAD_OSS_TOKEN = "https://uplb.115.com/3.0/gettoken.php"

_APP_VER = "36.2.28"
UA_115_BROWSER = f"Mozilla/5.0 115disk/{_APP_VER} 115Browser/{_APP_VER} 115wangpan_android/{_APP_VER}"
OSS_USER_AGENT = "aliyun-sdk-android/2.9.1"
DEFAULT_OSS_ENDPOINT = "cn-shenzhen.oss.aliyuncs.com"

_MD5_SALT = "Qclm8MGWUv59TnrR0XPg"
_CRC_SALT = b"^j>WD3Kr?J2gLFjD4W2y@"
_P224_BASE_LEN = 28
_REMOTE_PUB_KEY = bytes(
    [
        0x57, 0xA2, 0x92, 0x57, 0xCD, 0x23, 0x20, 0xE5,
        0xD6, 0xD1, 0x43, 0x32, 0x2F, 0xA4, 0xBB, 0x8A,
        0x3C, 0xF9, 0xD3, 0xCC, 0x62, 0x3E, 0xF5, 0xED,
        0xAC, 0x62, 0xB7, 0x67, 0x8A, 0x89, 0xC9, 0x1A,
        0x83, 0xBA, 0x80, 0x0D, 0x61, 0x29, 0xF5, 0x22,
        0xD0, 0x34, 0xC8, 0x95, 0xDD, 0x24, 0x65, 0x24,
        0x3A, 0xDD, 0xC2, 0x50, 0x95, 0x3B, 0xEE, 0xBA,
    ]
)

_SINGLE_PUT_MAX_BYTES = 10 * 1024 * 1024
_DEFAULT_PART_SIZE = 10 * 1024 * 1024
_MIN_PART_SIZE = 100 * 1024
_MAX_MULTIPART_PARTS = 10000
_SPOOL_MAX_BYTES = 64 * 1024 * 1024
_PRE_SHA1_LEN = 128 * 1024
_STS_REFRESH_SECONDS = 45 * 60


class Cloud115UploadError(RuntimeError):
    """115 上传或秒传协议异常。"""


class Cloud115UploadCancelled(Cloud115UploadError):
    """115 上传被用户取消。"""


# ---------------------------------------------------------------- LZ4 块解压与 ECDH-P224 4.0 协议


def _lz4_decompress_block(src: bytes) -> bytes:
    """纯 Python 标准 LZ4 block 解压（用于解包 115 initupload 4.0 响应）。"""
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while i < n:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        if i + lit_len > n:
            raise Cloud115UploadError("115 LZ4 literal 长度越界")
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break
        if i + 2 > n:
            raise Cloud115UploadError("115 LZ4 offset 数据截断")
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            raise Cloud115UploadError(f"115 LZ4 offset 非法 offset={offset} out_len={len(out)}")
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while i < n:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        for k in range(match_len):
            out.append(out[start + k])
    return bytes(out)


class Ecdh115Cipher:
    """115 上传 4.0 ECDH-P224 + AES-128-CBC + LZ4 加密器（对齐 115driver/pkg/crypto/ec115）。"""

    def __init__(self) -> None:
        curve = ec.SECP224R1()
        private_key = ec.generate_private_key(curve)
        pub_nums = private_key.public_key().public_numbers()
        x_bytes = pub_nums.x.to_bytes(_P224_BASE_LEN, "big")
        prefix = 0x03 if (pub_nums.y & 1) else 0x02
        self.pub_key = bytes([_P224_BASE_LEN + 1, prefix]) + x_bytes

        rx = int.from_bytes(_REMOTE_PUB_KEY[:_P224_BASE_LEN], "big")
        ry = int.from_bytes(_REMOTE_PUB_KEY[_P224_BASE_LEN:], "big")
        remote_pub = ec.EllipticCurvePublicNumbers(rx, ry, curve).public_key()
        shared = private_key.exchange(ec.ECDH(), remote_pub)
        self.key = shared[:16]
        self.iv = shared[-16:]

    def encode_token(self, timestamp: int) -> str:
        r1, r2 = os.urandom(2)
        t_bytes = struct.pack(">I", int(timestamp) & 0xFFFFFFFF)
        tmp = bytearray()
        for i in range(15):
            tmp.append(self.pub_key[i] ^ r1)
        tmp.extend((r1, 0x73 ^ r1, r1, r1, r1))
        for i in range(4):
            tmp.append(r1 ^ t_bytes[3 - i])
        for i in range(15, len(self.pub_key)):
            tmp.append(self.pub_key[i] ^ r2)
        tmp.extend((r2, 0x01 ^ r2, r2, r2, r2))
        crc = zlib.crc32(_CRC_SALT + bytes(tmp)) & 0xFFFFFFFF
        crc_bytes = struct.pack(">I", crc)
        for i in range(4):
            tmp.append(crc_bytes[3 - i])
        return base64.b64encode(bytes(tmp)).decode("ascii")

    def encrypt(self, plain: bytes) -> bytes:
        pad_len = 16 - (len(plain) % 16)
        padded = plain + bytes([pad_len]) * pad_len
        encryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).encryptor()
        return encryptor.update(padded) + encryptor.finalize()

    def decrypt(self, cipher_bytes: bytes) -> bytes:
        usable = len(cipher_bytes) - (len(cipher_bytes) % 16)
        if usable <= 0:
            raise Cloud115UploadError("115 加密响应为空")
        decryptor = Cipher(algorithms.AES(self.key), modes.CBC(self.iv)).decryptor()
        lz4_block = decryptor.update(cipher_bytes[:usable]) + decryptor.finalize()
        if len(lz4_block) < 2:
            raise Cloud115UploadError("115 解密响应长度不足")
        length = lz4_block[0] | (lz4_block[1] << 8)
        if 2 + length > len(lz4_block):
            raise Cloud115UploadError(f"115 解密块长度异常 length={length} block={len(lz4_block)}")
        return _lz4_decompress_block(lz4_block[2 : 2 + length])


def _generate_signature(user_id: str, user_key: str, file_sha1: str, target: str) -> str:
    h1 = hashlib.sha1(f"{user_id}{file_sha1}{target}0".encode("utf-8")).hexdigest()
    h2 = hashlib.sha1(f"{user_key}{h1}000000".encode("utf-8")).hexdigest()
    return h2.upper()


def _generate_token(
    user_id: str,
    file_sha1: str,
    file_size: int,
    timestamp_str: str,
    sign_key: str = "",
    sign_val: str = "",
) -> str:
    uid_md5 = hashlib.md5(user_id.encode("utf-8")).hexdigest()
    raw = f"{_MD5_SALT}{file_sha1}{file_size}{sign_key}{sign_val}{user_id}{timestamp_str}{uid_md5}{_APP_VER}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 115 账户上传信息与预上传


def _cookie_headers(adapter: Any) -> dict[str, str]:
    cookie = str(getattr(adapter, "cookie", "") or "").strip()
    if not cookie:
        raise Cloud115UploadError("115 账号缺少登录 Cookie")
    return {
        "Cookie": cookie,
        "User-Agent": UA_115_BROWSER,
    }


def get_upload_info(adapter: Any, *, force_refresh: bool = False, timeout: float = 15.0) -> dict[str, Any]:
    """获取 115 上传所需 user_id / userkey / size_limit，并在适配器实例内缓存（支持强刷防 userkey 过期）。"""
    if force_refresh:
        try:
            setattr(adapter, "_upload_info_cache", None)
        except Exception as exc:
            logger.debug("clear 115 upload_info cache skipped: %s", exc)
    else:
        cached = getattr(adapter, "_upload_info_cache", None)
        if isinstance(cached, dict) and cached.get("user_id") and cached.get("userkey"):
            return cached
    resp = requests.post(API_UPLOAD_INFO, headers=_cookie_headers(adapter), timeout=timeout)
    if resp.status_code != 200:
        raise Cloud115UploadError(f"获取 115 uploadinfo 失败 HTTP {resp.status_code}")
    try:
        data = resp.json()
    except Exception as exc:
        raise Cloud115UploadError(f"解析 115 uploadinfo JSON 失败: {exc}") from exc
    uid = str(data.get("user_id") or getattr(adapter, "user_id", "") or "").strip()
    ukey = str(data.get("userkey") or "").strip()
    if not uid or not ukey:
        raise Cloud115UploadError(f"115 uploadinfo 缺少 user_id/userkey: {data.get('error') or data.get('message') or data}")
    info = {
        "user_id": uid,
        "userkey": ukey,
        "size_limit": int(data.get("size_limit") or 0),
        "raw": data,
    }
    try:
        setattr(adapter, "_upload_info_cache", info)
        if not getattr(adapter, "user_id", None):
            setattr(adapter, "user_id", uid)
    except Exception as exc:
        logger.debug("cache 115 upload_info skipped: %s", exc)
    return info


def get_oss_token(adapter: Any, *, timeout: float = 15.0) -> dict[str, str]:
    resp = requests.get(API_UPLOAD_OSS_TOKEN, headers=_cookie_headers(adapter), timeout=timeout)
    if resp.status_code != 200:
        raise Cloud115UploadError(f"获取 115 OSS Token 失败 HTTP {resp.status_code}")
    data = resp.json() if resp.text.strip().startswith("{") else {}
    ak = str(data.get("AccessKeyID") or data.get("AccessKeyId") or "").strip()
    sk = str(data.get("AccessKeySecret") or "").strip()
    sts = str(data.get("SecurityToken") or "").strip()
    if not ak or not sk or not sts:
        raise Cloud115UploadError(f"115 OSS Token 响应不完整: status={data.get('StatusCode')}")
    return {
        "AccessKeyID": ak,
        "AccessKeySecret": sk,
        "SecurityToken": sts,
        "Expiration": str(data.get("Expiration") or ""),
    }


def get_oss_endpoint(adapter: Any, *, timeout: float = 10.0) -> str:
    try:
        resp = requests.get(API_UPLOAD_ENDPOINT, headers=_cookie_headers(adapter), timeout=timeout)
        if resp.status_code == 200 and resp.text.strip().startswith("{"):
            ep = str((resp.json() or {}).get("endpoint") or "").strip()
            if ep:
                parsed = urlparse(ep if "://" in ep else f"https://{ep}")
                if parsed.netloc:
                    return parsed.netloc
    except Exception as exc:
        logger.debug("115 getuploadinfo fallback default endpoint: %s", exc)
    return DEFAULT_OSS_ENDPOINT


def init_upload(
    adapter: Any,
    *,
    parent_folder_id: str,
    file_name: str,
    file_size: int,
    file_sha1: str,
    pre_sha1: str = "",
    sign_range_reader: Callable[[int, int], bytes] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """调用 115 4.0 initupload.php（ECDH 加密），自动处理 status=7 区间二次校验与 userkey 过期重试。

    D-46 修复要点（对齐权威实时实现 p115client / p115cipher）：
    - `t` 与 `k_ec` 时间戳统一使用 **10 位秒级 UNIX 时间戳**（4 字节 uint32，不溢出）；
    - `fileid` 保持 40 位大写十六进制 SHA1；
    - 遇 HTTP 401 或 `token`/`sig` 校验失败时自动失效 `_upload_info_cache` 重拉 `userkey` 重试一次（日志只打 user_id 与 userkey 长度，绝不落盘明文凭据）。
    """
    info = get_upload_info(adapter, timeout=timeout)
    size_limit = int(info.get("size_limit") or 0)
    if size_limit > 0 and file_size > size_limit:
        raise Cloud115UploadError(f"文件体积({file_size})超过 115 账号单文件上限({size_limit})")

    uid = str(info["user_id"])
    ukey = str(info["userkey"])
    dir_id = str(parent_folder_id or "0").strip() or "0"
    target = f"U_1_{dir_id}"
    sha1_up = str(file_sha1 or "").strip().upper()
    pre_up = str(pre_sha1 or "").strip().upper()
    if len(sha1_up) != 40:
        raise Cloud115UploadError("115 initupload 必须提供 40 位十六进制 SHA1")

    cipher = Ecdh115Cipher()
    sig = _generate_signature(uid, ukey, sha1_up, target)
    headers = {
        **_cookie_headers(adapter),
        "Content-Type": "application/x-www-form-urlencoded",
    }

    sign_key = ""
    sign_val = ""
    refreshed_upload_info = False
    for attempt_idx in range(4):
        ts_sec = int(time.time())
        ts_str = str(ts_sec)
        k_ec = cipher.encode_token(ts_sec)
        form: dict[str, str] = {
            "appid": "0",
            "appversion": _APP_VER,
            "userid": uid,
            "filename": file_name,
            "filesize": str(int(file_size)),
            "fileid": sha1_up,
            "target": target,
            "sig": sig,
            "topupload": "true",
            "t": ts_str,
            "token": _generate_token(uid, sha1_up, int(file_size), ts_str, sign_key, sign_val),
        }
        if pre_up:
            form["preid"] = pre_up
        if sign_key and sign_val:
            form["sign_key"] = sign_key
            form["sign_val"] = sign_val

        # D-46 关键根因修复：必须按 key 字典序编码（对齐 Go url.Values.Encode 与 p115cipher），
        # 使 `userid` 位于末尾，避免 115 服务端未剥离 AES-CBC PKCS#7 填充字节而污染 `token` 或 `sign_val`！
        encrypted = cipher.encrypt(urlencode(sorted(form.items())).encode("utf-8"))
        resp = requests.post(
            API_UPLOAD_INIT,
            params={"k_ec": k_ec},
            data=encrypted,
            headers=headers,
            timeout=timeout,
        )
        if resp.status_code == 401 and not refreshed_upload_info:
            refreshed_upload_info = True
            info = get_upload_info(adapter, force_refresh=True, timeout=timeout)
            uid = str(info["user_id"])
            ukey = str(info["userkey"])
            sig = _generate_signature(uid, ukey, sha1_up, target)
            logger.warning(
                "115 initupload HTTP 401，已刷新 uploadinfo 重试 user_id=%s userkey_len=%d",
                uid,
                len(ukey),
            )
            continue
        if resp.status_code != 200:
            raise Cloud115UploadError(
                f"115 initupload HTTP {resp.status_code} "
                f"(size={int(file_size)} fileid={sha1_up[:8]} target={target} has_preid={bool(pre_up)} attempt={attempt_idx + 1})"
            )

        raw_content = resp.content or b""
        if raw_content.lstrip().startswith(b"{"):
            result = json.loads(raw_content.decode("utf-8", errors="replace"))
        else:
            decrypted = cipher.decrypt(raw_content)
            result = json.loads(decrypted.decode("utf-8", errors="replace"))

        status_code = int(result.get("statuscode") or 0)
        if status_code not in (0, 701):
            msg_text = str(result.get("statusmsg") or result)
            msg_low = msg_text.lower()
            if (
                not refreshed_upload_info
                and (status_code == 400 or any(k in msg_low for k in ("token", "sig", "key", "auth")))
            ):
                refreshed_upload_info = True
                info = get_upload_info(adapter, force_refresh=True, timeout=timeout)
                uid = str(info["user_id"])
                ukey = str(info["userkey"])
                sig = _generate_signature(uid, ukey, sha1_up, target)
                logger.warning(
                    "115 initupload 失败 statuscode=%s，已刷新 uploadinfo 重试 user_id=%s userkey_len=%d",
                    status_code,
                    uid,
                    len(ukey),
                )
                continue
            raise Cloud115UploadError(
                f"115 initupload 失败 statuscode={status_code} msg={msg_text} "
                f"(size={int(file_size)} fileid={sha1_up[:8]} target={target} "
                f"has_preid={bool(pre_up)} pre_len={len(pre_up)} has_sign_key={bool(sign_key)} attempt={attempt_idx + 1})"
            )

        status = int(result.get("status") or 0)
        if status == 7:
            sign_key = str(result.get("sign_key") or "").strip()
            sign_check = str(result.get("sign_check") or "").strip()
            if not sign_key or "-" not in sign_check:
                raise Cloud115UploadError(
                    f"115 二次校验响应缺少 sign_key/sign_check (target={target} fileid={sha1_up[:8]})"
                )
            if sign_range_reader is None:
                raise Cloud115UploadError(
                    f"115 秒传需要区间二次校验（sign_check={sign_check}），但未提供 sign_range_reader"
                )
            start_s, end_s = sign_check.split("-", 1)
            start_i, end_i = int(start_s), int(end_s)
            expected_range_len = max(0, end_i - start_i + 1)
            piece = sign_range_reader(start_i, end_i)
            if not piece or (expected_range_len > 0 and len(piece) != expected_range_len):
                raise Cloud115UploadError(
                    f"115 二次校验读取区间 {sign_check} 失败（期望 {expected_range_len} B，实际 {len(piece or b'')} B）"
                )
            sign_val = hashlib.sha1(piece).hexdigest().upper()
            continue
        return result

    raise Cloud115UploadError("115 initupload 二次校验次数超限")


def rapid_upload_file(
    adapter: Any,
    *,
    parent_folder_id: str,
    file_name: str,
    file_size: int,
    file_sha1: str,
    pre_sha1: str = "",
    sign_range_reader: Callable[[int, int], bytes] | None = None,
) -> dict[str, Any]:
    """仅尝试 115 秒传（不落 OSS 数据）。返回 `{matched, file_id, pick_code, init_data, reason}`。"""
    try:
        init_data = init_upload(
            adapter,
            parent_folder_id=parent_folder_id,
            file_name=file_name,
            file_size=file_size,
            file_sha1=file_sha1,
            pre_sha1=pre_sha1,
            sign_range_reader=sign_range_reader,
        )
    except Exception as exc:
        return {"matched": False, "file_id": "", "pick_code": "", "init_data": None, "reason": str(exc)}

    status = int(init_data.get("status") or 0)
    if status == 2:
        return {
            "matched": True,
            "file_id": str(init_data.get("fileid") or init_data.get("pickcode") or ""),
            "pick_code": str(init_data.get("pickcode") or ""),
            "init_data": init_data,
            "reason": "",
        }
    return {
        "matched": False,
        "file_id": "",
        "pick_code": "",
        "init_data": init_data,
        "reason": f"115 未命中秒传（status={status}）",
    }


# ---------------------------------------------------------------- 阿里云 OSS 纯 Python 直传 / 分片上传


def _oss_sign_headers(
    *,
    method: str,
    bucket: str,
    object_key: str,
    subresource: str,
    oss_token: dict[str, str],
    content_type: str = "",
    content_md5: str = "",
    extra_oss_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    date_str = formatdate(usegmt=True)
    oss_headers: dict[str, str] = {
        "x-oss-security-token": str(oss_token["SecurityToken"]),
    }
    for k, v in (extra_oss_headers or {}).items():
        lk = str(k or "").strip().lower()
        if lk.startswith("x-oss-") and v is not None:
            oss_headers[lk] = str(v).strip()

    canon_oss = "".join(f"{k}:{oss_headers[k]}\n" for k in sorted(oss_headers.keys()))
    clean_key = str(object_key or "").lstrip("/")
    canon_resource = f"/{bucket}/{clean_key}"
    if subresource:
        canon_resource = f"{canon_resource}?{subresource}"

    string_to_sign = f"{method.upper()}\n{content_md5}\n{content_type}\n{date_str}\n{canon_oss}{canon_resource}"
    sig = base64.b64encode(
        hmac.new(
            str(oss_token["AccessKeySecret"]).encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
    ).decode("ascii")

    headers: dict[str, str] = {
        "Date": date_str,
        "User-Agent": OSS_USER_AGENT,
        "Authorization": f"OSS {oss_token['AccessKeyID']}:{sig}",
    }
    if content_type:
        headers["Content-Type"] = content_type
    if content_md5:
        headers["Content-MD5"] = content_md5
    for k, v in oss_headers.items():
        headers[k] = v
    return headers


def _extract_callback_headers(init_data: dict[str, Any]) -> dict[str, str]:
    cb = init_data.get("callback")
    if not isinstance(cb, dict):
        return {}
    cb_raw = str(cb.get("callback") or "")
    cb_var = str(cb.get("callback_var") or "")
    out: dict[str, str] = {}
    if cb_raw:
        out["x-oss-callback"] = base64.b64encode(cb_raw.encode("utf-8")).decode("ascii")
    if cb_var:
        out["x-oss-callback-var"] = base64.b64encode(cb_var.encode("utf-8")).decode("ascii")
    return out


def _choose_part_size(file_size: int) -> int:
    if file_size <= 0:
        return _DEFAULT_PART_SIZE
    min_needed = math.ceil(file_size / (_MAX_MULTIPART_PARTS - 100))
    part_size = max(_DEFAULT_PART_SIZE, min_needed)
    # 向上对齐到 1 MiB
    align = 1024 * 1024
    part_size = ((part_size + align - 1) // align) * align
    return max(_MIN_PART_SIZE, part_size)


def _iter_fixed_chunks(stream: Iterable[bytes], part_size: int) -> Iterable[bytes]:
    buf = bytearray()
    for raw in stream:
        if not raw:
            continue
        buf.extend(raw)
        while len(buf) >= part_size:
            yield bytes(buf[:part_size])
            del buf[:part_size]
    if buf:
        yield bytes(buf)


def _parse_115_callback_result(resp: requests.Response) -> dict[str, Any]:
    """P1-4 (B-14): 严格校验 115 OSS 回调入库响应，拒绝非 JSON / XML <Error> 及缺失 file_id/pick_code 的假成功。"""
    text = (resp.text or "").strip()
    if not text.startswith("{"):
        raise Cloud115UploadError(f"115 OSS 回调返回非 JSON 响应（疑似回调入库失败）: {text[:240]}")
    try:
        body = json.loads(text)
    except ValueError as exc:
        raise Cloud115UploadError(f"115 OSS 回调响应 JSON 解析失败: {text[:200]}") from exc
    if not isinstance(body, dict) or body.get("state") is False:
        raise Cloud115UploadError(f"115 OSS 回调入库失败: {body.get('error') or body.get('message') or body if isinstance(body, dict) else body}")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    file_id = str(data.get("file_id") or data.get("fid") or "").strip()
    pick_code = str(data.get("pick_code") or "").strip()
    if not file_id and not pick_code:
        raise Cloud115UploadError(f"115 OSS 回调缺少 file_id 与 pick_code，拒绝视为入库成功: {text[:240]}")
    return {
        "ok": True,
        "file_id": file_id,
        "pick_code": pick_code,
        "sha1": str(data.get("sha1") or ""),
        "raw": body,
    }


def _oss_put_single(
    *,
    endpoint: str,
    bucket: str,
    object_key: str,
    payload: bytes,
    oss_token: dict[str, str],
    callback_headers: dict[str, str],
    timeout: float = 120.0,
) -> dict[str, Any]:
    content_md5 = base64.b64encode(hashlib.md5(payload).digest()).decode("ascii")
    content_type = "application/octet-stream"
    headers = _oss_sign_headers(
        method="PUT",
        bucket=bucket,
        object_key=object_key,
        subresource="",
        oss_token=oss_token,
        content_type=content_type,
        content_md5=content_md5,
        extra_oss_headers=callback_headers,
    )
    url = f"https://{bucket}.{endpoint}/{object_key.lstrip('/')}"
    last_err: Exception | None = None
    # P1-4 (M-29): 单 PUT 补 3 次指数退避重试；仅接受 HTTP 200/201（彻底拒收 203 回调失败码）
    for attempt in range(1, 4):
        try:
            resp = requests.put(url, data=payload, headers=headers, timeout=timeout)
            if resp.status_code in (200, 201):
                return _parse_115_callback_result(resp)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                wait_s = min(8.0, 1.5 * attempt)
                logger.warning("115 OSS PutObject HTTP %s，第 %d 次重试 (%.1fs)", resp.status_code, attempt, wait_s)
                time.sleep(wait_s)
                continue
            raise Cloud115UploadError(f"115 OSS PutObject 失败 HTTP {resp.status_code}: {resp.text[:300]}")
        except Cloud115UploadError:
            raise
        except Exception as exc:
            last_err = exc
            if attempt < 3:
                wait_s = min(8.0, 1.5 * attempt)
                logger.warning("115 OSS PutObject 网络异常，第 %d 次重试 (%.1fs): %s", attempt, wait_s, exc)
                time.sleep(wait_s)
                continue
            raise Cloud115UploadError(f"115 OSS PutObject 网络失败: {exc}") from exc
    raise Cloud115UploadError(f"115 OSS PutObject 失败: {last_err}")


def _oss_upload_multipart(
    adapter: Any,
    *,
    endpoint: str,
    bucket: str,
    object_key: str,
    file_size: int,
    stream: Iterable[bytes],
    callback_headers: dict[str, str],
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    oss_token = get_oss_token(adapter)
    token_fetched_at = time.monotonic()

    def _maybe_refresh_token() -> None:
        nonlocal oss_token, token_fetched_at
        if (time.monotonic() - token_fetched_at) >= _STS_REFRESH_SECONDS:
            oss_token = get_oss_token(adapter)
            token_fetched_at = time.monotonic()

    base_url = f"https://{bucket}.{endpoint}/{object_key.lstrip('/')}"

    # 1. InitiateMultipartUpload（OSS 规范：sequential 与 uploads 按字典序签名）
    init_sub = "sequential&uploads"
    init_headers = _oss_sign_headers(
        method="POST",
        bucket=bucket,
        object_key=object_key,
        subresource=init_sub,
        oss_token=oss_token,
        extra_oss_headers={"x-oss-enable-sha1": "true"},
    )
    init_resp = requests.post(f"{base_url}?{init_sub}", headers=init_headers, timeout=30)
    if init_resp.status_code not in (200, 201):
        raise Cloud115UploadError(f"115 OSS InitiateMultipartUpload 失败 HTTP {init_resp.status_code}: {init_resp.text[:300]}")
    try:
        root = ET.fromstring(init_resp.text)
        upload_id = ""
        for elem in root.iter():
            if elem.tag.endswith("UploadId") and elem.text:
                upload_id = elem.text.strip()
                break
    except Exception as exc:
        raise Cloud115UploadError(f"解析 115 OSS UploadId 失败: {exc}") from exc
    if not upload_id:
        raise Cloud115UploadError("115 OSS InitiateMultipartUpload 未返回 UploadId")

    part_size = _choose_part_size(file_size)
    parts: list[tuple[int, str]] = []
    uploaded_bytes = 0

    try:
        for part_num, chunk in enumerate(_iter_fixed_chunks(stream, part_size), start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise Cloud115UploadCancelled("115 分片上传已取消")

            content_md5 = base64.b64encode(hashlib.md5(chunk).digest()).decode("ascii")
            sub = f"partNumber={part_num}&uploadId={upload_id}"
            etag = ""
            last_err: Exception | None = None
            for attempt in range(1, 6):
                if cancel_event is not None and cancel_event.is_set():
                    raise Cloud115UploadCancelled("115 分片上传已取消")
                try:
                    _maybe_refresh_token()
                    part_headers = _oss_sign_headers(
                        method="PUT",
                        bucket=bucket,
                        object_key=object_key,
                        subresource=sub,
                        oss_token=oss_token,
                        content_type="application/octet-stream",
                        content_md5=content_md5,
                    )
                    resp = requests.put(f"{base_url}?{sub}", data=chunk, headers=part_headers, timeout=timeout)
                    if resp.status_code in (200, 201):
                        etag = str(resp.headers.get("ETag") or resp.headers.get("etag") or "").strip()
                        last_err = None
                        break
                    if resp.status_code in (403, 408, 429, 500, 502, 503, 504) and attempt < 5:
                        if resp.status_code == 403:
                            oss_token = get_oss_token(adapter)
                            token_fetched_at = time.monotonic()
                        wait_s = min(10.0, 1.5 * attempt)
                        logger.warning(
                            "cloud115_upload 分片 PUT 重试 part=%s status=%s attempt=%s/5 wait=%.1fs",
                            part_num,
                            resp.status_code,
                            attempt,
                            wait_s,
                        )
                        time.sleep(wait_s)
                        continue
                    raise Cloud115UploadError(f"115 OSS UploadPart #{part_num} 失败 HTTP {resp.status_code}: {resp.text[:200]}")
                except Cloud115UploadCancelled:
                    raise
                except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                    last_err = exc
                    if attempt < 5:
                        wait_s = min(10.0, 1.5 * attempt)
                        logger.warning(
                            "cloud115_upload 分片网络异常重试 part=%s attempt=%s/5 wait=%.1fs err=%s",
                            part_num,
                            attempt,
                            wait_s,
                            exc,
                        )
                        time.sleep(wait_s)
                        continue
                    raise Cloud115UploadError(f"115 OSS UploadPart #{part_num} 网络失败: {exc}") from exc
            if last_err is not None:
                raise Cloud115UploadError(f"115 OSS UploadPart #{part_num} 失败: {last_err}") from last_err

            parts.append((part_num, etag or f'"{hashlib.md5(chunk).hexdigest()}"'))
            uploaded_bytes += len(chunk)
            if callable(progress_cb):
                try:
                    progress_cb(uploaded_bytes, file_size)
                except Exception as cb_exc:
                    logger.debug("cloud115_upload progress_cb 异常（忽略）: %s", cb_exc)

        # 3. CompleteMultipartUpload 前强校验上传总字节数一致，杜绝截断损坏文件提交入库（P1-4 M-29）
        if file_size > 0 and uploaded_bytes != file_size:
            raise Cloud115UploadError(
                f"115 OSS 分片上传字节数不匹配：已传 {uploaded_bytes} != 预期 {file_size}，已中止提交"
            )
        _maybe_refresh_token()
        xml_parts = "".join(
            f"<Part><PartNumber>{pn}</PartNumber><ETag>{et}</ETag></Part>"
            for pn, et in parts
        )
        xml_body = f"<CompleteMultipartUpload>{xml_parts}</CompleteMultipartUpload>".encode("utf-8")
        comp_sub = f"uploadId={upload_id}"
        comp_headers = _oss_sign_headers(
            method="POST",
            bucket=bucket,
            object_key=object_key,
            subresource=comp_sub,
            oss_token=oss_token,
            content_type="application/xml",
            extra_oss_headers=callback_headers,
        )
        comp_resp = requests.post(f"{base_url}?{comp_sub}", data=xml_body, headers=comp_headers, timeout=60)
        if comp_resp.status_code not in (200, 201):
            raise Cloud115UploadError(
                f"115 OSS CompleteMultipartUpload 失败 HTTP {comp_resp.status_code}: {comp_resp.text[:300]}"
            )
        return _parse_115_callback_result(comp_resp)
    except Exception:
        # 尝试中止未完成的 OSS MultipartUpload，避免残片滞留
        try:
            abort_sub = f"uploadId={upload_id}"
            abort_headers = _oss_sign_headers(
                method="DELETE",
                bucket=bucket,
                object_key=object_key,
                subresource=abort_sub,
                oss_token=oss_token,
            )
            requests.delete(f"{base_url}?{abort_sub}", headers=abort_headers, timeout=15)
        except Exception as abort_exc:
            logger.debug("115 OSS AbortMultipartUpload 跳过 upload_id=%s err=%s", upload_id, abort_exc)
        raise


def _iter_file_chunks(fp: Any, chunk_size: int = 1024 * 1024) -> Iterable[bytes]:
    fp.seek(0)
    while True:
        data = fp.read(chunk_size)
        if not data:
            break
        yield data


def upload_stream(
    adapter: Any,
    *,
    parent_folder_id: str,
    file_name: str,
    file_size: int,
    stream: Iterable[bytes] | None = None,
    file_sha1: str = "",
    pre_sha1: str = "",
    sign_range_reader: Callable[[int, int], bytes] | None = None,
    stream_reopener: Callable[[], Iterable[bytes]] | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """流式上传文件到 115 网盘：先走 4.0 initupload 秒传，未命中则自动走阿里云 OSS 单传/分片上传。"""
    started = time.monotonic()
    sha1_hex = str(file_sha1 or "").strip().upper()
    pre_hex = str(pre_sha1 or "").strip().upper()
    actual_size = int(file_size or 0)
    spool_fp = None
    active_stream = stream
    range_reader = sign_range_reader

    try:
        # D-47: 大文件（>64 MiB）且无预知 SHA1 时，先预检 115 uploadinfo / 单文件体积上限与 OSS Token，
        # 避免先白下载 1.6 GB 才发现 Cookie/userkey/体积限制失败；有预知 SHA1 时直接先走 init_upload 零流量判秒传。
        if len(sha1_hex) != 40 and actual_size > _SPOOL_MAX_BYTES:
            info_pre = get_upload_info(adapter)
            size_limit_pre = int(info_pre.get("size_limit") or 0)
            if size_limit_pre > 0 and actual_size > size_limit_pre:
                raise Cloud115UploadError(
                    f"文件体积({actual_size})超过 115 账号单文件上限({size_limit_pre})"
                )
            get_oss_token(adapter)

        # 1. 若未预知 SHA1，自动单遍计算（小文件 <=64 MiB 落临时文件免二遍读；大文件借助 stream_reopener 零落盘且严格封顶 64 MiB）
        if len(sha1_hex) != 40:
            if active_stream is None and callable(stream_reopener):
                active_stream = stream_reopener()
            if active_stream is None:
                raise Cloud115UploadError("缺少上传数据流且未提供文件 SHA1")

            use_spool = (0 < actual_size <= _SPOOL_MAX_BYTES) or (actual_size <= 0 and not callable(stream_reopener)) or (actual_size <= 0 and callable(stream_reopener))
            if actual_size > _SPOOL_MAX_BYTES and callable(stream_reopener):
                use_spool = False
            if use_spool:
                spool_fp = tempfile.TemporaryFile()

            h_full = hashlib.sha1()
            h_pre = hashlib.sha1()
            pre_rem = _PRE_SHA1_LEN
            counted = 0
            for chunk in active_stream:
                if cancel_event is not None and cancel_event.is_set():
                    raise Cloud115UploadCancelled("115 上传计算哈希阶段已取消")
                if not chunk:
                    continue
                h_full.update(chunk)
                if pre_rem > 0:
                    take = chunk[:pre_rem]
                    h_pre.update(take)
                    pre_rem -= len(take)
                if spool_fp is not None:
                    if (counted + len(chunk) > _SPOOL_MAX_BYTES) and callable(stream_reopener):
                        # D-47: 未知体积流超过 64 MiB 上限时立即释放 spool，改用 stream_reopener 零落盘上传
                        try:
                            spool_fp.close()
                        except Exception as sp_exc:
                            logger.debug("drop oversized spool file failed: %s", sp_exc)
                        spool_fp = None
                    else:
                        spool_fp.write(chunk)
                counted += len(chunk)

            if actual_size > 0 and counted != actual_size:
                raise Cloud115UploadError(
                    f"115 上传源流不完整（期望 {actual_size} B，实际读取 {counted} B），已中止上传"
                )
            sha1_hex = h_full.hexdigest().upper()
            pre_hex = h_pre.hexdigest().upper()
            actual_size = counted

            if spool_fp is not None:
                def _spool_range_reader(start: int, end: int, _fp: Any = spool_fp) -> bytes:
                    _fp.seek(start)
                    return _fp.read(max(0, end - start + 1))

                if range_reader is None:
                    range_reader = _spool_range_reader
                active_stream = _iter_file_chunks(spool_fp)
            else:
                active_stream = None
        elif len(pre_hex) != 40 and actual_size > _PRE_SHA1_LEN and callable(range_reader):
            # D-46/D-47: 已知完整 SHA1 但缺少 pre_sha1 时，仅按 Range 读取前 128 KiB 补齐 preid（~0.1s）
            try:
                head_bytes = range_reader(0, _PRE_SHA1_LEN - 1)
                if head_bytes:
                    pre_hex = hashlib.sha1(head_bytes).hexdigest().upper()
            except Exception as pre_exc:
                logger.debug("cloud115_upload range pre_sha1 fallback skipped: %s", pre_exc)

        # 2. 4.0 initupload（优先秒传）
        init_data = init_upload(
            adapter,
            parent_folder_id=parent_folder_id,
            file_name=file_name,
            file_size=actual_size,
            file_sha1=sha1_hex,
            pre_sha1=pre_hex,
            sign_range_reader=range_reader,
        )
        status = int(init_data.get("status") or 0)
        if status == 2:
            if callable(progress_cb):
                try:
                    progress_cb(actual_size, actual_size)
                except Exception as cb_exc:
                    logger.debug("cloud115_upload rapid progress_cb 异常（忽略）: %s", cb_exc)
            logger.info("cloud115_upload 秒传命中 name=%s size=%s elapsed=%.2fs", file_name, actual_size, time.monotonic() - started)
            return {
                "ok": True,
                "rapid": True,
                "file_id": str(init_data.get("fileid") or init_data.get("pickcode") or ""),
                "pick_code": str(init_data.get("pickcode") or ""),
                "sha1": sha1_hex,
                "size": actual_size,
            }
        if status != 1:
            raise Cloud115UploadError(f"115 initupload 返回非预期状态 status={status} resp={init_data}")

        bucket = str(init_data.get("bucket") or "").strip()
        object_key = str(init_data.get("object") or "").strip()
        if not bucket or not object_key:
            raise Cloud115UploadError("115 initupload 未返回 OSS bucket/object 参数")

        if active_stream is None:
            if callable(stream_reopener):
                active_stream = stream_reopener()
            else:
                raise Cloud115UploadError("115 秒传未命中且无法重新打开源数据流执行 OSS 上传")

        callback_headers = _extract_callback_headers(init_data)
        endpoint = get_oss_endpoint(adapter)

        if actual_size <= _SINGLE_PUT_MAX_BYTES:
            payload = b"".join(chunk for chunk in active_stream if chunk)
            if actual_size > 0 and len(payload) != actual_size:
                raise Cloud115UploadError(
                    f"115 OSS 单次上传字节数不匹配：已读 {len(payload)} != 预期 {actual_size}，已中止上传"
                )
            oss_token = get_oss_token(adapter)
            res = _oss_put_single(
                endpoint=endpoint,
                bucket=bucket,
                object_key=object_key,
                payload=payload,
                oss_token=oss_token,
                callback_headers=callback_headers,
            )
            if callable(progress_cb):
                try:
                    progress_cb(len(payload), actual_size or len(payload))
                except Exception as cb_exc:
                    logger.debug("cloud115_upload single put progress_cb 异常（忽略）: %s", cb_exc)
        else:
            res = _oss_upload_multipart(
                adapter,
                endpoint=endpoint,
                bucket=bucket,
                object_key=object_key,
                file_size=actual_size,
                stream=active_stream,
                callback_headers=callback_headers,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
            )

        logger.info(
            "cloud115_upload OSS 上传完成 name=%s bytes=%s fid=%s elapsed=%.2fs",
            file_name,
            actual_size,
            res.get("file_id"),
            time.monotonic() - started,
        )
        return {
            "ok": True,
            "rapid": False,
            "file_id": str(res.get("file_id") or ""),
            "pick_code": str(res.get("pick_code") or ""),
            "sha1": sha1_hex,
            "size": actual_size,
        }
    finally:
        if spool_fp is not None:
            try:
                spool_fp.close()
            except Exception as close_exc:
                logger.debug("close 115 upload spool file failed: %s", close_exc)


__all__ = [
    "Cloud115UploadCancelled",
    "Cloud115UploadError",
    "Ecdh115Cipher",
    "get_oss_endpoint",
    "get_oss_token",
    "get_upload_info",
    "init_upload",
    "rapid_upload_file",
    "upload_stream",
]
