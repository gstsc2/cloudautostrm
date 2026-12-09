"""v2.58.0 Wave 1 (API-2): 白名单骨架式「一键脱敏协议诊断快照」服务。

安全与隔离硬护栏：
1. 仅限管理员写权限（路由层 DRIVE_ACCOUNT_WRITE），单账号 60s 冷却防刷；
2. 强制运行于 PRIORITY_BACKGROUND，零长 DB 会话、临时独立适配器实例不写入全局缓存，退出时完整关闭临时 Session；
   对已落库真实生产账号传入真实 account_name（绝不输出至诊断 JSON），允许合法复用跨进程刷新锁并在触发 Token 旋转时正常持久化落库；
3. 严禁仅靠黑名单正则导出原始响应——统一采用「Schema 骨架 + 白名单状态键」提取：
   - 请求侧仅保留 method、host+path（长随机/含点/含%/非ASCII/数字ID段打码）、query 参数键名（值一律 `<str:len>`）、通道类型与生效覆写；
   - 响应侧仅保留 http_status、content_type、递归 JSON 骨架（键名+类型+列表长度，动态数字/长随机键归一为 `<dynamic_key>`）与白名单业务状态键（经脱敏）；
   - 文件名、用户昵称、Cookie、Token、直链 URL 与查询参数值一律丢弃（下载探测仅留文件扩展名、目标域名与响应头键名）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import requests

from app.core.errors import ApiError, bad_request, not_found
from app.core.net_safety import normalize_account_proxy_url, scrub_sensitive_text
from app.db.session import session_scope
from app.extensions.adapters.adapter_factory import AdapterFactory, iter_adapter_sessions
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drive_op import (
    PRIORITY_BACKGROUND,
    DriveErrorKind,
    classify_drive_error,
    configure_session_pool,
    drive_op_priority,
    infer_adapter_channel,
)
from app.models.drive_account import DriveAccount
from app.services.lsdir_engine.cliff_guard import extract_listing_items_strict
from app.services.lsdir_engine.profiles import get_drive_scan_profile

logger = logging.getLogger(__name__)

_DIAG_COOLDOWN_SECONDS = 60.0
_DIAG_COOLDOWN_LOCK = threading.Lock()
_DIAG_LAST_RUN_MONO: dict[int, float | None] = {}
_MAX_CAPTURED_HTTP_TRACES = 8
_MAX_TRACE_BODY_BYTES = 262144
_DIAG_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_WHITELIST_STATUS_KEYS = frozenset(
    {
        "code",
        "errno",
        "err_no",
        "errcode",
        "status",
        "state",
        "ok",
        "success",
        "msg",
        "message",
        "error",
        "error_code",
        "errmsg",
        "next",
        "Next",
        "next_marker",
        "has_more",
        "hasMore",
        "total",
        "count",
        "total_count",
        "page",
        "limit",
        "per_page",
    }
)

_LONG_OPAQUE_SEG_RE = re.compile(r"^[A-Za-z0-9_\-]{24,}$")
_URL_IN_TEXT_RE = re.compile(r"(?:https?|socks(?:4a?|5h?))://[^\s\"'<>)]+", re.I)
_MEDIA_FILENAME_IN_TEXT_RE = re.compile(
    r"[^\s/\\:\"'<>|]{1,160}\.(?:mkv|mp4|avi|mov|wmv|flv|ts|m2ts|iso|strm|nfo|ass|srt|sub|sup|jpg|jpeg|png|webp)\b",
    re.I,
)


def _scrub_diagnostic_text(text: str | None, *, max_len: int = 220, account_name: str = "") -> str:
    """对协议诊断输出文本执行严格脱敏：剥离 URL 账密/路径/查询值、私网 IP、文件名、账号名与多盘凭据。"""
    raw = str(text or "").strip()
    if not raw:
        return ""

    def _replace_url(m: re.Match[str]) -> str:
        u = m.group(0)
        try:
            parsed = urlsplit(u)
            host = (parsed.hostname or "").lower()
            port = f":{parsed.port}" if parsed.port else ""
            safe_path = _sanitize_request_path(parsed.path or "/")
            scheme = (parsed.scheme or "https").lower()
            return f"{scheme}://{host}{port}{safe_path}"
        except ValueError:
            return "<url>"

    cleaned = _URL_IN_TEXT_RE.sub(_replace_url, raw)
    if account_name and len(account_name.strip()) >= 2:
        cleaned = cleaned.replace(account_name.strip(), "<account>")
    cleaned = _MEDIA_FILENAME_IN_TEXT_RE.sub("<file>", cleaned)
    return scrub_sensitive_text(cleaned, max_len=max_len)


def reset_protocol_diagnostic_cooldowns() -> None:
    """供测试环境重置单账号 60s 协议诊断冷却表。"""
    with _DIAG_COOLDOWN_LOCK:
        _DIAG_LAST_RUN_MONO.clear()


def _check_and_reserve_cooldown(account_id: int) -> None:
    aid = int(account_id)
    now = time.monotonic()
    with _DIAG_COOLDOWN_LOCK:
        expired = [
            k
            for k, ts in _DIAG_LAST_RUN_MONO.items()
            if ts is None or (now - ts) >= _DIAG_COOLDOWN_SECONDS
        ]
        for k in expired:
            _DIAG_LAST_RUN_MONO.pop(k, None)
        last = _DIAG_LAST_RUN_MONO.get(aid)
        if last is not None and (now - last) < _DIAG_COOLDOWN_SECONDS:
            rem = max(1, int(round(_DIAG_COOLDOWN_SECONDS - (now - last))))
            raise ApiError(
                code="DRIVE_PROTOCOL_DIAG_COOLDOWN",
                message=f"该账号协议诊断冷却中，请 {rem} 秒后再试",
                http_status=429,
                detail=f"retry_after={rem}",
            )
        _DIAG_LAST_RUN_MONO[aid] = now


def _sanitize_request_path(path: str) -> str:
    raw = str(path or "/")
    segs = raw.split("/")
    cleaned: list[str] = []
    for seg in segs:
        if not seg:
            cleaned.append("")
            continue
        is_dynamic_or_sensitive = (
            bool(_LONG_OPAQUE_SEG_RE.match(seg))
            or "." in seg
            or "%" in seg
            or any(ord(ch) > 127 for ch in seg)
            or (seg.isdigit() and len(seg) >= 6)
        )
        if is_dynamic_or_sensitive:
            cleaned.append(f"<seg:{len(seg)}>")
        else:
            cleaned.append(seg[:64])
    return "/".join(cleaned) or "/"


def _sanitize_query_keys(query: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not query:
        return out
    for idx, (k, v) in enumerate(parse_qsl(query, keep_blank_values=True)):
        if idx >= 40:
            out["__truncated__"] = "true"
            break
        key = str(k or "").strip()[:64]
        if key:
            out[key] = f"<str:{len(str(v or ''))}>"
    return out


def extract_json_schema_skeleton(
    value: Any,
    *,
    depth: int = 0,
    max_depth: int = 5,
    max_keys: int = 40,
) -> Any:
    """递归提取纯结构 JSON 骨架（仅键名、类型、数组长度，绝不包含任何业务值或个人隐私）。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if depth >= max_depth:
        if isinstance(value, dict):
            return f"dict(keys={len(value)})"
        if isinstance(value, list):
            return f"list(len={len(value)})"
        return type(value).__name__
    if isinstance(value, list):
        item_schema = (
            extract_json_schema_skeleton(value[0], depth=depth + 1, max_depth=max_depth, max_keys=max_keys)
            if value
            else None
        )
        return {
            "_type": "list",
            "_len": len(value),
            "_item_schema": item_schema,
        }
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        items = list(value.items())
        for k, v in items[:max_keys]:
            raw_k = str(k)[:80]
            if (raw_k.isdigit() and len(raw_k) >= 6) or _LONG_OPAQUE_SEG_RE.match(raw_k):
                norm_k = "<dynamic_key>"
            else:
                norm_k = raw_k
            if norm_k not in out:
                out[norm_k] = extract_json_schema_skeleton(
                    v, depth=depth + 1, max_depth=max_depth, max_keys=max_keys
                )
        if len(items) > max_keys:
            out["__truncated_keys__"] = len(items) - max_keys
        return out
    return type(value).__name__


def extract_whitelisted_status_fields(payload: Any) -> dict[str, Any]:
    """仅白名单提取顶层及一层 data 下的无敏感状态/分页字段，字符串统一过脱敏。"""
    if not isinstance(payload, dict):
        return {}
    out: dict[str, Any] = {}

    def _collect(src: dict[str, Any], prefix: str = "") -> None:
        for key, val in src.items():
            k_str = str(key or "").strip()
            if k_str not in _WHITELIST_STATUS_KEYS:
                continue
            if isinstance(val, (dict, list)):
                continue
            full_k = f"{prefix}{k_str}"
            if isinstance(val, str):
                out[full_k] = _scrub_diagnostic_text(val, max_len=180)
            elif isinstance(val, (bool, int, float)) or val is None:
                out[full_k] = val

    _collect(payload)
    nested = payload.get("data")
    if isinstance(nested, dict):
        _collect(nested, prefix="data.")
    return out


def _install_http_trace_tap(
    adapter: Any,
    traces: list[dict[str, Any]],
    *,
    channel: str,
    max_traces: int = _MAX_CAPTURED_HTTP_TRACES,
) -> list[tuple[Any, Any]]:
    """临时挂载只读请求/响应骨架采样器到临时适配器的 Session（退出必恢复）。"""
    patched: list[tuple[Any, Any]] = []
    seen_ids: set[int] = set()
    for sess in iter_adapter_sessions(adapter):
        sid = id(sess)
        if sid in seen_ids or not callable(getattr(sess, "send", None)):
            continue
        seen_ids.add(sid)
        orig_send = sess.send

        def _wrapped_send(request_obj: Any, *args: Any, _orig=orig_send, **kwargs: Any) -> Any:
            t0 = time.monotonic()
            resp = _orig(request_obj, *args, **kwargs)
            elapsed_ms = int(round((time.monotonic() - t0) * 1000))
            if len(traces) < max_traces:
                try:
                    url = str(getattr(request_obj, "url", "") or "")
                    parsed = urlsplit(url)
                    headers_obj = getattr(resp, "headers", None) or {}
                    raw_ct = str(headers_obj.get("Content-Type") or "")
                    base_ct = raw_ct.split(";", 1)[0].strip().lower()
                    raw_cl = headers_obj.get("Content-Length")
                    content_len = -1
                    if raw_cl is not None:
                        try:
                            content_len = int(str(raw_cl).strip())
                        except (TypeError, ValueError):
                            content_len = -1
                    status_code = int(getattr(resp, "status_code", 0) or 0)
                    entry: dict[str, Any] = {
                        "request": {
                            "method": str(getattr(request_obj, "method", "GET") or "GET").upper(),
                            "host": scrub_sensitive_text((parsed.hostname or "").lower(), max_len=120),
                            "path": _sanitize_request_path(parsed.path),
                            "query_keys": _sanitize_query_keys(parsed.query),
                            "channel": channel,
                        },
                        "response": {
                            "http_status": status_code,
                            "content_type": base_ct or "unknown",
                            "elapsed_ms": elapsed_ms,
                            "is_json": False,
                            "schema_skeleton": None,
                            "status_fields": {},
                            "body_kind": "empty",
                        },
                    }
                    is_stream = bool(kwargs.get("stream"))
                    is_text_like = (
                        (not base_ct)
                        or ("json" in base_ct)
                        or base_ct.startswith("text/")
                        or ("xml" in base_ct)
                        or ("html" in base_ct)
                    )
                    if is_stream or (not is_text_like) or (content_len > _MAX_TRACE_BODY_BYTES):
                        entry["response"]["body_kind"] = "stream_skipped"
                    else:
                        try:
                            parsed_json = resp.json()
                            entry["response"]["is_json"] = True
                            entry["response"]["body_kind"] = "json"
                            entry["response"]["schema_skeleton"] = extract_json_schema_skeleton(parsed_json)
                            entry["response"]["status_fields"] = extract_whitelisted_status_fields(parsed_json)
                        except (ValueError, requests.RequestException, OSError, RuntimeError, TypeError):
                            try:
                                text_head = str(getattr(resp, "text", "") or "")[:120].lstrip().lower()
                                if text_head.startswith(("<!doctype", "<html")):
                                    entry["response"]["body_kind"] = "html"
                                elif text_head:
                                    entry["response"]["body_kind"] = "text"
                            except (requests.RequestException, OSError, RuntimeError, TypeError):
                                entry["response"]["body_kind"] = "stream_skipped"
                    traces.append(entry)
                except Exception as trace_exc:
                    logger.debug("protocol diagnostic trace capture skipped: %s", trace_exc)
            return resp

        sess.send = _wrapped_send
        patched.append((sess, orig_send))
    return patched


def _pick_first_file_entry(items: list[dict[str, Any]]) -> tuple[str, str, dict[str, Any]]:
    """从采样列表中挑选第 1 个非目录文件，返回 (fid, file_ext, item_meta)；调用方严禁将文件名写入输出 JSON。"""
    for item in items:
        if not isinstance(item, dict):
            continue
        if bool(item.get("dir") or item.get("is_dir") or item.get("isFolder")):
            continue
        fid = str(
            item.get("fid")
            or item.get("fs_id")
            or item.get("file_id")
            or item.get("id")
            or item.get("fileId")
            or ""
        ).strip()
        if not fid:
            continue
        raw_name = str(item.get("file_name") or item.get("name") or item.get("server_filename") or "").strip()
        ext = os.path.splitext(raw_name)[1].lower()[:16] if raw_name else ""
        return fid, ext, item
    return "", "", {}


def _invoke_adapter_download_probe(
    adapter: Any,
    *,
    drive_type: str,
    sample_fid: str,
    sample_item: dict[str, Any],
) -> tuple[bool, Any, str | None]:
    """按各真实适配器签名调用单文件直链探测（优先 get_download_url_by_fid / get_download_info_by_fid）。"""
    dt = str(drive_type or "").strip().lower()
    fn_url_by_fid = getattr(adapter, "get_download_url_by_fid", None)
    fn_info_by_fid = getattr(adapter, "get_download_info_by_fid", None)

    if callable(fn_url_by_fid):
        if dt == "115":
            pickcode = str(sample_item.get("pick_code") or sample_item.get("pc") or "").strip()
            if pickcode:
                try:
                    return True, fn_url_by_fid(sample_fid, user_agent=_DIAG_USER_AGENT, pickcode=pickcode), None
                except TypeError as exc:
                    logger.debug("protocol diagnostic 115 pickcode kw fallback: %s", exc)
        elif dt == "123pan":
            try:
                return True, fn_url_by_fid(sample_fid, user_agent=_DIAG_USER_AGENT, file_meta=sample_item), None
            except TypeError as exc:
                logger.debug("protocol diagnostic 123pan file_meta kw fallback: %s", exc)
        elif dt == "cloud189":
            try:
                fsize = int(sample_item.get("size") or 0)
            except (TypeError, ValueError):
                fsize = 0
            if fsize > 0:
                try:
                    return True, fn_url_by_fid(sample_fid, user_agent=_DIAG_USER_AGENT, file_size=fsize), None
                except TypeError as exc:
                    logger.debug("protocol diagnostic cloud189 file_size kw fallback: %s", exc)
        try:
            return True, fn_url_by_fid(sample_fid, user_agent=_DIAG_USER_AGENT), None
        except TypeError:
            return True, fn_url_by_fid(sample_fid), None

    if callable(fn_info_by_fid):
        try:
            return True, fn_info_by_fid(sample_fid, user_agent=_DIAG_USER_AGENT), None
        except TypeError:
            return True, fn_info_by_fid(sample_fid), None

    legacy_fn = getattr(adapter, "get_download_url", None) or getattr(adapter, "get_file_download_url", None)
    if callable(legacy_fn):
        return True, legacy_fn(sample_fid), None

    return False, None, "unsupported_by_drive"


def _build_diagnosis_summary(
    *,
    drive_type: str,
    channel: str,
    init_step: dict[str, Any],
    lsdir_step: dict[str, Any],
    download_step: dict[str, Any],
) -> dict[str, Any]:
    for step_name, step in (("init", init_step), ("ls_dir", lsdir_step), ("download", download_step)):
        if step.get("attempted") and not step.get("ok"):
            kind = str(step.get("error_kind") or DriveErrorKind.UNKNOWN.value)
            if kind == DriveErrorKind.PROTOCOL_DRIFT.value:
                return {
                    "status": "protocol_drift",
                    "failed_stage": step_name,
                    "error_kind": kind,
                    "summary": f"在 {step_name} 阶段检测到疑似网盘接口/响应字段改版（{step.get('error') or 'schema_drift'}）",
                    "recommendation": "建议复制本脱敏快照 JSON 对照 OpenList 最新驱动提交排查；如该盘支持 OpenAPI 可优先改用 OpenAPI 通道。",
                }
            if kind == DriveErrorKind.AUTH.value:
                return {
                    "status": "auth_expired",
                    "failed_stage": step_name,
                    "error_kind": kind,
                    "summary": f"在 {step_name} 阶段鉴权失败，凭据可能已过期或失效",
                    "recommendation": "请重新扫码或更新该账号 Cookie / Token 后再试。",
                }
            if kind in (DriveErrorKind.RATE_LIMIT.value, DriveErrorKind.RISK_CONTROL.value):
                return {
                    "status": kind,
                    "failed_stage": step_name,
                    "error_kind": kind,
                    "summary": f"在 {step_name} 阶段触发上游限流或风控",
                    "recommendation": "请稍后重试或适当调低该账号的扫盘速率（scan_rps）。",
                }
            return {
                "status": "error",
                "failed_stage": step_name,
                "error_kind": kind,
                "summary": f"在 {step_name} 阶段调用异常：{step.get('error') or 'unknown'}",
                "recommendation": "请核对网络代理、账号凭据与下方 HTTP 骨架状态码。",
            }
    return {
        "status": "ok",
        "failed_stage": None,
        "error_kind": None,
        "summary": f"{drive_type}（{channel}）协议初始化与目录骨架校验正常",
        "recommendation": "无需处理；如需留档可点击复制或下载本脱敏快照 JSON。",
    }


def capture_drive_protocol_diagnostic_snapshot(
    account_id: int,
    *,
    sample_path: str | None = None,
    include_download_probe: bool = True,
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """对指定网盘账号执行只读、低优先级、白名单骨架脱敏协议诊断并返回结构化快照。"""
    aid = int(account_id)

    with session_scope(auto_commit=False) as rdb:
        account = rdb.get(DriveAccount, aid)
        if account is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "驱动账号不存在")
        drive_type = str(account.drive_type or "").strip()
        account_name = str(account.name or "").strip()
        config_json = account.config_json
        cookie = account.cookie

    if drive_type not in AdapterFactory.get_supported_types():
        raise bad_request("DRIVE_TYPE_INVALID", "不支持的驱动类型")

    runtime_config = AdapterRegistry.parse_config_json(drive_type, config_json, cookie)
    runtime_cookie = AdapterRegistry.serialize_config(drive_type, runtime_config)
    adapter_class = AdapterFactory.ADAPTER_MAP.get(drive_type)
    if adapter_class is None:
        raise bad_request("DRIVE_TYPE_INVALID", "不支持的驱动类型")

    # 账号与驱动合法性校验通过后再扣 60s 冷却，避免 404/400 污染冷却表
    _check_and_reserve_cooldown(aid)

    resolved_cfg = adapter_class.resolve_runtime_config(config=runtime_config, cookie=runtime_cookie)
    raw_proxy = str((resolved_cfg or {}).get("proxy_url") or "").strip()
    norm_proxy = normalize_account_proxy_url(raw_proxy) if raw_proxy else ""
    profile = get_drive_scan_profile(drive_type)

    traces: list[dict[str, Any]] = []
    init_step: dict[str, Any] = {"attempted": True, "ok": False, "elapsed_ms": 0, "error_kind": None, "error": None}
    lsdir_step: dict[str, Any] = {
        "attempted": False,
        "ok": False,
        "elapsed_ms": 0,
        "strict_schema_ok": False,
        "item_count": 0,
        "dir_count": 0,
        "file_count": 0,
        "listing_schema_skeleton": None,
        "listing_status_fields": {},
        "sample_item_schema": None,
        "error_kind": None,
        "error": None,
    }
    download_step: dict[str, Any] = {
        "attempted": False,
        "ok": False,
        "elapsed_ms": 0,
        "file_ext": "",
        "url_scheme": "",
        "url_host": "",
        "header_keys": [],
        "skipped_reason": None,
        "error_kind": None,
        "error": None,
    }

    adapter: Any = None
    patched_sessions: list[tuple[Any, Any]] = []
    channel = infer_adapter_channel(None, resolved_cfg if isinstance(resolved_cfg, dict) else None)
    pre_export_cfg: Any = None
    post_export_cfg: Any = None

    # F-B02: 对已落库真实生产账号严禁套用 ephemeral_preview_credential_guard() 或假账号哨兵，
    # 保证旋转 refresh_token（阿里/迅雷/115 OpenAPI/光鸭/夸克&UC TV）合法复用跨进程锁并写回 DB
    with drive_op_priority(PRIORITY_BACKGROUND):
        try:
            adapter = adapter_class(
                cookie=runtime_cookie,
                index=0,
                config=resolved_cfg,
                account_name=account_name,
                no_login=False,
            )
            setattr(adapter, "account_name", account_name)
            if hasattr(adapter, "_account_name"):
                setattr(adapter, "_account_name", account_name)
            channel = infer_adapter_channel(adapter, resolved_cfg if isinstance(resolved_cfg, dict) else None)
            if callable(getattr(adapter, "export_runtime_config", None)):
                try:
                    pre_export_cfg = adapter.export_runtime_config()
                except Exception as exp_exc:
                    logger.debug("protocol diagnostic pre export_runtime_config skipped: %s", exp_exc)

            for sess_obj in iter_adapter_sessions(adapter):
                if hasattr(sess_obj, "mount"):
                    configure_session_pool(sess_obj, pool_connections=2, pool_maxsize=4)
                    if norm_proxy:
                        sess_obj.trust_env = False
                        sess_obj.proxies = {"http": norm_proxy, "https": norm_proxy}

            patched_sessions = _install_http_trace_tap(adapter, traces, channel=channel)

            # Stage 1: adapter.init()
            t0 = time.monotonic()
            try:
                ok_init = bool(adapter.init())
                init_step["elapsed_ms"] = int(round((time.monotonic() - t0) * 1000))
                init_step["ok"] = ok_init
                if not ok_init:
                    raw_err = str(getattr(adapter, "last_init_error", "") or "驱动初始化失败")
                    cls_err = classify_drive_error(raw_err, drive_type=drive_type)
                    init_step["error_kind"] = cls_err.kind.value
                    init_step["error"] = _scrub_diagnostic_text(raw_err, max_len=220, account_name=account_name)
            except Exception as exc:
                init_step["elapsed_ms"] = int(round((time.monotonic() - t0) * 1000))
                cls_err = classify_drive_error(exc, drive_type=drive_type)
                init_step["error_kind"] = cls_err.kind.value
                init_step["error"] = _scrub_diagnostic_text(
                    str(exc) or type(exc).__name__, max_len=220, account_name=account_name
                )

            # Stage 2: ls_dir(root or sample_path, max_items=5)
            sampled_items: list[dict[str, Any]] = []
            if init_step["ok"]:
                lsdir_step["attempted"] = True
                t1 = time.monotonic()
                try:
                    target_fid = str(getattr(profile, "root_fid", "0") or "0")
                    clean_sample = str(sample_path or "").strip()
                    if clean_sample and clean_sample != "/":
                        get_fids_fn = getattr(adapter, "get_fids", None)
                        if not callable(get_fids_fn):
                            raise ValueError("sample_path_unsupported: 当前驱动不支持按路径解析采样目录")
                        fid_res = get_fids_fn([clean_sample]) or []
                        resolved_fid = (
                            str(fid_res[0].get("fid") or "").strip()
                            if (fid_res and isinstance(fid_res[0], dict))
                            else ""
                        )
                        if not resolved_fid:
                            raise ValueError("sample_path_not_found: 未解析到有效的采样目录 ID")
                        target_fid = resolved_fid
                    listing = adapter.ls_dir(target_fid, max_items=5)
                    lsdir_step["elapsed_ms"] = int(round((time.monotonic() - t1) * 1000))
                    lsdir_step["listing_schema_skeleton"] = extract_json_schema_skeleton(listing)
                    lsdir_step["listing_status_fields"] = extract_whitelisted_status_fields(listing)
                    sampled_items = extract_listing_items_strict(
                        "ls_dir",
                        listing,
                        drive_type=drive_type,
                        channel=channel,
                    )
                    lsdir_step["strict_schema_ok"] = True
                    lsdir_step["ok"] = True
                    lsdir_step["item_count"] = len(sampled_items)
                    dir_cnt = sum(
                        1 for it in sampled_items if bool(it.get("dir") or it.get("is_dir") or it.get("isFolder"))
                    )
                    lsdir_step["dir_count"] = dir_cnt
                    lsdir_step["file_count"] = max(0, len(sampled_items) - dir_cnt)
                    if sampled_items:
                        lsdir_step["sample_item_schema"] = extract_json_schema_skeleton(sampled_items[0])
                except Exception as exc:
                    lsdir_step["elapsed_ms"] = int(round((time.monotonic() - t1) * 1000))
                    cls_err = classify_drive_error(exc, drive_type=drive_type)
                    lsdir_step["error_kind"] = cls_err.kind.value
                    lsdir_step["error"] = _scrub_diagnostic_text(
                        str(exc) or type(exc).__name__, max_len=220, account_name=account_name
                    )

            # Stage 3: optional 1-file download URL probe (no filename or URL query emitted)
            if include_download_probe and lsdir_step["ok"] and sampled_items:
                sample_fid, sample_ext, sample_item = _pick_first_file_entry(sampled_items)
                if sample_fid:
                    t2 = time.monotonic()
                    try:
                        attempted_dl, dl_res, skipped_reason = _invoke_adapter_download_probe(
                            adapter,
                            drive_type=drive_type,
                            sample_fid=sample_fid,
                            sample_item=sample_item,
                        )
                        if not attempted_dl:
                            download_step["skipped_reason"] = skipped_reason or "unsupported_by_drive"
                        else:
                            download_step["attempted"] = True
                            download_step["file_ext"] = sample_ext
                            download_step["elapsed_ms"] = int(round((time.monotonic() - t2) * 1000))
                            url_str = ""
                            hdr_keys: list[str] = []
                            if isinstance(dl_res, str):
                                url_str = dl_res.strip()
                            elif isinstance(dl_res, dict):
                                url_str = str(dl_res.get("url") or dl_res.get("download_url") or "").strip()
                                hdrs = dl_res.get("headers") or dl_res.get("header")
                                if isinstance(hdrs, dict):
                                    hdr_keys = sorted(str(k)[:48] for k in hdrs.keys())[:16]
                            if url_str:
                                parsed_dl = urlsplit(url_str)
                                download_step["ok"] = True
                                download_step["url_scheme"] = (parsed_dl.scheme or "").lower()
                                download_step["url_host"] = scrub_sensitive_text(
                                    (parsed_dl.hostname or "").lower(), max_len=120
                                )
                                download_step["header_keys"] = hdr_keys
                            else:
                                download_step["error_kind"] = DriveErrorKind.PROTOCOL_DRIFT.value
                                download_step["error"] = "download_probe returned empty url"
                    except Exception as exc:
                        download_step["attempted"] = True
                        download_step["file_ext"] = sample_ext
                        download_step["elapsed_ms"] = int(round((time.monotonic() - t2) * 1000))
                        cls_err = classify_drive_error(exc, drive_type=drive_type)
                        download_step["error_kind"] = cls_err.kind.value
                        download_step["error"] = _scrub_diagnostic_text(
                            str(exc) or type(exc).__name__, max_len=220, account_name=account_name
                        )
        finally:
            if adapter is not None and callable(getattr(adapter, "export_runtime_config", None)):
                try:
                    post_export_cfg = adapter.export_runtime_config()
                except Exception as exp_exc:
                    logger.debug("protocol diagnostic post export_runtime_config skipped: %s", exp_exc)
            for sess_obj, orig_send in patched_sessions:
                try:
                    sess_obj.send = orig_send
                except Exception as exc:
                    logger.debug("restore protocol diagnostic session.send skipped: %s", exc)
            if adapter is not None:
                for sess_obj in iter_adapter_sessions(adapter):
                    if callable(getattr(sess_obj, "close", None)):
                        try:
                            sess_obj.close()
                        except Exception as exc:
                            logger.debug("close protocol diagnostic session skipped: %s", exc)

    # 若诊断期间触发了 Token 旋转/持久化，精准失效全局适配器缓存以同步新凭据
    creds_rotated = post_export_cfg is not None and pre_export_cfg is not None and post_export_cfg != pre_export_cfg
    if not creds_rotated:
        try:
            with session_scope(auto_commit=False) as cdb:
                cur_acc = cdb.get(DriveAccount, aid)
                if cur_acc is not None and (cur_acc.config_json != config_json or cur_acc.cookie != cookie):
                    creds_rotated = True
        except Exception as chk_exc:
            logger.debug("protocol diagnostic credential change check skipped: %s", chk_exc)
    if creds_rotated:
        AdapterFactory.clear_cache(drive_type=drive_type, account_name=account_name or None)

    diagnosis = _build_diagnosis_summary(
        drive_type=drive_type,
        channel=channel,
        init_step=init_step,
        lsdir_step=lsdir_step,
        download_step=download_step,
    )
    result = {
        "schema_version": "protocol_diag.v1",
        "captured_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "account_id": aid,
        "drive_type": drive_type,
        "channel": channel,
        "profile": {
            "page_size_hint": int(getattr(profile, "page_size_hint", 0) or 0),
            "default_rps": float(getattr(profile, "default_rps", 0.0) or 0.0),
            "max_concurrency": int(getattr(profile, "max_concurrency", 1) or 1),
        },
        "active_overrides": {},
        "privacy_guarantee": "仅包含接口路径骨架、JSON 字段类型与白名单状态码，不包含 Cookie/Token/文件名/账号名/直链参数",
        "diagnosis": diagnosis,
        "steps": {
            "init": init_step,
            "ls_dir": lsdir_step,
            "download": download_step,
        },
        "http_traces": traces,
    }
    if actor_user_id is not None:
        try:
            from app.services import audit

            with session_scope() as adb:
                audit.write_audit_log(
                    adb,
                    actor_user_id=int(actor_user_id),
                    action="drive_account.protocol_diagnostic",
                    target_type="drive_account",
                    target_id=str(aid),
                    ip=ip,
                    user_agent=user_agent,
                    success=(diagnosis.get("status") == "ok"),
                    detail=f"drive={drive_type} channel={channel} status={diagnosis.get('status')} traces={len(traces)}",
                )
        except Exception as audit_exc:
            logger.debug("write protocol_diagnostic audit log skipped account_id=%s err=%s", aid, audit_exc)
    return result
