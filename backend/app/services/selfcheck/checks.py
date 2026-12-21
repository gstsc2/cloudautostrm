"""T5: 四组全量只读自检项（静态 / 接口冒烟 / 数据一致性 / 资源与数据库完整性）。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.operation_log import OperationLog
from app.models.playback_record import PlaybackRecord
from app.models.task import Task

logger = logging.getLogger(__name__)

_BACKEND_DIR = Path(__file__).resolve().parents[3]

_SMOKE_ROUTER_PROVIDER: Callable[[], Any] | None = None


def register_smoke_router_provider(provider: Callable[[], Any]) -> None:
    """由路由层 / 应用入口注册 api_router 提供器，消除服务层反向导入 app.api.*。"""
    global _SMOKE_ROUTER_PROVIDER
    _SMOKE_ROUTER_PROVIDER = provider

_SKIP_SMOKE_PREFIXES = (
    "/api/selfcheck/",
    "/api/metrics/prometheus",
    "/api/media/proxy",
    "/api/dl302/reconcile/export",
    "/api/backup/",
    "/api/diagnostics/bundle",
)


def _make_result(
    *,
    group: str,
    name: str,
    title: str,
    status: str,
    duration_ms: int,
    message: str,
    evidence: Any = None,
    recommendation: str | None = None,
    priority: int = 3,
) -> dict[str, Any]:
    return {
        "group": group,
        "name": name,
        "title": title,
        "status": status,  # pass | warn | fail | skip
        "duration_ms": max(0, int(duration_ms)),
        "message": message,
        "evidence": evidence,
        "recommendation": recommendation,
        "priority": priority,
    }


def _run_subprocess_check(
    *,
    group: str,
    name: str,
    title: str,
    cmd: list[str],
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(_BACKEND_DIR),
            capture_output=True,
            text=True,
            timeout=max(5.0, min(120.0, float(timeout_s))),
            check=False,
        )
        dur = int((time.monotonic() - t0) * 1000)
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        combined = "\n".join(x for x in (out, err) if x)[:1500]
        if proc.returncode == 0:
            return _make_result(
                group=group,
                name=name,
                title=title,
                status="pass",
                duration_ms=dur,
                message="检查通过",
                evidence={"returncode": 0, "output": combined},
            )
        return _make_result(
            group=group,
            name=name,
            title=title,
            status="fail",
            duration_ms=dur,
            message="检查未通过，请查看诊断报告",
            evidence={"returncode": proc.returncode, "output": combined},
            recommendation=f"修复 {title} 报告的违规项后重新验证",
            priority=2,
        )
    except subprocess.TimeoutExpired:
        dur = int((time.monotonic() - t0) * 1000)
        return _make_result(
            group=group,
            name=name,
            title=title,
            status="warn",
            duration_ms=dur,
            message=f"检查耗时超过 {timeout_s:g} 秒",
            evidence={"timeout_s": timeout_s},
            recommendation=f"检查 {title} 脚本执行环境或手动在容器内运行",
            priority=2,
        )
    except Exception as exc:
        dur = int((time.monotonic() - t0) * 1000)
        return _make_result(
            group=group,
            name=name,
            title=title,
            status="warn",
            duration_ms=dur,
            message=f"无法执行静态检查：{exc}",
            evidence={"error": str(exc)},
            priority=3,
        )


def check_static_f823(remaining_s: float = 60.0) -> dict[str, Any]:
    script = _BACKEND_DIR / "scripts" / "check_static_f823.py"
    if not script.exists():
        return _make_result(
            group="static",
            name="static.f823",
            title="程序运行检查",
            status="skip",
            duration_ms=0,
            message="缺少程序检查文件",
        )
    return _run_subprocess_check(
        group="static",
        name="static.f823",
        title="程序运行检查",
        cmd=[sys.executable, str(script), "--f823-only", str(_BACKEND_DIR / "app")],
        timeout_s=min(60.0, max(5.0, remaining_s)),
    )


def check_static_swallow(remaining_s: float = 60.0) -> dict[str, Any]:
    script = _BACKEND_DIR / "scripts" / "check_swallow.py"
    baseline = _BACKEND_DIR / "scripts" / "swallow_baseline.json"
    if not script.exists() or not baseline.exists():
        return _make_result(
            group="static",
            name="static.swallow",
            title="异常处理检查",
            status="skip",
            duration_ms=0,
            message="缺少异常检查文件",
        )
    return _run_subprocess_check(
        group="static",
        name="static.swallow",
        title="异常处理检查",
        cmd=[sys.executable, str(script), "--baseline", str(baseline)],
        timeout_s=min(60.0, max(5.0, remaining_s)),
    )


_PATH_PARAM_RE = re.compile(r"\{([^}]+)\}")


def _substitute_bogus_path(path: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        name = match.group(1).split(":", 1)[0].lower()
        if any(tok in name for tok in ("id", "num", "index", "seq", "year", "season", "episode")):
            return "999999"
        return "bogus-selfcheck-id"

    return _PATH_PARAM_RE.sub(_repl, path)


def _is_db_busy_response(resp: Any) -> bool:
    """R2-155：判断响应是否为「并发长任务持写锁」导致的 503 DB_BUSY（瞬时，可重试）。

    只有「503 + 响应体里带 DB_BUSY」才算；其它 5xx（含 502/500）一律仍算缺陷。
    """
    if str(getattr(resp, "status_code", "")) != "503":
        return False
    body = getattr(resp, "text", "") or ""
    return "DB_BUSY" in body


def check_api_openapi_smoke(db: Session, *, remaining_s: float = 45.0) -> dict[str, Any]:
    """只读遍历 OpenAPI 全部 GET 路由（代入 bogus id 反例），校验 0 个 5xx 异常。"""
    t0 = time.monotonic()
    try:
        from types import SimpleNamespace
        from fastapi.testclient import TestClient

        from app.core.deps import CurrentUser, get_current_user
        from app.core.permission_seed import PERMISSIONS_SEED
        from app.db.session import get_db
        from app.main import app as fastapi_app

        schema = fastapi_app.openapi()
        all_paths = schema.get("paths") or {}
        get_paths = [p for p, ops in all_paths.items() if isinstance(ops, dict) and "get" in ops]
        budget_deadline = time.monotonic() + max(5.0, min(45.0, float(remaining_s)))

        all_perms = {code for code, _desc in PERMISSIONS_SEED}
        fake_user = CurrentUser(
            user=SimpleNamespace(id=1, username="selfcheck", email="selfcheck@local", is_active=True),
            roles=["admin"],
            permissions=all_perms,
        )

        # 使用独立的路由拷贝或临时覆盖避免污染并发真实请求
        from fastapi import FastAPI
        from fastapi.exceptions import RequestValidationError
        from app.core.errors import ApiError
        from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler

        api_router_obj = _SMOKE_ROUTER_PROVIDER() if _SMOKE_ROUTER_PROVIDER is not None else None
        if api_router_obj is None:
            return _make_result(
                group="api",
                name="api.openapi_get_smoke",
                title="服务可用性检查",
                status="skip",
                duration_ms=int((time.monotonic() - t0) * 1000),
                message="无法获取检查清单，已跳过服务检查",
                evidence={"tested": 0, "skipped": len(get_paths), "reason": "router_provider_unregistered"},
            )

        smoke_app = FastAPI()
        smoke_app.add_exception_handler(ApiError, api_error_handler)
        smoke_app.add_exception_handler(RequestValidationError, validation_error_handler)
        smoke_app.add_exception_handler(Exception, http_error_handler)
        smoke_app.include_router(api_router_obj, prefix="/api")

        def _override_db():
            yield db

        def _override_user():
            return fake_user

        smoke_app.dependency_overrides[get_db] = _override_db
        smoke_app.dependency_overrides[get_current_user] = _override_user

        tested = 0
        skipped = 0
        server_errors: list[dict[str, Any]] = []
        status_buckets: dict[str, int] = {}
        db_busy = 0
        db_busy_recovered = 0
        timed_out = False

        with TestClient(smoke_app, raise_server_exceptions=False) as client:
            for raw_path in get_paths:
                if time.monotonic() >= budget_deadline:
                    timed_out = True
                    break
                if any(raw_path.startswith(pfx) for pfx in _SKIP_SMOKE_PREFIXES):
                    skipped += 1
                    continue
                if "/download" in raw_path or "/stream" in raw_path or "/qrcode" in raw_path:
                    skipped += 1
                    continue
                concrete = _substitute_bogus_path(raw_path)
                try:
                    resp = client.get(concrete)
                    code = int(resp.status_code)
                    bucket = f"{code // 100}xx"
                    status_buckets[bucket] = status_buckets.get(bucket, 0) + 1
                    tested += 1
                    if code >= 500 and _is_db_busy_response(resp):
                        # R2-155：并发长任务持写锁 → 503 DB_BUSY，属瞬时状态，不算缺陷；
                        # 稍等重试一次，重试仍非 DB_BUSY 的 5xx 才计入失败。
                        db_busy += 1
                        try:
                            time.sleep(1.0)
                            retry_resp = client.get(concrete)
                            retry_code = int(retry_resp.status_code)
                        except Exception:
                            retry_resp, retry_code = None, code
                        if retry_code < 500:
                            db_busy_recovered += 1
                        elif retry_resp is not None and _is_db_busy_response(retry_resp):
                            pass
                        else:
                            server_errors.append(
                                {
                                    "path": raw_path,
                                    "concrete": concrete,
                                    "status_code": retry_code,
                                    "body": (retry_resp.text or "")[:200] if retry_resp is not None else "",
                                    "note": "首次 503 DB_BUSY，重试后仍 5xx",
                                }
                            )
                    elif code >= 500:
                        server_errors.append(
                            {
                                "path": raw_path,
                                "concrete": concrete,
                                "status_code": code,
                                "body": (resp.text or "")[:200],
                            }
                        )
                except Exception as exc:
                    tested += 1
                    server_errors.append({"path": raw_path, "concrete": concrete, "error": str(exc)[:200]})

        dur = int((time.monotonic() - t0) * 1000)
        evidence = {
            "openapi_total_paths": len(all_paths),
            "get_paths": len(get_paths),
            "tested": tested,
            "skipped": skipped,
            "timed_out": timed_out,
            "status_buckets": status_buckets,
            "server_errors": server_errors[:20],
            "errors_5xx": server_errors[:20],
            "db_busy_503": db_busy,
            "db_busy_recovered": db_busy_recovered,
        }
        if server_errors:
            return _make_result(
                group="api",
                name="api.openapi_get_smoke",
                title=f"服务可用性检查（{len(all_paths)} 路径）",
                status="fail",
                duration_ms=dur,
                message=f"已检查 {tested}/{len(get_paths)} 项服务，发现 {len(server_errors)} 项服务异常",
                evidence=evidence,
                recommendation="请先查看异常服务的运行日志",
                priority=1,
            )
        status_val = "warn" if timed_out else "pass"
        busy_note = (
            f"；其中 {db_busy} 项检查遇到数据库繁忙，重试后恢复了 {db_busy_recovered} 项"
            if db_busy
            else ""
        )
        msg = f"已检查 {tested} 项服务，未发现服务端错误{busy_note}"
        if timed_out:
            msg += "，达到时限后已停止检查"
        return _make_result(
            group="api",
            name="api.openapi_get_smoke",
            title=f"服务可用性检查（{len(all_paths)} 路径）",
            status=status_val,
            duration_ms=dur,
            message=msg,
            evidence=evidence,
        )
    except Exception as exc:
        dur = int((time.monotonic() - t0) * 1000)
        return _make_result(
            group="api",
            name="api.openapi_get_smoke",
            title="服务可用性检查",
            status="warn",
            duration_ms=dur,
            message="服务检查未完成，请查看诊断报告",
            evidence={"error": str(exc)},
            priority=2,
        )


def check_data_webdav(db: Session) -> dict[str, Any]:
    from app.services import core_client

    started = time.monotonic()
    result = core_client.webdav_self_test(db) if core_client.get_core_mode() != "absent" else {
        "ok": False, "status": "unavailable", "reason": "WebDAV engine unavailable"}
    disabled = result.get("status") == "disabled"
    status = "skip" if disabled else ("pass" if result.get("ok") is True else "fail")
    msg = {"skip": "未启用", "pass": "文件访问正常", "fail": "文件访问异常，请检查服务设置"}[status]
    return _make_result(group="data", name="data.webdav", title="WebDAV", status=status,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        message=msg, evidence=result)


def check_data_accounts(db: Session) -> dict[str, Any]:
    """检查已启用网盘账号状态、Cookie 凭据完整性与近期探测失败数。"""
    t0 = time.monotonic()
    from app.services.drive_accounts import list_drive_accounts, resolve_drive_account_config

    rows = list_drive_accounts(db)
    enabled_rows = [r for r in rows if bool(getattr(r, "enabled", False))]
    bad_accounts: list[dict[str, Any]] = []
    warn_accounts: list[dict[str, Any]] = []

    for acc in enabled_rows:
        cfg = resolve_drive_account_config(acc)
        cookie_val = str(cfg.get("cookie") or getattr(acc, "cookie", "") or "").strip()
        token_val = str(
            cfg.get("refresh_token")
            or cfg.get("refreshToken")
            or cfg.get("access_token")
            or cfg.get("token")
            or ""
        ).strip()
        rstatus = str(getattr(acc, "runtime_status", "") or "").strip().lower()
        fail_cnt = int(getattr(acc, "probe_fail_count", 0) or 0)
        last_err = str(getattr(acc, "last_error", "") or "").strip()
        issues: list[str] = []
        if not cookie_val and not token_val:
            issues.append("缺少 Cookie/Token 凭据")
        if rstatus in {"error", "invalid", "expired", "inactive"}:
            issues.append(f"运行态={rstatus}")
        if fail_cnt >= 2:
            issues.append(f"连续探测失败 {fail_cnt} 次")
        if last_err and any(k in last_err.lower() for k in ("401", "403", "cookie", "expired", "invalid", "失效", "过期")):
            issues.append(f"最近错误={last_err[:80]}")

        if issues:
            bad_accounts.append(
                {
                    "id": int(acc.id),
                    "name": acc.name,
                    "drive_type": acc.drive_type,
                    "runtime_status": rstatus or "unknown",
                    "probe_fail_count": fail_cnt,
                    "issues": issues,
                }
            )
        elif fail_cnt == 1 or (last_err and rstatus != "active"):
            warn_accounts.append(
                {
                    "id": int(acc.id),
                    "name": acc.name,
                    "drive_type": acc.drive_type,
                    "last_error": last_err[:120],
                }
            )

    dur = int((time.monotonic() - t0) * 1000)
    if bad_accounts:
        names = "、".join(a["name"] for a in bad_accounts)
        return _make_result(
            group="data",
            name="data.accounts_health",
            title="网盘账号凭据与状态检查",
            status="fail",
            duration_ms=dur,
            message=f"发现 {len(bad_accounts)} 个异常账号：{names}",
            evidence={"total": len(rows), "enabled": len(enabled_rows), "failed": bad_accounts, "warned": warn_accounts},
            recommendation=f"立即前往「网盘账号」重新扫码或更新异常账号凭据：{names}",
            priority=1,
        )
    if warn_accounts:
        names = "、".join(a["name"] for a in warn_accounts)
        return _make_result(
            group="data",
            name="data.accounts_health",
            title="网盘账号凭据与状态检查",
            status="warn",
            duration_ms=dur,
            message=f"{len(enabled_rows)} 个启用账号中 {len(warn_accounts)} 个存在告警：{names}",
            evidence={"total": len(rows), "enabled": len(enabled_rows), "warned": warn_accounts},
            recommendation=f"建议探测确认账号状态：{names}",
            priority=2,
        )
    return _make_result(
        group="data",
        name="data.accounts_health",
        title="网盘账号凭据与状态检查",
        status="pass",
        duration_ms=dur,
        message=f"共 {len(rows)} 个账号（启用 {len(enabled_rows)} 个），凭据与运行态均正常",
        evidence={"total": len(rows), "enabled": len(enabled_rows)},
    )


def check_data_strm(db: Session | None) -> dict[str, Any]:
    t0 = time.monotonic()
    from app.db.session import SessionLocal
    from app.services.dl302_strm import get_dl302_strm_summary, load_effective_strm_config
    from app.services.dl302_strm_parts.audit import audit_strm_prefixes_cached

    # P1-R5 (M-16): 先读纯值配置/摘要并释放 DB 连接，磁盘前缀审计期间 0 占用连接池
    if db is not None:
        summary = get_dl302_strm_summary(db)
        strm_cfg = load_effective_strm_config(db)
        try:
            db.close()
        except Exception as close_exc:
            logger.debug("check_data_strm release db session skipped: %s", close_exc)
    else:
        with SessionLocal() as short_db:
            summary = get_dl302_strm_summary(short_db)
            strm_cfg = load_effective_strm_config(short_db)
    # M-16: 走带 Single-Flight 缓存与 5000 文件/5s 预算的前缀审计，并显式透传 truncated 状态防抽样伪绿
    prefix_audit = audit_strm_prefixes_cached(config=strm_cfg, max_files=5000, max_seconds=5.0)
    dur = int((time.monotonic() - t0) * 1000)
    total = int(prefix_audit.get("total_files") or summary.get("generated_file_count") or 0)
    invalid = int(prefix_audit.get("invalid_files") or 0)
    mismatch = bool(prefix_audit.get("mismatch"))
    truncated = bool(prefix_audit.get("truncated"))
    valid = max(0, total - invalid)
    evidence = {
        "total_files": total,
        "manifest_total_files": int(summary.get("generated_file_count") or 0),
        "valid_files": valid,
        "invalid_files": invalid,
        "configured_prefix": prefix_audit.get("configured_prefix"),
        "mismatch": mismatch,
        "truncated": truncated,
        "entries": (prefix_audit.get("entries") or [])[:10],
    }
    trunc_note = "（仅抽样前部文件，建议前往 STRM 页执行全量异步前缀审计）" if truncated else ""
    if invalid > 0:
        return _make_result(
            group="data",
            name="data.strm_prefix",
            title="STRM 巡检与前缀审计",
            status="fail",
            duration_ms=dur,
            message=f".strm 有效 {valid}/{total}，发现 {invalid} 个损坏/空内容文件{trunc_note}",
            evidence=evidence,
            recommendation="前往「网盘 → STRM 同步」执行前缀修正或重新生成 STRM",
            priority=1,
        )
    if mismatch:
        return _make_result(
            group="data",
            name="data.strm_prefix",
            title="STRM 巡检与前缀审计",
            status="warn",
            duration_ms=dur,
            message=f".strm {valid}/{total} 有效，但存在前缀与当前配置不一致{trunc_note}",
            evidence=evidence,
            recommendation="使用「前缀原地替换」统一 .strm 首行地址前缀",
            priority=2,
        )
    if truncated:
        return _make_result(
            group="data",
            name="data.strm_prefix",
            title="STRM 巡检与前缀审计",
            status="warn",
            duration_ms=dur,
            message=f"仅抽样检查前 {valid} 个 .strm（大库已截断，全量清单 {int(summary.get('generated_file_count') or total)} 个），未完成全库核验",
            evidence=evidence,
            recommendation="如需全库零抽样核验，可在「STRM 同步」页面运行后台全量前缀审计",
            priority=2,
        )
    return _make_result(
        group="data",
        name="data.strm_prefix",
        title="STRM 巡检与前缀审计",
        status="pass",
        duration_ms=dur,
        message=f".strm {valid}/{total} 全部有效且前缀一致",
        evidence=evidence,
    )


def check_data_three_way_reconcile(db: Session, *, include_drive_scan: bool = False) -> dict[str, Any]:
    t0 = time.monotonic()
    from app.core.errors import ApiError
    from app.services.three_way_reconcile import build_three_way_reconcile, get_latest_drive_scan_report

    # R2-113: 自检只走同步快速路径（<1s），避免几十秒网盘列举撞 180s 预算；
    # 若请求 include_drive_scan，仅复用最近一次已完成的网盘扫描缓存并在 evidence 明确标注 drive_scan_source
    try:
        report = build_three_way_reconcile(db, sample_limit=200)
    except ApiError as exc:
        if exc.code == "LIBRARY_REPAIR_LIMIT_EXCEEDED":
            dur = int((time.monotonic() - t0) * 1000)
            return _make_result(
                group="data",
                name="data.three_way_reconcile",
                title="三方差集对账（缓存 ↔ STRM ↔ 媒体库）",
                status="warn",
                duration_ms=dur,
                message=f"大媒体库已自动跳过全库内存对账以保护系统内存（{exc.message}），其余体检项正常执行",
                evidence={"skipped_reason": "memory_guard", "code": exc.code, "detail": exc.message},
                recommendation="前往「网盘 → STRM 同步 → 媒体库对账与修复」按单个网盘账号分批核对缺漏",
                priority=2,
            )
        raise
    cached = get_latest_drive_scan_report() or {}
    drive = report.get("drive_scan") or {}
    drive_scan_hint: str | None = None
    if include_drive_scan and cached:
        merged = dict(cached.get("drive_scan") or cached)
        report["drive_scan"] = {**drive, **merged}
        drive_scan_source = "cached"
    elif include_drive_scan:
        drive_scan_source = "skipped_no_cache"
        drive_scan_hint = "如需实时三边，请先调用 GET /api/dl302/reconcile/three-way?include_drive_scan=true"
    else:
        drive_scan_source = "not_requested"

    dur = int((time.monotonic() - t0) * 1000)
    summary = report.get("summary") or {}
    missing = int(summary.get("missing_strm_count") or 0)
    orphan = int(summary.get("orphan_strm_count") or 0)
    pending = int(summary.get("pending_media_refresh_count") or 0)
    drive_missing = int(summary.get("drive_missing_count") or 0)
    drive_extra = int(summary.get("drive_extra_count") or 0)
    size_mismatch = int(summary.get("size_mismatch_count") or 0)
    drive_scan_obj = report.get("drive_scan") if isinstance(report.get("drive_scan"), dict) else {}
    skipped_accounts = list(drive_scan_obj.get("skipped_accounts") or [])
    evidence: dict[str, Any] = {
        "summary": summary,
        "drive_scan_source": drive_scan_source,
        "warnings": report.get("warnings") or [],
    }
    if drive_scan_hint:
        evidence["drive_scan_hint"] = drive_scan_hint
    if report.get("drive_scan"):
        evidence["drive_scan"] = report["drive_scan"]

    has_drive_diff = (
        drive_missing > 0
        or drive_extra > 0
        or size_mismatch > 0
        or len(skipped_accounts) > 0
        or (bool(drive_scan_obj.get("enabled")) and int(drive_scan_obj.get("account_count") or 0) <= 0)
    )
    if missing > 0 or orphan > 0 or has_drive_diff:
        diff_parts = [
            f"缺失 STRM {missing} 个",
            f"孤儿 STRM {orphan} 个",
            f"待刷库 {pending} 个",
        ]
        if drive_missing or drive_extra or size_mismatch:
            diff_parts.append(f"网盘缺 {drive_missing} / 多 {drive_extra} / 体积异 {size_mismatch}")
        if skipped_accounts:
            diff_parts.append(f"跳过账号 {len(skipped_accounts)} 个")
        return _make_result(
            group="data",
            name="data.three_way_reconcile",
            title="三方差集对账（缓存 ↔ STRM ↔ 媒体库）",
            status="warn",
            duration_ms=dur,
            message=f"发现差异：{' / '.join(diff_parts)}",
            evidence=evidence,
            recommendation="前往「网盘 → STRM 同步」一键补生成缺失 STRM、刷新目录缓存或核查跳过账号",
            priority=2,
        )
    return _make_result(
        group="data",
        name="data.three_way_reconcile",
        title="三方差集对账（缓存 ↔ STRM ↔ 媒体库）",
        status="pass",
        duration_ms=dur,
        message=f"三方对账一致，已同步 {summary.get('synced_count', 0)} 个，待更新 {pending} 个",
        evidence=evidence,
    )


def check_data_library_health(db: Session) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        from app.services.builtin_extensions import is_builtin_module_enabled

        if not is_builtin_module_enabled(db, "library_health"):
            return _make_result(
                group="data",
                name="data.library_health",
                title="媒体库健康巡检",
                status="skip",
                duration_ms=int((time.monotonic() - t0) * 1000),
                message="媒体库健康巡检扩展未启用（可在「系统设置 → 插件扩展」按需开启）",
                evidence={"enabled": False},
            )
        from app.services.library_health import scan_library_health

        res = scan_library_health(db)
        dur = int((time.monotonic() - t0) * 1000)
        counts = res.get("counts") if isinstance(res, dict) and isinstance(res.get("counts"), dict) else {}
        severe_counts = (
            res.get("severe_counts")
            if isinstance(res, dict) and isinstance(res.get("severe_counts"), dict)
            else {k: int(v or 0) for k, v in counts.items() if k not in ("unknown_subtitle", "quality_unknown")}
        )
        info_counts = (
            res.get("info_counts")
            if isinstance(res, dict) and isinstance(res.get("info_counts"), dict)
            else {}
        )
        severe_cnt = sum(
            int(v or 0)
            for k, v in severe_counts.items()
            if k not in ("unknown_subtitle", "quality_unknown")
        )
        raw_info_total = res.get("info_total") if isinstance(res, dict) else None
        info_cnt = (
            int(raw_info_total)
            if isinstance(raw_info_total, int) and not isinstance(raw_info_total, bool)
            else sum(int(v or 0) for v in info_counts.values())
        )
        evidence = {
            "total_videos": res.get("total_videos", 0),
            "total_works": res.get("total_works", 0),
            "ignored_count": int(res.get("ignored_count") or 0),
            "counts": counts,
            "severe_counts": severe_counts,
            "info_counts": info_counts,
            "severe_total": severe_cnt,
            "info_total": info_cnt,
        }
        if severe_cnt > 0:
            return _make_result(
                group="data",
                name="data.library_health",
                title="媒体库健康巡检",
                status="warn",
                duration_ms=dur,
                message=f"媒体库扫描：需处理 {severe_cnt} 项 / 仅提示 {info_cnt} 项（内容本身如此）",
                evidence=evidence,
                recommendation="前往「媒体库健康」优先处理严重问题（重复/严重低码率/确认无字幕/无封面/命名不规范）",
                priority=3,
            )
        return _make_result(
            group="data",
            name="data.library_health",
            title="媒体库健康巡检",
            status="pass",
            duration_ms=dur,
            message=(
                f"媒体库健康达标：需处理 0 项 / 仅提示 {info_cnt} 项（内容本身如此）"
                f"（共 {res.get('total_videos', 0)} 个视频 / {res.get('total_works', 0)} 部作品）"
            ),
            evidence=evidence,
        )
    except Exception as exc:
        dur = int((time.monotonic() - t0) * 1000)
        return _make_result(
            group="data",
            name="data.library_health",
            title="媒体库健康巡检",
            status="warn",
            duration_ms=dur,
            message=f"媒体库健康扫描异常：{exc}",
            evidence={"error": str(exc)},
            priority=3,
        )


def check_resources_db_integrity(db: Session) -> dict[str, Any]:
    """检查数据库行数体量、WAL 体积与 SQLite integrity_check / foreign_key_check。"""
    t0 = time.monotonic()
    tables = {
        "operation_logs": OperationLog,
        "monitor_file_records": MonitorFileRecord,
        "drive_account_lsdir_cache": DriveAccountLsdirCache,
        "playback_records": PlaybackRecord,
        "tasks": Task,
        "drive_accounts": DriveAccount,
    }
    counts: dict[str, int] = {}
    for name, model in tables.items():
        counts[name] = int(db.execute(select(func.count()).select_from(model)).scalar() or 0)

    dialect = db.bind.dialect.name if db.bind is not None else "sqlite"
    evidence: dict[str, Any] = {
        "dialect": dialect,
        "tables": counts,
        "total_rows": sum(counts.values()),
    }
    if dialect == "sqlite":
        db_path = Path(settings.resolved_sqlite_path)
        wal_path = Path(str(db_path) + "-wal")
        evidence["db_bytes"] = db_path.stat().st_size if db_path.exists() else 0
        evidence["wal_bytes"] = wal_path.stat().st_size if wal_path.exists() else 0
        integrity_rows = [str(r[0]) for r in db.execute(text("PRAGMA integrity_check")).fetchall()]
        fk_rows = [list(r) for r in db.execute(text("PRAGMA foreign_key_check")).fetchall()]
        evidence["integrity_check"] = integrity_rows[:5]
        evidence["foreign_key_violations"] = len(fk_rows)
        dur = int((time.monotonic() - t0) * 1000)
        if integrity_rows != ["ok"] or fk_rows:
            return _make_result(
                group="resources",
                name="resources.db_integrity",
                title="数据库完整性检查",
                status="fail",
                duration_ms=dur,
                message=f"数据库完整性检查未通过，发现 {len(fk_rows)} 处关联异常",
                evidence=evidence,
                recommendation="立即创建完整备份并修复外键/页损坏问题",
                priority=1,
            )
        wal_mb = round(evidence["wal_bytes"] / (1024 * 1024), 2)
        db_mb = round(evidence["db_bytes"] / (1024 * 1024), 2)
        if wal_mb > 128:
            return _make_result(
                group="resources",
                name="resources.db_integrity",
                title="数据库完整性检查",
                status="warn",
                duration_ms=dur,
                message=f"数据库检查通过，写入日志占用空间较大（{wal_mb} 兆字节）",
                evidence=evidence,
                recommendation="建议在空闲时执行一次维护清理",
                priority=2,
            )
        return _make_result(
            group="resources",
            name="resources.db_integrity",
            title="数据库完整性检查",
            status="pass",
            duration_ms=dur,
            message=f"数据库检查通过（数据 {db_mb} 兆字节，写入日志 {wal_mb} 兆字节）",
            evidence=evidence,
        )

    # MySQL 方言基础连通性
    db.execute(text("SELECT 1")).scalar()
    dur = int((time.monotonic() - t0) * 1000)
    return _make_result(
        group="resources",
        name="resources.db_integrity",
        title="数据库体量与连通性校验",
        status="pass",
        duration_ms=dur,
        message=f"MySQL 连通正常，核心表累计 {evidence['total_rows']} 行",
        evidence=evidence,
    )


def check_resources_backups() -> dict[str, Any]:
    t0 = time.monotonic()
    from app.services import backup_restore

    snaps = backup_restore.list_backup_snapshots()
    dur = int((time.monotonic() - t0) * 1000)
    if not snaps:
        return _make_result(
            group="resources",
            name="resources.backups",
            title="备份快照清单检查",
            status="warn",
            duration_ms=dur,
            message="当前尚无任何备份快照",
            evidence={"count": 0, "latest": None},
            recommendation="前往「设置 → 备份与恢复」立即创建一份包含凭据的安全备份",
            priority=2,
        )
    latest = snaps[0]
    return _make_result(
        group="resources",
        name="resources.backups",
        title="备份快照清单检查",
        status="pass",
        duration_ms=dur,
        message=f"已有 {len(snaps)} 份备份快照，最新：{latest.get('filename')}",
        evidence={"count": len(snaps), "latest": latest},
    )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


_SEASON_EPISODE_RE = re.compile(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,4})")


def find_naming_conflicts(entries: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """F-150：找出「同一目录下 season+episode 重复」的文件组。

    `entries` 是 `(相对目录, 文件名)` 列表；返回按 (dir, season, episode) 分组的冲突项，
    每项 `{dir, season, episode, count, files[:5]}`。纯函数，便于单测。
    """
    buckets: dict[tuple[str, int, int], list[str]] = {}
    for rel_dir, name in entries:
        m = _SEASON_EPISODE_RE.search(str(name or ""))
        if not m:
            continue
        key = (str(rel_dir or ""), int(m.group(1)), int(m.group(2)))
        buckets.setdefault(key, []).append(str(name))
    conflicts = [
        {
            "dir": key[0],
            "season": key[1],
            "episode": key[2],
            "count": len(files),
            "files": sorted(files)[:5],
        }
        for key, files in buckets.items()
        if len(files) > 1
    ]
    conflicts.sort(key=lambda item: (-item["count"], item["dir"], item["season"], item["episode"]))
    return conflicts


def check_data_naming_conflicts(db: Session) -> dict[str, Any]:
    """F-150：扫本地 .strm 树，统计同目录内 SxxEyy 重复（Emby 会合并成「一集多版本」）。"""
    t0 = time.monotonic()
    from app.services.dl302_strm import iter_safe_strm_files, load_effective_strm_config

    config = load_effective_strm_config(db)
    root = Path(str(config.get("strm_root_dir") or "/strm").strip() or "/strm")
    entries: list[tuple[str, str]] = []
    for fpath, rel in iter_safe_strm_files(root):
        parent = str(rel).rsplit("/", 1)[0] if "/" in str(rel) else ""
        entries.append((parent, fpath.stem))
    conflicts = find_naming_conflicts(entries)
    dur = int((time.monotonic() - t0) * 1000)
    evidence = {
        "scanned_files": len(entries),
        "conflict_groups": len(conflicts),
        "conflicts": conflicts[:10],
        "strm_root": str(root),
    }
    if conflicts:
        worst = conflicts[0]
        return _make_result(
            group="data",
            name="data.naming_conflicts",
            title="命名冲突巡检（同集号多文件）",
            status="warn",
            duration_ms=dur,
            message=(
                f"检测到 {len(conflicts)} 组重复集号，最严重的一组是 {worst['dir']} 的 "
                f"S{worst['season']:02d}E{worst['episode']:02d}（{worst['count']} 个文件）；"
                "Emby 会把同 SxxEyy 合并成一集的多个版本"
            ),
            evidence=evidence,
            recommendation="对多版本综艺启用「每文件一集」策略（设置 → 综艺集号策略），或按需重排集号",
            priority=2,
        )
    return _make_result(
        group="data",
        name="data.naming_conflicts",
        title="命名冲突巡检（同集号多文件）",
        status="pass",
        duration_ms=dur,
        message=f"扫描 {len(entries)} 个 .strm，未发现同目录重复集号",
        evidence=evidence,
    )


def check_data_emby_drift(db: Session) -> dict[str, Any]:
    """v2.26.0 / C：Emby 反向对账（第 4 方）。

    - 没有启用中的 Emby 目标 → `skip`（不打扰用户）；
    - 有漂移 → `warn`，把两类样本带进 evidence（只报告，不自动删）；
    - 完全一致 → `pass`。
    """
    import time as _time

    from app.services.emby_drift import build_emby_drift_report

    t0 = _time.monotonic()

    def _mk(status: str, message: str, evidence: Any = None, *, recommendation: str | None = None) -> dict[str, Any]:
        return _make_result(
            group="data",
            name="data.emby_drift",
            title="Emby 媒体库与本地播放文件核对",
            status=status,
            duration_ms=int((_time.monotonic() - t0) * 1000),
            message=message,
            evidence=evidence,
            recommendation=recommendation,
            priority=3,
        )

    try:
        report = build_emby_drift_report(db, sample_limit=10)
    except Exception as exc:
        return _mk("warn", f"Emby 对账执行异常：{exc}", {"error": str(exc)[:300]})
    if not report.get("targets"):
        return _mk("skip", str(report.get("message") or "没有启用中的 Emby 媒体库目标"), {"skipped": True})
    broken = [t for t in report["targets"] if not t.get("ok")]
    if broken:
        return _mk(
            "warn",
            "；".join(f"{t.get('name')}: {t.get('message')}" for t in broken)[:300],
            {"targets": report["targets"]},
            recommendation="检查 Emby 地址和访问密钥是否有效",
        )
    total = int(report.get("strm_only_total") or 0) + int(report.get("emby_only_total") or 0)
    evidence = {
        "local_strm_count": report.get("local_strm_count"),
        "strm_only_total": report.get("strm_only_total"),
        "emby_only_total": report.get("emby_only_total"),
        "strm_only_samples": report.get("strm_only_samples"),
        "emby_only_samples": report.get("emby_only_samples"),
    }
    if total == 0:
        return _mk("pass", str(report.get("message") or "Emby 与本地 STRM 一致"), evidence)
    return _mk(
        "warn",
        f"{report.get('message')}（缺失多为尚未刷库；死条目点开将 404）",
        evidence,
        recommendation="对缺失项执行媒体库刷新；对死条目可在媒体库清理工具中核对并清理",
    )
