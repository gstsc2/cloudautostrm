"""v3.1.0 (WP-3): 多网盘临时加密分享创建与撤链实现（光鸭 / 天翼个人云兜底 / 115 分批）。

独立模块承载 `create_share` / `delete_share` 实现，避免膨胀已达棘轮上限的巨石适配器文件。
所有分享强制短效（expire_days=1）+ 加密提取码，绝不创建长期公开外链。
"""

from __future__ import annotations

import logging
import secrets
import string
import time
from typing import Any, Dict, List

from app.core.net_safety import scrub_sensitive_text

logger = logging.getLogger(__name__)

_CODE_ALPHABET = string.ascii_lowercase + string.digits
MAX_115_SHARE_FIDS = 50


def _ensure_passcode(raw: str | None, *, length: int = 4) -> str:
    code = str(raw or "").strip()
    if code:
        return code[:8]
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(max(4, length)))


def _clean_fids(fids: List[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in fids or []:
        fid = str(raw or "").strip()
        if fid and fid not in seen:
            seen.add(fid)
            out.append(fid)
    return out


# ------------------------------------------------------------------ Guangya (光鸭)


def _guangya_extract_pwd_id(share_url: str, fallback: str) -> str:
    url = str(share_url or "").strip()
    if "/s/" in url:
        seg = url.split("/s/", 1)[1].split("?", 1)[0].split("#", 1)[0].strip("/")
        if seg:
            return seg
    return fallback


def guangya_create_share(
    adapter: Any,
    fids: List[str],
    *,
    expire_days: int = 1,
    password: str = "",
) -> Dict[str, Any]:
    clean = _clean_fids(fids)
    if not clean:
        raise ValueError("guangya create_share requires non-empty fids")
    adapter._ensure_login()
    code = _ensure_passcode(password, length=4)
    days = max(1, min(30, int(expire_days or 1)))
    # 对齐光鸭现行 Web V2 接口（/userres/v1/share_file）：validateDuration 单位为秒，shareType=2 为自定义提取码
    validate_duration = 86400 if days <= 1 else (604800 if days <= 7 else 2592000)
    payload = adapter._client._request_json(
        "POST",
        f"{adapter._client.API_USERRES_V2}/share_file",
        json={
            "fileIds": clean,
            "title": f"share_{clean[0]}"[:60],
            "validateDuration": validate_duration,
            "shareType": 2,
            "code": code,
            "downloadType": 1,
            "maxRestoreCount": 0,
        },
    )
    if isinstance(payload, dict) and payload.get("code") not in (None, 0, "0"):
        raise RuntimeError(f"光鸭创建临时分享失败: {payload.get('msg') or payload}")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    share_id = str(
        data.get("shareId")
        or data.get("share_id")
        or data.get("id")
        or ""
    ).strip()
    share_url = str(
        data.get("shareUrl")
        or data.get("share_url")
        or data.get("url")
        or (f"https://www.guangyapan.com/s/{share_id}" if share_id else "")
    ).strip()
    pwd_id = _guangya_extract_pwd_id(share_url, share_id)
    final_code = str(data.get("code") or data.get("passcode") or code).strip()
    if not share_id and not share_url:
        raise RuntimeError(f"光鸭创建临时分享失败: {payload}")
    return {
        "code": 0,
        "message": "success",
        "data": {
            "share_id": share_id or pwd_id.split("_", 1)[0],
            "pwd_id": pwd_id or share_id,
            "share_url": share_url,
            "password": final_code,
        },
    }


def guangya_delete_share(adapter: Any, share_id: str) -> Dict[str, Any]:
    sid = str(share_id or "").strip()
    if not sid:
        return {"code": 0, "message": "empty share_id", "data": {"deleted": False}}
    adapter._ensure_login()
    # 光鸭 /userres/v1/delete_share 接收数值型分享记录 ID（去掉 shareUrl 里的 _userId 后缀）
    del_id = sid.split("_", 1)[0] if "_" in sid else sid
    payload = adapter._client._request_json(
        "POST",
        f"{adapter._client.API_USERRES_V2}/delete_share",
        json={"ids": [del_id]},
    )
    if (not isinstance(payload, dict) or payload.get("status", 200) not in (200, "200")
            or payload.get("code", 0) not in (0, "0")
            or ("code" not in payload and payload.get("msg") != "success")):
        raise RuntimeError("光鸭取消临时分享失败")
    return {
        "code": 0,
        "message": "success",
        "data": {"share_id": del_id, "deleted": True, "raw": payload},
    }


# ------------------------------------------------------------------ Cloud189 (天翼个人云兜底)


def cloud189_create_share(
    adapter: Any,
    fids: List[str],
    *,
    expire_days: int = 1,
    password: str = "",
) -> Dict[str, Any]:
    from app.extensions.adapters.cloud189_family_ops import is_family_storage_space

    if is_family_storage_space(adapter):
        raise RuntimeError("天翼家庭云空间直接走 Tier-0 同家庭组零拷贝，禁止走个人云临时分享")
    clean = _clean_fids(fids)
    if not clean or "-11" in clean:
        raise ValueError("cloud189 create_share requires valid non-root file fids")
    days = max(1, min(7, int(expire_days or 1)))
    host_url = adapter.get_effective_base_url(adapter.HOST_URL)
    params: Dict[str, Any] = {
        "fileId": ",".join(clean),
        "expireTime": days,
        "shareType": 3,  # 私密加密分享
        "noCache": str(time.time()),
    }
    j = adapter._request_json(
        "GET",
        f"{host_url}/api/open/share/createShareLink.action",
        params=params,
        timeout=20,
    )
    if not isinstance(j, dict) or adapter._has_api_error(j):
        raise RuntimeError(f"天翼个人云创建临时分享失败: {j}")
    item: Dict[str, Any] = j
    if isinstance(j.get("shareLinkList"), list) and j["shareLinkList"]:
        first = j["shareLinkList"][0]
        if isinstance(first, dict):
            item = first
    share_id = str(item.get("shareId") or item.get("id") or item.get("shareCode") or "").strip()
    share_url = str(item.get("url") or item.get("shortUrl") or item.get("shareUrl") or "").strip()
    access_code = str(item.get("accessCode") or item.get("passcode") or password or "").strip()
    if not share_url and item.get("shareCode"):
        share_url = f"https://cloud.189.cn/t/{item['shareCode']}"
    if not share_id and not share_url:
        raise RuntimeError(f"天翼个人云分享响应缺少 shareId/url: {j}")
    return {
        "code": 0,
        "message": "success",
        "data": {
            "share_id": share_id,
            "pwd_id": str(item.get("shareCode") or share_id),
            "share_url": share_url,
            "password": access_code,
        },
    }


def cloud189_delete_share(adapter: Any, share_id: str) -> Dict[str, Any]:
    sid = str(share_id or "").strip()
    if not sid:
        return {"code": 0, "message": "empty share_id", "data": {"deleted": False}}
    host_url = adapter.get_effective_base_url(adapter.HOST_URL)
    j = adapter._request_json(
        "GET",
        f"{host_url}/api/open/share/cancelShare.action",
        params={"shareIdList": sid, "cancelType": 1, "noCache": str(time.time())},
        timeout=15,
    )
    if not isinstance(j, dict) or not j or adapter._has_api_error(j):
        raise RuntimeError("天翼取消临时分享失败")
    return {"code": 0, "message": "success", "data": {"share_id": sid, "deleted": True}}


# ------------------------------------------------------------------ Cloud115 (115 单文件/分批 <=50)


_CLOUD115_SHARE_RESTRICTED_ERRNOS = frozenset({4200040})
_CLOUD115_SHARE_RESTRICTED_KEYWORDS = ("限制分享", "禁止分享")


class ShareRejected(RuntimeError):
    """Provider explicitly declined a write, or validation failed before dispatch."""

    def __init__(self, message: str, *, errno: int | None = None, account_restricted: bool = False) -> None:
        super().__init__(message)
        self.errno = errno
        self.account_restricted = bool(account_restricted)


def cloud115_create_share(
    adapter: Any,
    fids: List[str],
    *,
    expire_days: int = 1,
    password: str = "",
) -> Dict[str, Any]:
    clean = _clean_fids(fids)
    if not clean:
        raise ValueError("115 create_share requires non-empty fids")
    if len(clean) > MAX_115_SHARE_FIDS:
        raise ValueError(f"115 create_share 严禁单批超过 {MAX_115_SHARE_FIDS} 个文件（got {len(clean)}）")
    uid = str(adapter._extract_uid_from_cookie() or "").strip()
    if not uid:
        raise ShareRejected("115 创建临时分享需要有效的网页 Cookie（UID）")
    code = _ensure_passcode(password, length=4)
    if int(expire_days) != 1:
        raise ValueError("115 temporary shares require one-day retention")
    resp = adapter._request(
        adapter.auth_session,
        "POST",
        f"{adapter.WEB_URL}/webapi/share/send", idempotent=False,
        data={
            "user_id": uid,
            "file_ids": ",".join(clean),
            "ignore_warn": "1",
            "is_asc": "0",
            "order": "user_ptime",
        },
        timeout=20,
    )
    payload = adapter._safe_json(resp)
    if not isinstance(payload, dict) or not payload.get("state"):
        if (isinstance(payload, dict) and payload.get("state") in (False, 0) and not payload.get("uncertain")
                and getattr(resp, "status_code", 200) < 500 and getattr(resp, "status_code", 200) != 408):
            raw_errno = payload.get("errno") if payload.get("errno") not in (None, "") else payload.get("errNo")
            try:
                errno_int = int(str(raw_errno))
            except (ValueError, TypeError):
                errno_int = None
            raw_err = str(payload.get("error") or payload.get("message") or payload.get("errtype") or "").strip()
            clean_err = scrub_sensitive_text(raw_err)[:120]
            restricted = errno_int in _CLOUD115_SHARE_RESTRICTED_ERRNOS or any(
                k in clean_err for k in _CLOUD115_SHARE_RESTRICTED_KEYWORDS)
            detail = ": ".join(filter(None, [f"errno={errno_int}" if errno_int is not None else "", clean_err]))
            msg = "115 创建临时分享被拒绝" + (f"（{detail}）" if detail else "")
            raise ShareRejected(msg, errno=errno_int, account_restricted=restricted)
        raise RuntimeError("115 share receipt uncertain")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    share_code = str(data.get("share_code") or "").strip()
    share_url = str(data.get("share_url") or (f"{adapter.WEB_URL}/s/{share_code}" if share_code else "")).strip()
    receive_code = str(data.get("receive_code") or code).strip()
    if not share_code:
        raise RuntimeError("115 创建分享未返回 share_code")
    # 实机证实：115 /webapi/share/send 默认已绑定随机 4 位提取码（bind_receive_code=1）；
    # 对新建分享立刻调 /webapi/share/updateshare（无论改时长还是自定义码）均会触发 115 侧瞬间失效（errno=4100009）。
    # 短效隔离由 share_pool 归还即撤链（action=cancel）+ Wave-2 孤儿分享自动回收保障。
    return {
        "code": 0,
        "message": "success",
        "data": {
            "share_id": share_code,
            "pwd_id": share_code,
            "share_url": share_url,
            "password": receive_code,
        },
    }


def cloud115_delete_share(adapter: Any, share_id: str) -> Dict[str, Any]:
    sid = str(share_id or "").strip()
    if not sid:
        return {"code": 0, "message": "empty share_id", "data": {"deleted": False}}
    uid = str(adapter._extract_uid_from_cookie() or "").strip()
    resp = adapter._request(
        adapter.auth_session,
        "POST",
        f"{adapter.WEB_URL}/webapi/share/updateshare",
        data={
            "user_id": uid,
            "share_code": sid,
            "action": "cancel",
        },
        timeout=15,
    )
    payload = adapter._safe_json(resp)
    if not isinstance(payload, dict) or payload.get("state") not in (True, 1):
        raise RuntimeError("115 撤销临时分享失败")
    return {"code": 0, "message": "success", "data": {"share_id": sid, "deleted": True}}


def cloud115_list_shares(adapter, *, since, until, ids_only=False):
    """Return only complete file sets. Fail closed on ambiguous or partial pages."""
    offset, seen = 0, set()
    while True:
        reply = adapter._safe_json(adapter._request(adapter.auth_session, "GET",
            f"{adapter.API_URL}/share/slist", params={"offset": offset, "limit": 100}, timeout=15))
        if not isinstance(reply, dict) or not reply.get("state"):
            raise RuntimeError("share_listing_unavailable")
        rows = reply.get("list") if "list" in reply else reply.get("data")
        if not isinstance(rows, list):
            raise RuntimeError("share_listing_unavailable")
        for row in rows:
            sid = str(row.get("share_code") or "")
            created = int(row.get("create_time") or row.get("share_time") or 0)
            if created > 10**12:
                created //= 1000
            if not sid or (not ids_only and not created) or sid in seen:
                raise RuntimeError("share_listing_incomplete")
            seen.add(sid)
            if ids_only:
                yield dict(share_id=sid)
                continue
            if not since <= created <= until:
                continue
            snap = adapter._safe_json(adapter._request(adapter.auth_session, "GET",
                f"{adapter.API_URL}/share/snap", params={"share_code": sid, "offset": 0, "limit": 100,
                "cid": 0, "receive_code": row.get("receive_code", "")}, timeout=15))
            data = snap.get("data") or {}
            files = data.get("list")
            if (not snap.get("state") or not isinstance(files, list) or not files or len(files) >= 100
                    or data.get("has_more") or int(data.get("count") or len(files)) != len(files)):
                raise RuntimeError("share_members_incomplete")
            member_ids = []
            for item in files:
                mid = str(item.get("fid") or item.get("cid") or "").strip() if isinstance(item, dict) else ""
                if not mid:
                    raise RuntimeError("share_members_incomplete")
                member_ids.append(mid)
            yield dict(share_id=sid, created_at=created, fids=member_ids)
        offset += len(rows)
        total = int(reply.get("count") or 0)
        if total and offset == total:
            return
        if offset > 100000 or (total and offset > total):
            raise RuntimeError("share_listing_truncated")
        if not rows:
            if total:
                raise RuntimeError("share_listing_truncated")
            return
