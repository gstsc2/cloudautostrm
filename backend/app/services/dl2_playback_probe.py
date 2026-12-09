"""Batch 3: 一键端到端 302 播放链路探针与自诊断规则引擎。

核心能力：
1. 支持三种输入：本地 `.strm` 相对路径、原始 `/dl2/`（或 `/dl/`）URL、或显式 `(drive, path)`；
2. 分阶段输出链路诊断：
   - Stage 1（输入/STRM/前缀/Token/HMAC 锚点校验）
   - Stage 2（lsdir 缓存与路由追踪，严格脱敏不泄露内部 account_name）
   - Stage 3（后台低优先级直链解析耗时与策略判定，绝不抢占前台实时播放）
   - Stage 4（安全上游探活：手动逐跳 allow_redirects=False + validate_outbound_url 防 SSRF，
             跨源剥离 Cookie/Authorization/Referer，自动兼容天翼 S3 / 夸克 / UC HEAD-403 回退 GET Range: bytes=0-1023，
             115 强制透传同 UA，绝不回显带凭据直链 URL 或 Cookie）
   - Stage 5（规则自诊断建议：夸克模式错配、115 UA/风控、锚点缺签/过期/缓存缺失、Emby 路径前缀失配）。
"""

from __future__ import annotations

import logging
from pathlib import Path
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import is_path_within, validate_outbound_url
from app.extensions.runtime.drive_op import PRIORITY_BACKGROUND, playback_probe_shield
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.services import dl2_redirect, dl2_reverse_proxy
from app.services.dl2_redirect_parts.primitives import (
    DL2_DRIVE_SPECS,
    DL2_SUPPORTED,
    Dl2Error,
    dl2_stats,
    is_streaming_direct_link,
    normalize_dl2_path,
    resolve_effective_quark_quality,
    should_force_quark_windowed_proxy,
    verify_dl2_anchor,
)
from app.services.dl2_redirect_parts.router import dl2_account_router
from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config
from app.services.edge_gateway import snapshot_edge_gateway_telemetry

logger = logging.getLogger(__name__)

_MAX_PROBE_REDIRECT_HOPS = 5
_PROBE_RANGE_BYTES = 1024
_DL_ROUTE_RE = re.compile(r"^/dl2?/([^/]+)/(.+)$", re.IGNORECASE)
_SECRET_KV_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(token|cookie|password|secret|authorization|access_token|refresh_token|sig|signature|auth_key|edge_ticket|ticket|sign|key|k|t|u|s)=[^&\s;]+"
)


def _scrub_text(raw: Any, *, limit: int = 220) -> str:
    from app.core.net_safety import mask_url_credentials

    text = mask_url_credentials(str(raw or "").strip())
    if not text:
        return ""
    return _SECRET_KV_RE.sub(r"\1=***", text)[:limit]


def _extract_host_safe(url: str) -> str:
    try:
        parsed = urlsplit(str(url or ""))
        return (parsed.hostname or "").strip().lower()
    except ValueError as exc:
        logger.debug("extract host safe failed url=%s err=%s", _scrub_text(url, limit=80), exc)
        return ""


def _read_strm_file_safe(strm_root_dir: str, rel_path: str) -> tuple[str, dict[str, Any]]:
    """严格基于 Path.resolve() + is_path_within() 读取 `.strm` 第一条有效 URL，拦截越界与符号链接逃逸。"""
    root_raw = str(strm_root_dir or "").strip()
    if not root_raw:
        raise ValueError("尚未配置 STRM 根目录（strm_root_dir）")
    root = Path(root_raw).resolve()
    clean_rel = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel or ".." in clean_rel.split("/"):
        raise ValueError("STRM 相对路径非法")
    candidate = root / clean_rel
    if candidate.is_symlink():
        raise ValueError("禁止探测符号链接 .strm 文件")
    resolved = candidate.resolve()
    if not is_path_within(resolved, root):
        raise ValueError("STRM 路径越界，已拒绝读取")
    if not resolved.is_file():
        raise FileNotFoundError(f"未找到本地 .strm 文件：{clean_rel}")
    if resolved.suffix.lower() != ".strm":
        raise ValueError("仅支持探测 .strm 文件")
    raw_text = resolved.read_text(encoding="utf-8", errors="replace")
    target_line = ""
    for line in raw_text.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            target_line = s
            break
    if not target_line:
        raise ValueError(".strm 文件内容为空")
    return target_line, {"strm_rel_path": clean_rel, "file_bytes": len(raw_text.encode("utf-8"))}


def _parse_dl_target_url(raw_url: str, *, dl302_cfg: dict[str, Any]) -> dict[str, Any]:
    parsed = urlsplit(str(raw_url or "").strip())
    path_str = parsed.path or ""
    m = _DL_ROUTE_RE.match(path_str)
    if not m:
        raise ValueError("无法识别为本站 /dl2/{drive}/{path} 或 /dl/{drive}/{path} 播放地址")
    drive_key = unquote(m.group(1)).strip().lower()
    rel_path = normalize_dl2_path(m.group(2))
    qs = parse_qs(parsed.query, keep_blank_values=False)

    def _first(name: str) -> str:
        vals = qs.get(name) or []
        return str(vals[0] or "").strip() if vals else ""

    token = _first("token")
    fid = _first("fid")
    pc = _first("pc")
    aid_raw = _first("aid")
    sz_raw = _first("sz")
    sig = _first("sig")
    q_param = _first("q")
    mode_param = _first("mode")

    expected_token = str(dl302_cfg.get("dl2_url_token") or "").strip()
    token_status = "not_required"
    if expected_token:
        token_status = "valid" if (token and secrets.compare_digest(token, expected_token)) else "mismatch"
    elif token:
        token_status = "extra_unused"

    has_anchor = any([fid, pc, aid_raw, sz_raw])
    anchor_status = "none"
    verified_anchor: dict[str, Any] = {}
    if has_anchor:
        aid_int = int(aid_raw) if aid_raw.isdigit() else None
        sz_int = int(sz_raw) if sz_raw.isdigit() else None
        if sig:
            v_fid, v_pc, v_aid, v_sz, v_ok = verify_dl2_anchor(
                drive_key=drive_key,
                clean_path=rel_path,
                fid=fid,
                pick_code=pc,
                account_id=aid_int,
                file_size=sz_int,
                sig=sig,
                url_token=expected_token,
            )
            if v_ok:
                anchor_status = "valid"
                verified_anchor = {
                    "fid": v_fid or "",
                    "pc": v_pc or "",
                    "account_id": v_aid,
                    "size": v_sz,
                }
            else:
                anchor_status = "unsigned_or_invalid"
        else:
            anchor_status = "unsigned_or_invalid"

    strm_prefix = str(dl302_cfg.get("strm_prefix_url") or "").strip().rstrip("/")
    prefix_match: bool | None = None
    if parsed.scheme and parsed.netloc and strm_prefix:
        url_origin = f"{parsed.scheme}://{parsed.netloc}".lower()
        prefix_parsed = urlsplit(strm_prefix)
        prefix_origin = f"{prefix_parsed.scheme}://{prefix_parsed.netloc}".lower() if prefix_parsed.netloc else ""
        if prefix_origin:
            prefix_match = url_origin == prefix_origin

    return {
        "drive": drive_key,
        "path": rel_path,
        "token_status": token_status,
        "anchor_status": anchor_status,
        "verified_anchor": verified_anchor,
        "query_quality": q_param,
        "query_mode": mode_param,
        "prefix_match": prefix_match,
        "url_host": (parsed.hostname or "").strip().lower(),
    }


def _safe_probe_upstream(
    url: str,
    *,
    headers: dict[str, str],
    drive_key: str,
    timeout: float = 10.0,
    proxy_url: str = "",
) -> dict[str, Any]:
    """手动逐跳 SSRF 校验 + 天翼/夸克/UC HEAD-403 自动降级 GET Range: bytes=0-1023 探活。"""
    t0 = time.monotonic()
    cur_url = str(url or "").strip()
    cur_headers = {k: v for k, v in (headers or {}).items() if k and v}
    eff_proxy = str(proxy_url or "").strip()
    req_proxies = {"http": eff_proxy, "https": eff_proxy} if eff_proxy else None
    initial_origin = ""
    try:
        p0 = urlsplit(cur_url)
        initial_origin = f"{p0.scheme.lower()}://{p0.netloc.lower()}"
    except ValueError:
        initial_origin = ""

    def _run_method(method: str, *, range_header: str | None = None) -> tuple[dict[str, Any], int]:
        hop_url = cur_url
        hop_headers = dict(cur_headers)
        if range_header:
            hop_headers["Range"] = range_header
        hops = 0
        last_host = _extract_host_safe(hop_url)
        while hops <= _MAX_PROBE_REDIRECT_HOPS:
            validate_outbound_url(hop_url, allow_private_networks=False, allow_loopback=False)
            p_cur = urlsplit(hop_url)
            cur_origin = f"{p_cur.scheme.lower()}://{p_cur.netloc.lower()}"
            req_hdrs = dict(hop_headers)
            if initial_origin and cur_origin != initial_origin:
                for sensitive in ("Cookie", "cookie", "Authorization", "authorization", "Referer", "referer"):
                    req_hdrs.pop(sensitive, None)
            last_host = (p_cur.hostname or "").strip().lower()
            req_kwargs: dict[str, Any] = {
                "headers": req_hdrs,
                "allow_redirects": False,
                "stream": (method == "GET"),
            }
            if req_proxies is not None:
                req_kwargs["proxies"] = req_proxies
            with requests.request(
                method,
                hop_url,
                timeout=(min(5.0, timeout), timeout),
                **req_kwargs,
            ) as resp:
                status = int(resp.status_code)
                if status in (301, 302, 303, 307, 308):
                    loc = str(resp.headers.get("Location") or "").strip()
                    if not loc:
                        return {"ok": False, "http_status": status, "upstream_host": last_host, "hops": hops, "error": "重定向缺少 Location"}, status
                    hop_url = urljoin(hop_url, loc)
                    hops += 1
                    continue

                bytes_read = 0
                if method == "GET" and status in (200, 206):
                    for chunk in resp.iter_content(chunk_size=1024):
                        if not chunk:
                            continue
                        bytes_read += len(chunk)
                        if bytes_read >= _PROBE_RANGE_BYTES:
                            break
                cl_raw = str(resp.headers.get("Content-Length") or "").strip()
                cr_raw = str(resp.headers.get("Content-Range") or "").strip()
                total_bytes: int | None = int(cl_raw) if cl_raw.isdigit() else None
                if cr_raw and "/" in cr_raw:
                    tail = cr_raw.rsplit("/", 1)[-1].strip()
                    if tail.isdigit():
                        total_bytes = int(tail)
                return {
                    "ok": 200 <= status < 300,
                    "http_status": status,
                    "upstream_host": last_host,
                    "hops": hops,
                    "content_type": str(resp.headers.get("Content-Type") or "").split(";")[0].strip(),
                    "accept_ranges": str(resp.headers.get("Accept-Ranges") or "").strip(),
                    "total_bytes": total_bytes,
                    "bytes_read": bytes_read,
                    "error": "" if 200 <= status < 300 else f"HTTP {status}",
                }, status
        return {
            "ok": False,
            "http_status": 502,
            "upstream_host": last_host,
            "hops": hops,
            "error": f"重定向跳数超过上限（{_MAX_PROBE_REDIRECT_HOPS}）",
        }, 502

    head_rejected_status: int | None = None
    try:
        # 天翼/夸克/UC 上游常见拒绝 HEAD（返回 403/405/502）；先试 HEAD，拒后自动回退 GET Range 0-1023
        probe_method = "head"
        res, status = _run_method("HEAD")
        if status in (403, 405, 501, 502) or (drive_key in ("189", "quark", "uc") and status >= 400):
            head_rejected_status = status
            probe_method = "range_fallback"
            res, _ = _run_method("GET", range_header=f"bytes=0-{_PROBE_RANGE_BYTES - 1}")
        res["probe_method"] = probe_method
        res["head_rejected_status"] = head_rejected_status
        res["latency_ms"] = round((time.monotonic() - t0) * 1000, 2)
        return res
    except ValueError as ssrf_exc:
        return {
            "ok": False,
            "probe_method": "blocked",
            "head_rejected_status": head_rejected_status,
            "http_status": None,
            "upstream_host": _extract_host_safe(cur_url),
            "hops": 0,
            "latency_ms": round((time.monotonic() - t0) * 1000, 2),
            "error": f"SSRF 策略拦截：{_scrub_text(ssrf_exc)}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "probe_method": "error",
            "head_rejected_status": head_rejected_status,
            "http_status": None,
            "upstream_host": _extract_host_safe(cur_url),
            "hops": 0,
            "latency_ms": round((time.monotonic() - t0) * 1000, 2),
            "error": _scrub_text(f"{type(exc).__name__}: {exc}"),
        }


def collect_playback_diagnostics_hints(
    db: Session,
    *,
    probe_result: dict[str, Any] | None = None,
    stats_snapshot: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """规则型播放与 302 自诊断引擎：覆盖夸克模式错配、115 UA/风控、锚点缺签/缓存缺失、Emby 前缀失配。"""
    hints: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    def _add(code: str, severity: str, title: str, detail: str, fix_route: str = "/settings?section=dl302", fix_label: str = "前往播放设置") -> None:
        if code in seen_codes:
            return
        seen_codes.add(code)
        hints.append(
            {
                "code": code,
                "severity": severity,  # "error" | "warn" | "info"
                "title": title,
                "detail": detail,
                "fix_route": fix_route,
                "fix_label": fix_label,
            }
        )

    dl302_cfg = load_dl302_config(get_or_create_dl302_setting(db))
    pb_opts = dl2_redirect.get_dl2_playback_options(db)
    stats = stats_snapshot if isinstance(stats_snapshot, dict) else dl2_stats.snapshot()

    # 1) 夸克配置组合静态 + 实探诊断
    q_api = str(pb_opts.get("quark_download_api") or "auto").strip().lower()
    q_transport = str(pb_opts.get("quark_intranet_transport") or "auto").strip().lower()
    q_play_mode = str(pb_opts.get("quark_play_mode") or "download").strip().lower()
    if q_api == "web" and q_transport == "redirect":
        _add(
            "QUARK_WEB_REDIRECT_MISMATCH",
            "warn",
            "夸克 Web 通道与强制 302 组合易触发客户端 403",
            "Web 直链强绑定 Cookie/Referer，外置播放器直连常报 403；建议将传输模式切回「自动（窗口反代）」或改用 TV 通道。",
            fix_route="/settings?section=dl302&sub=quark",
            fix_label="调整夸克策略",
        )
    if q_play_mode != "download" or q_api == "tv":
        quark_accs = (
            db.execute(select(DriveAccount).where(DriveAccount.drive_type == "quark", DriveAccount.enabled.is_(True)))
            .scalars()
            .all()
        )
        has_tv_cred = any(
            ("refresh_token" in str(a.config_json or "") or "tv_" in str(a.config_json or ""))
            for a in quark_accs
        )
        if quark_accs and not has_tv_cred:
            _add(
                "QUARK_TV_CREDENTIAL_MISSING",
                "warn",
                "夸克已启用转码/TV 优先，但启用账号缺少 TV 凭据",
                "未绑定夸克 TV 扫码凭据时无法获取免 Cookie 原画/转码流，请前往网盘账号补充 TV 扫码或切回默认下载模式。",
                fix_route="/drives",
                fix_label="补充夸克 TV 授权",
            )

    # 2) STRM 前缀与 Emby 路径前缀核查
    strm_prefix = str(dl302_cfg.get("strm_prefix_url") or "").strip()
    if strm_prefix:
        p_host = _extract_host_safe(strm_prefix)
        if p_host in ("127.0.0.1", "localhost", "::1"):
            _add(
                "STRM_PREFIX_LOOPBACK",
                "warn",
                "STRM 播放前缀仍指向本机回环地址",
                f"当前 StrmPrefixURL={strm_prefix} 仅本机可达，局域网/外网电视与手机客户端无法访问，请改为 NAS 局域网 IP 或公网域名。",
                fix_route="/drives/strm?sub=config",
                fix_label="修正 STRM 前缀",
            )

    strm_root = str(dl302_cfg.get("strm_root_dir") or "").strip()
    targets = db.execute(select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))).scalars().all()
    for tgt in targets:
        pp = str(getattr(tgt, "path_prefix", "") or "").strip()
        if strm_root and pp and not pp.startswith("/"):
            _add(
                "MEDIA_TARGET_PREFIX_RELATIVE",
                "warn",
                f"媒体库「{tgt.name}」路径前缀未使用绝对路径",
                "建议将 Emby/Jellyfin 媒体库映射前缀设为绝对 POSIX 路径（如 /strm），避免局部刷库双前缀失配。",
                fix_route="/settings?section=media_library",
                fix_label="检查媒体库映射",
            )

    # 3) 运行时 115/认证告警与探针屏蔽提示
    auth_alerts = int(stats.get("auth_alerts_sent") or 0)
    if auth_alerts > 0:
        _add(
            "DL2_AUTH_ALERTS_TRIGGERED",
            "error",
            f"近期已触发 {auth_alerts} 次网盘直链 401/403 鉴权告警",
            "请前往「网盘账号」重新探测或扫码更新 Cookie/Token，防止 302 播放持续失败。",
            fix_route="/drives",
            fix_label="检查网盘凭据",
        )
    probe_shield_snap = stats.get("probe_shield") if isinstance(stats.get("probe_shield"), dict) else playback_probe_shield.stats()
    throttled_probe_count = int(
        probe_shield_snap.get("throttled_probe_requests")
        or probe_shield_snap.get("throttled_total")
        or 0
    )
    if throttled_probe_count > 0:
        _add(
            "PROBE_SHIELD_ACTIVE",
            "info",
            "Emby 扫库防抖护盾已生效拦截",
            f"累计平滑延后 {throttled_probe_count} 次批量扫库探测，优先保障了实时观影请求免受 115 风控。",
            fix_route="/logs?tab=playback",
            fix_label="查看播放统计",
        )

    # 4) 针对单次探针实测结果的精准诊断
    if isinstance(probe_result, dict):
        stage1 = probe_result.get("stage1_input") or {}
        stage3 = probe_result.get("stage3_resolve") or {}
        stage4 = probe_result.get("stage4_upstream") or {}
        drive_k = str(stage1.get("drive") or probe_result.get("drive") or "").lower()

        if stage1.get("token_status") == "mismatch":
            _add(
                "PROBE_TOKEN_MISMATCH",
                "error",
                ".strm 中的 ?token= 与当前防盗链密钥不一致",
                "修改过播放防盗链密钥后需重新生成 STRM 或恢复原密钥，否则客户端会被 403 拒绝。",
                fix_route="/drives/strm",
                fix_label="重新同步 STRM",
            )
        if stage1.get("anchor_status") == "unsigned_or_invalid":
            _add(
                "PROBE_ANCHOR_UNSIGNED",
                "warn",
                ".strm 加速锚点缺少有效 HMAC 签名，已自动降级查表",
                "v2.50.0 起未签名或签名失配的 ?fid= 锚点会安全回退目录缓存查表；重新生成一次增量 STRM 即可恢复 O(1) 免查表秒播。",
                fix_route="/drives/strm",
                fix_label="刷新 STRM 签名",
            )
        if stage1.get("prefix_match") is False:
            _add(
                "PROBE_PREFIX_MISMATCH",
                "warn",
                "该 .strm 的 URL 域名与当前 StrmPrefixURL 不一致",
                "若近期更换过访问端口或域名，建议执行 STRM 增量同步或开启 302 反向代理自动重写 PlaybackInfo。",
                fix_route="/drives/strm?sub=config",
                fix_label="核对 STRM 前缀",
            )
        err_code = str(stage3.get("error_code") or "")
        if err_code == "DL2_PATH_NOT_FOUND":
            _add(
                "PROBE_PATH_NOT_FOUND",
                "error",
                "目录缓存中未找到目标文件（404）",
                "该片可能已在网盘重命名/移动或尚未扫入 lsdir 缓存；请刷新对应账号目录缓存或执行三方对账清理孤儿 STRM。",
                fix_route="/drives",
                fix_label="刷新目录缓存",
            )
        if stage4.get("head_rejected_status") in (403, 405, 501, 502) and stage4.get("ok"):
            _add(
                "PROBE_HEAD_FALLBACK_INFO",
                "info",
                f"上游 CDN 拒绝 HEAD（HTTP {stage4.get('head_rejected_status')}），但 Range 拉流正常",
                "这是天翼 S3 预签名或夸克/UC CDN 的已知特性，本站 `/dl2/` 已内置 HEAD 自动回退保护，不影响正常播放。",
                fix_route="/settings?section=dl302",
                fix_label="查看 302 策略",
            )
        if drive_k == "115" and stage4 and not stage4.get("ok") and stage4.get("http_status") in (403, 401):
            _add(
                "PROBE_115_UA_OR_COOKIE",
                "error",
                "115 上游 CDN 返回 403/401（UA/出口 IP 强绑定或 Cookie 失效）",
                "115 直链强绑定获取时的 User-Agent 与出口 IP；请核对播放器与解析端 UA 一致、115 登录态有效，并排查 NAS 与播放器之间是否存在 IPv4/IPv6 双栈出口不一致（例如服务端走 IPv4 取链而播放器走 IPv6 直连 CDN，或开启了旁路由/代理分流导致 IP 漂移引发 403）。",
                fix_route="/drives",
                fix_label="检查 115 账号",
            )
        if drive_k in ("quark", "uc") and stage4 and not stage4.get("ok") and stage4.get("http_status") in (403, 401):
            _add(
                "PROBE_QUARK_IPV4_IPV6_OR_HEADER_403",
                "error",
                f"{drive_k.upper()} 上游 CDN 返回 403/401（双栈出口不一致或 Cookie/Referer 校验）",
                "夸克/UC CDN 除校验 Cookie/Referer 外，对出口 IP 变化同样敏感；请优先走「自动（窗口反代）」模式，并排查服务端与播放器是否存在 IPv4/IPv6 双栈出口不一致（服务端 IPv4 取链、客户端 IPv6 拉流）或代理分流导致的 403。",
                fix_route="/settings?section=dl302",
                fix_label="检查 302 与双栈策略",
            )

    return hints


def probe_playback_chain(
    db: Session | None,
    *,
    strm_rel_path: str | None = None,
    url: str | None = None,
    drive: str | None = None,
    path: str | None = None,
    user_agent: str = "cloudautostrm-probe/1.0",
    client_ip: str = "",
    quality: str = "",
    mode: str = "",
    nocache: bool = True,
    probe_upstream: bool = True,
    session_bind: Any = None,
) -> dict[str, Any]:
    """执行完整 302 播放链端到端探针（零 Cookie/内部账号名泄露，后台低优先级执行，M-10 解耦 DB 与网络 I/O）。"""
    from app.db.session import engine as _default_engine, session_scope
    from app.services.dl2_redirect_parts.pool_cache import build_account_play_meta

    t_total = time.monotonic()

    def _run_short_db(fn: Any) -> Any:
        if db is not None:
            return fn(db)
        if session_bind is not None:
            with Session(session_bind) as tmp_db:
                return fn(tmp_db)
        with session_scope(auto_commit=False) as tmp_db:
            return fn(tmp_db)

    dl302_cfg, pb_opts = _run_short_db(
        lambda s: (
            load_dl302_config(get_or_create_dl302_setting(s)),
            dl2_redirect.get_dl2_playback_options(s),
        )
    )

    stage1: dict[str, Any] = {
        "input_kind": "explicit",
        "drive": "",
        "path": "",
        "token_status": "not_applicable",
        "anchor_status": "none",
        "prefix_match": None,
    }
    verified_anchor: dict[str, Any] = {}
    eff_quality = str(quality or "").strip()
    eff_mode = str(mode or "").strip().lower()

    try:
        if str(strm_rel_path or "").strip():
            stage1["input_kind"] = "strm_file"
            raw_target_url, file_meta = _read_strm_file_safe(str(dl302_cfg.get("strm_root_dir") or ""), str(strm_rel_path))
            stage1.update(file_meta)
            parsed_info = _parse_dl_target_url(raw_target_url, dl302_cfg=dl302_cfg)
            stage1.update({k: v for k, v in parsed_info.items() if k != "verified_anchor"})
            verified_anchor = parsed_info["verified_anchor"]
            if not eff_quality and parsed_info.get("query_quality"):
                eff_quality = str(parsed_info["query_quality"])
            if not eff_mode and parsed_info.get("query_mode"):
                eff_mode = str(parsed_info["query_mode"]).lower()
        elif str(url or "").strip():
            stage1["input_kind"] = "url"
            parsed_info = _parse_dl_target_url(str(url), dl302_cfg=dl302_cfg)
            stage1.update({k: v for k, v in parsed_info.items() if k != "verified_anchor"})
            verified_anchor = parsed_info["verified_anchor"]
            if not eff_quality and parsed_info.get("query_quality"):
                eff_quality = str(parsed_info["query_quality"])
            if not eff_mode and parsed_info.get("query_mode"):
                eff_mode = str(parsed_info["query_mode"]).lower()
        else:
            d_key = str(drive or "").strip().lower()
            p_clean = normalize_dl2_path(str(path or ""))
            if not d_key or not p_clean:
                raise ValueError("请提供 strm_rel_path、url 或 (drive, path)")
            stage1["drive"] = d_key
            stage1["path"] = p_clean
    except Exception as exc:
        result = {
            "ok": False,
            "elapsed_ms": round((time.monotonic() - t_total) * 1000, 2),
            "stage1_input": {**stage1, "ok": False, "error": _scrub_text(exc)},
            "stage2_lookup": {"skipped": True},
            "stage3_resolve": {"skipped": True},
            "stage4_upstream": {"skipped": True},
        }
        result["hints"] = _run_short_db(lambda s: collect_playback_diagnostics_hints(s, probe_result=result))
        return result

    stage1["ok"] = True
    drive_key = str(stage1["drive"])
    clean_path = str(stage1["path"])
    spec = DL2_DRIVE_SPECS.get(drive_key)

    # Stage 2: lsdir 缓存与路由前置检查（绝不暴露内部 account_name）
    stage2: dict[str, Any] = {
        "drive_supported": bool(drive_key in DL2_SUPPORTED or drive_key in ("cas", "auto")),
        "default_mode": spec.mode if spec is not None else ("cas" if drive_key == "cas" else "auto"),
        "ua_bound": bool(spec.ua_bound) if spec is not None else False,
        "used_signed_anchor": bool(verified_anchor.get("fid") or verified_anchor.get("pc")),
    }

    # Stage 3: 后台低优先级直链解析（当 db is None 时走短会话工厂，零持连接执行网络 I/O）
    stage3: dict[str, Any] = {"ok": False}
    stage4: dict[str, Any] = {"skipped": not probe_upstream}
    resolved_link = None

    if drive_key == "quark" and not eff_quality:
        eff_quality = resolve_effective_quark_quality(drive_key, pb_opts, client_ip=client_ip)

    try:
        resolve_kwargs = dict(
            user_agent=user_agent,
            nocache=bool(nocache),
            is_head=False,
            hint_fid=str(verified_anchor.get("fid") or "") or None,
            hint_pick_code=str(verified_anchor.get("pc") or "") or None,
            hint_account_id=verified_anchor.get("account_id"),
            hint_size=int(verified_anchor.get("size") or 0),
            hint_trusted=bool(verified_anchor),
            quality=eff_quality,
            already_decoded=True,
            priority_override=PRIORITY_BACKGROUND,
        )
        if db is not None:
            link, cache_state, resolve_ms, hop_ms = dl2_redirect.resolve_for_redirect(
                db,
                drive_key,
                clean_path,
                **resolve_kwargs,
            )
        else:
            link, cache_state, resolve_ms, hop_ms = dl2_redirect.resolve_for_redirect_in_fresh_session(
                session_bind or _default_engine,
                drive_key,
                clean_path,
                **resolve_kwargs,
            )
        resolved_link = link
        eff_transport = link.mode
        transport_reason = "drive_default"
        if drive_key == "quark" or "quark.cn" in _extract_host_safe(link.url):
            force_px, reason = should_force_quark_windowed_proxy(
                "bytes=0-1023",
                is_head=False,
                transport_mode=str(pb_opts.get("quark_intranet_transport") or "auto"),
                is_m3u8=is_streaming_direct_link(link),
            )
            eff_transport = "proxy" if (force_px or eff_mode == "proxy") else ("redirect" if link.mode == "redirect" else "proxy")
            transport_reason = reason
        elif eff_mode in ("302", "redirect"):
            eff_transport = "redirect"
            transport_reason = "query_override"
        elif eff_mode == "proxy":
            eff_transport = "proxy"
            transport_reason = "query_override"

        stage3 = {
            "ok": True,
            "mode": link.mode,
            "effective_transport": eff_transport,
            "transport_reason": transport_reason,
            "cache_state": cache_state,
            "resolve_ms": round(float(resolve_ms), 2),
            "hop_ms": round(float(hop_ms), 2),
            # M-14: DirectLink.expires_at 为 Unix epoch（time.time()），修复此前混减 time.monotonic() 导致天文数字
            "expires_in": max(0, int(link.expires_at - time.time())),
            "api_source": str(getattr(link, "api_source", "") or ""),
            "quality": str(getattr(link, "quality", "") or ""),
            "upstream_host": _extract_host_safe(link.url),
            "headers_required": bool(link.upstream_headers),
            "account_id": int(link.account_id) if link.account_id else None,
            "size": int(link.size) if link.size else None,
        }
    except Dl2Error as dl_err:
        stage3 = {
            "ok": False,
            "error_code": dl_err.code,
            "http_status": dl_err.http_status,
            "error": _scrub_text(dl_err.message),
        }
    except Exception as exc:
        stage3 = {
            "ok": False,
            "error_code": "DL2_PROBE_ERROR",
            "http_status": 502,
            "error": _scrub_text(f"{type(exc).__name__}: {exc}"),
        }

    # Stage 4: 安全上游探活（完全脱离 DB 连接，并自动尊重命中的单账号出口代理）
    if probe_upstream and resolved_link is not None:
        up_hdrs = {k: v for k, v in (resolved_link.upstream_headers or ()) if k and v}
        if user_agent and not any(k.lower() == "user-agent" for k in up_hdrs):
            up_hdrs["User-Agent"] = user_agent
        acc_proxy_url = ""
        if int(getattr(resolved_link, "account_id", 0) or 0) > 0:
            try:
                acc_id = int(resolved_link.account_id)
                acc_row = _run_short_db(lambda s: s.get(DriveAccount, acc_id))
                if acc_row is not None:
                    acc_proxy_url = build_account_play_meta(acc_row).proxy_url
            except Exception as px_exc:
                logger.debug("probe account proxy lookup skipped: %s", px_exc)
        stage4 = _safe_probe_upstream(
            resolved_link.url,
            headers=up_hdrs,
            drive_key=drive_key,
            proxy_url=acc_proxy_url,
        )

    overall_ok = bool(stage1.get("ok") and stage3.get("ok") and (not probe_upstream or stage4.get("ok")))
    result = {
        "ok": overall_ok,
        "drive": drive_key,
        "path": clean_path,
        "elapsed_ms": round((time.monotonic() - t_total) * 1000, 2),
        "stage1_input": stage1,
        "stage2_lookup": stage2,
        "stage3_resolve": stage3,
        "stage4_upstream": stage4,
    }
    result["hints"] = _run_short_db(lambda s: collect_playback_diagnostics_hints(s, probe_result=result))
    return result


def build_internal_playback_stats_snapshot() -> dict[str, Any]:
    """构造进程内实时播放与 302 汇总快照（供控制面 :8000 /api/diagnostics/status 与 /api/playback/stream-cache-stats 回环聚合）。"""
    from app.services import playback_accel
    from app.services.playback_sync import get_app_role

    snap = dl2_stats.snapshot()
    snap["router"] = dl2_account_router.snapshot()
    snap["probe_shield"] = playback_probe_shield.stats()
    snap["reverse_proxy"] = dl2_reverse_proxy.get_reverse_proxy_status()
    snap["reverse_proxy_metrics"] = dl2_reverse_proxy.snapshot_reverse_proxy_metrics()
    snap["head_cache"] = playback_accel.get_cache_stats()
    snap["edge_gateway"] = snapshot_edge_gateway_telemetry()
    snap["app_role"] = get_app_role()
    return snap
