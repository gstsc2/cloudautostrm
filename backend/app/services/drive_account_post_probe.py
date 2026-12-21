"""网盘账号短信认证兜底与探测后初始化（自动建默认业务目录 + 清除未探测前缓存失败态触发首扫）。"""

from __future__ import annotations

import logging
import os
from typing import Any

from app.core.errors import ApiError, bad_request
from app.extensions.adapters.drive_auth import DriveAuthRequired
from app.models.drive_account import DriveAccount
from app.services.drive_account_auth_sessions import create_auth_session

logger = logging.getLogger(__name__)


def start_sms_auth_session_for_adapter(
    adapter: Any,
    *,
    account_id: int,
    drive_type: str,
    phone_override: str,
    already_valid_msg: str,
    initiator_user_id: int,
) -> Any:
    """统一处理适配器短信登录初始化（优先调用 start_sms_login，缺失时安全回退 init() 且阻断静默返回 False 误报已在线）。"""
    try:
        if hasattr(adapter, "start_sms_login"):
            sms_payload = adapter.start_sms_login(phone=phone_override)
            return create_auth_session(
                initiator_user_id=initiator_user_id,
                account_id=account_id,
                drive_type=drive_type,
                method="sms",
                adapter=adapter,
                payload=sms_payload,
            )
        try:
            init_res = adapter.init()
        except DriveAuthRequired as exc:
            return create_auth_session(
                initiator_user_id=initiator_user_id,
                account_id=account_id,
                drive_type=drive_type,
                method=exc.method,
                adapter=exc.adapter or adapter,
                payload=exc.payload,
            )
        if init_res:
            raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", already_valid_msg)
        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", "初始化短信登录失败：未触发短信验证会话，请确认手机号已填写")
    except ApiError:
        raise
    except Exception as exc:
        from app.core.net_safety import humanize_adapter_error

        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", f"初始化短信登录失败：{humanize_adapter_error(exc)}")


def format_auth_exception_message(exc: Exception, *, prefix: str) -> str:
    """将网盘认证异常（含 requests.HTTPError / 超时 / RuntimeError）转为脱敏可读中文提示，杜绝泄漏 HTTP 500。"""
    from app.core.net_safety import humanize_adapter_error

    raw = str(exc or "").strip()
    if isinstance(exc, (RuntimeError, ValueError)) and raw and not raw.startswith(("http://", "https://")) and "Client Error" not in raw:
        return f"{prefix}：{raw[:240]}"
    return f"{prefix}：{humanize_adapter_error(exc)}"


def run_adapter_sms_submit(adapter: Any, code: str) -> None:
    """统一执行 adapter.submit_sms，阻断上游 requests.HTTPError 等冒泡为 500。"""
    try:
        adapter.submit_sms(code)
    except ApiError:
        raise
    except Exception as exc:
        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", format_auth_exception_message(exc, prefix="短信验证失败")) from exc


def run_adapter_captcha_submit(adapter: Any, code: str) -> None:
    """统一执行 adapter.submit_captcha（透传 DriveAuthRequired/ApiError，其余转 400）。"""
    try:
        adapter.submit_captcha(code)
    except (DriveAuthRequired, ApiError):
        raise
    except Exception as exc:
        raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", format_auth_exception_message(exc, prefix="图形验证码校验失败")) from exc


def call_qrcode_adapter_op(fn: Any, *args: Any, prefix: str, **kwargs: Any) -> Any:
    """统一执行扫码生成/轮询适配器调用，阻断网络/超时/HTTPError 冒泡为 500。"""
    try:
        return fn(*args, **kwargs)
    except ApiError:
        raise
    except Exception as exc:
        raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", format_auth_exception_message(exc, prefix=prefix)) from exc


def trigger_post_auth_cache_refresh(
    account: DriveAccount,
    *,
    was_active: bool,
    was_first_probe: bool,
    has_static_cache: bool,
    source: str,
    fallback_rebuild: Any,
) -> bool:
    """认证确认后统一收口：仅在 active 态触发；首次上线走自动补建目录+首扫，已在线则走增量缓存重建。"""
    if str(getattr(account, "runtime_status", "") or "").strip().lower() != "active":
        return False
    if schedule_post_probe_init_and_cache_rebuild(
        account,
        was_active=was_active,
        was_first_probe=was_first_probe,
        has_static_cache=has_static_cache,
        source=source,
    ):
        return True
    fallback_rebuild(int(account.id), source=source, rebuild_dynamic=True, rebuild_static=False)
    return True


def extract_default_business_dirs(account: DriveAccount) -> list[str]:
    """提取非灾备/非子号账号配置的非根默认业务目录（default_transfer_dir / default_library_root）。"""
    from app.services.drive_account_roles import is_non_ingest_role
    from app.services.drive_accounts import resolve_drive_account_config

    cfg = resolve_drive_account_config(account)
    role = str(cfg.get("account_role") or "standalone").strip().lower()
    if is_non_ingest_role(role):
        return []
    dirs: list[str] = []
    for k in ("default_transfer_dir", "default_library_root"):
        raw_d = str(cfg.get(k) or "").strip().replace("\\", "/")
        if raw_d and not raw_d.startswith("/"):
            raw_d = "/" + raw_d
        norm_d = raw_d.rstrip("/")
        if norm_d and norm_d != "/" and norm_d not in dirs:
            dirs.append(norm_d)
    return dirs


def _ensure_dirs_and_log(
    *,
    account_id: int,
    account_name: str,
    drive_type: str,
    dirs_to_ensure: list[str],
    source: str,
) -> None:
    if not dirs_to_ensure:
        return
    from app.services.drive_accounts import write_drive_account_log
    from app.services.drive_provider_service import provider_ensure_dir

    created: list[str] = []
    failed: list[dict[str, str]] = []
    for target_dir in dirs_to_ensure:
        try:
            provider_ensure_dir(account_id, target_dir, create_if_missing=True)
            created.append(target_dir)
        except Exception as exc:
            err_msg = str(getattr(exc, "message", None) or exc).strip()[:200]
            logger.warning(
                "自动建默认业务目录失败 account_id=%s dir=%s err=%s",
                account_id,
                target_dir,
                err_msg,
            )
            failed.append({"dir": target_dir, "error": err_msg})
    status = "success" if not failed else ("partial" if created else "failed")
    failed_desc = "; ".join(f"{item['dir']}({item['error']})" for item in failed)
    summary = (
        f"[{drive_type}] {account_name} 已自动确认/创建默认业务目录：{'、'.join(created)}"
        if not failed
        else f"[{drive_type}] {account_name} 默认业务目录创建部分或全部失败：{failed_desc}"
    )
    write_drive_account_log(
        action="init_dirs",
        status=status,
        account_id=account_id,
        account_name=account_name,
        drive_type=drive_type,
        stage="init_dirs",
        trigger=str(source or "api")[:32],
        error_class=("EnsureDirFailed" if failed else None),
        error_message=(failed[0]["error"] if failed else None),
        summary_override=summary[:240],
        extra={"created": created, "failed": failed},
    )


def dispatch_post_update_dirs_and_cache(
    account: DriveAccount,
    *,
    before_default_dirs: set[str],
    need_cache_rebuild: bool,
    rebuild_kwargs: dict[str, Any],
    fallback_rebuild: Any,
    source: str = "api.drive_accounts.update",
) -> None:
    """PATCH 账号后统一收口：若新增了默认业务目录则先建目录再刷新缓存，否则按需直接刷新缓存。"""
    if str(getattr(account, "runtime_status", "") or "").strip().lower() != "active":
        return
    added_dirs = [d for d in extract_default_business_dirs(account) if d not in before_default_dirs]
    if added_dirs and bool(getattr(account, "enabled", False)):
        schedule_ensure_default_dirs_and_rebuild(
            account,
            target_dirs=added_dirs,
            should_rebuild=need_cache_rebuild,
            rebuild_kwargs=rebuild_kwargs,
            source=source,
        )
    elif need_cache_rebuild:
        fallback_rebuild(int(account.id), source=source, **rebuild_kwargs)


def schedule_ensure_default_dirs_and_rebuild(
    account: DriveAccount,
    *,
    target_dirs: list[str],
    should_rebuild: bool = False,
    rebuild_kwargs: dict[str, Any] | None = None,
    source: str = "api.drive_accounts.update",
) -> bool:
    """编辑账号新增/修改默认业务目录后，先确保云盘目录存在并记录日志，再触发目录缓存刷新。"""
    if not bool(getattr(account, "enabled", False)) or str(getattr(account, "runtime_status", "") or "") != "active":
        return False
    dirs_clean = [d for d in (target_dirs or []) if d and d != "/"]
    if not dirs_clean:
        return False
    account_id = int(account.id)
    account_name = str(getattr(account, "name", "") or f"#{account_id}")
    drive_type = str(getattr(account, "drive_type", "") or "drive")
    rb_kw = dict(rebuild_kwargs or {})

    from app.services.background_jobs import background_job_manager
    from app.services.drive_account_lsdir_scan import rebuild_drive_account_lsdir_cache_for_current_302_path
    from app.services.drive_accounts import log_drive_cache_refresh_result

    def _run(_ctx: Any = None) -> None:
        _ensure_dirs_and_log(
            account_id=account_id,
            account_name=account_name,
            drive_type=drive_type,
            dirs_to_ensure=dirs_clean,
            source=source,
        )
        if should_rebuild:
            try:
                res = rebuild_drive_account_lsdir_cache_for_current_302_path(
                    account_id,
                    source=source,
                    **rb_kw,
                )
                log_drive_cache_refresh_result(account_id, res, source=source)
            except Exception as exc:
                logger.debug("post-update lsdir rebuild skipped account_id=%s err=%s", account_id, exc)

    if os.getenv("XXM_TESTING") == "1":
        _run()
        return True

    background_job_manager.submit(
        "drive_init_dirs",
        _run,
        name=f"drive_update_init_dirs:{account_id}",
        dedup_key=f"drive_update_init_dirs:{account_id}",
    )
    return True


def schedule_post_probe_init_and_cache_rebuild(
    account: DriveAccount,
    *,
    was_active: bool,
    was_first_probe: bool,
    has_static_cache: bool,
    source: str = "api.drive_accounts.probe",
) -> bool:
    """探测在线后收口：新建或首次转在线的账号自动在云盘补建默认业务目录（如 /转存目录、/媒体库），并清除未探测前的缓存失败态触发首扫。"""
    if not bool(getattr(account, "enabled", False)) or str(getattr(account, "runtime_status", "") or "") != "active":
        return False
    account_id = int(account.id)
    account_name = str(getattr(account, "name", "") or f"#{account_id}")
    drive_type = str(getattr(account, "drive_type", "") or "drive")
    from app.services import drive_account_lsdir_refresh_status as refresh_status
    from app.services.background_jobs import background_job_manager
    from app.services.drive_account_lsdir_scan import rebuild_drive_account_lsdir_cache_for_current_302_path
    from app.services.drive_accounts import log_drive_cache_refresh_result

    st = refresh_status.get_status(account_id) or {}
    st_err = str(st.get("error") or "").strip().lower()
    had_preprobe_fail = str(st.get("state") or "") == "failed" and any(
        tok in st_err for tok in ("not_active", "inactive", "尚未完成", "在线探测")
    )
    if not (was_first_probe or (not was_active) or had_preprobe_fail):
        return False

    dirs_to_ensure = extract_default_business_dirs(account) if (was_first_probe or not was_active) else []

    def _run_init_and_rebuild(_ctx: Any = None) -> None:
        _ensure_dirs_and_log(
            account_id=account_id,
            account_name=account_name,
            drive_type=drive_type,
            dirs_to_ensure=dirs_to_ensure,
            source=source,
        )
        try:
            res = rebuild_drive_account_lsdir_cache_for_current_302_path(
                account_id,
                source=source,
                rebuild_dynamic=True,
                rebuild_static=bool(has_static_cache),
            )
            log_drive_cache_refresh_result(account_id, res, source=source)
        except Exception as exc:
            logger.debug("post-probe lsdir rebuild skipped account_id=%s err=%s", account_id, exc)

    if os.getenv("XXM_TESTING") == "1":
        _run_init_and_rebuild()
        return True

    background_job_manager.submit(
        "drive_init_dirs",
        _run_init_and_rebuild,
        name=f"drive_post_probe_init:{account_id}",
        dedup_key=f"drive_post_probe_init:{account_id}",
    )
    return True
