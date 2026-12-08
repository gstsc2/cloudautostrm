"""v2.34.0 纯 Python 运行时兼容层（已移除内置 Go dl302 进程与默认 127.0.0.1:9001 拨号）。

说明：
- `reload_dl302()` 直接热重载可选纯 Python 反代 302 插件（`dl2_reverse_proxy`，默认关闭零开销）；
- 其余旧 Go dl302 gRPC 桩函数默认在 0ms 内快速失败并给出明确中文提示，避免再连接已移除的 `127.0.0.1:9001`；
- 仅当运维人员显式配置环境变量 `DL302_GRPC_ADDR` 指向独立外部 gRPC 服务时，才惰性导入 `grpc` 发起远程调用。
"""

from __future__ import annotations

import logging
import os
import sys
import time
from typing import Any, Tuple

logger = logging.getLogger(__name__)

_REMOVED_DL302_MSG = (
    "内置 Go dl302 已于 v2.33.0 彻底移除，请改用纯 Python 自研 /dl2/ 与自研 CAS 引擎"
    "（如需连接外部独立 dl302 服务，请显式配置环境变量 DL302_GRPC_ADDR）"
)

_GRPC_CHANNEL_OPTIONS = (
    ("grpc.enable_retries", 1),
    ("grpc.keepalive_timeout_ms", 10000),
    ("grpc.keepalive_time_ms", 30000),
    ("grpc.max_receive_message_length", 32 * 1024 * 1024),
    ("grpc.max_send_message_length", 32 * 1024 * 1024),
)


def _external_grpc_addr() -> str:
    return str(os.getenv("DL302_GRPC_ADDR", "") or "").strip()


def _lazy_grpc_modules() -> tuple[Any, Any, Any]:
    import grpc
    from app.thirdparty.dl302_rpc import dl302_pb2, dl302_pb2_grpc

    return grpc, dl302_pb2, dl302_pb2_grpc


def is_grpc_error(exc: BaseException) -> bool:
    """纯惰性判定异常是否为 grpc.RpcError：进程未加载 grpc 时直接返回 False（零导入开销）。"""
    grpc_mod = sys.modules.get("grpc")
    if grpc_mod is None:
        return False
    rpc_error = getattr(grpc_mod, "RpcError", None)
    return bool(rpc_error is not None and isinstance(exc, rpc_error))


def is_transient_grpc_error(exc: BaseException) -> bool:
    """纯惰性判定是否为可重试 gRPC 瞬时异常（DEADLINE_EXCEEDED / UNAVAILABLE）。"""
    if not is_grpc_error(exc):
        return False
    grpc_mod = sys.modules.get("grpc")
    status_code = getattr(grpc_mod, "StatusCode", None)
    if status_code is None:
        return False
    code_fn = getattr(exc, "code", None)
    code = code_fn() if callable(code_fn) else None
    return code in {
        getattr(status_code, "DEADLINE_EXCEEDED", None),
        getattr(status_code, "UNAVAILABLE", None),
    }


def _call_external_dl302_rpc(
    method_name: str,
    request_factory,
    *,
    timeout_seconds: float,
    fallback: str,
    retries: int = 0,
):
    addr = _external_grpc_addr()
    if not addr:
        raise RuntimeError(_REMOVED_DL302_MSG)
    grpc, dl302_pb2, dl302_pb2_grpc = _lazy_grpc_modules()
    request = request_factory(dl302_pb2)
    attempts = max(1, int(retries) + 1)
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with grpc.insecure_channel(addr, options=_GRPC_CHANNEL_OPTIONS) as channel:
                stub = dl302_pb2_grpc.Dl302ServiceStub(channel)
                resp = getattr(stub, method_name)(request, timeout=timeout_seconds)
            if not bool(getattr(resp, "ok", False)):
                raise RuntimeError(str(getattr(resp, "message", "") or "").strip() or fallback)
            return resp
        except Exception as exc:
            last_exc = exc
            if attempt >= attempts or not is_transient_grpc_error(exc):
                raise
            delay_seconds = min(0.8, 0.2 * (2 ** (attempt - 1)))
            logger.warning(
                "external dl302 rpc retry method=%s attempt=%s/%s wait=%.3fs err=%s",
                method_name,
                attempt,
                attempts,
                delay_seconds,
                exc,
            )
            time.sleep(delay_seconds)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(fallback)


def reload_dl302(*, timeout_seconds: float = 2.0, throttle_key: str | None = None) -> Tuple[bool, str]:
    """热重载可选纯 Python 反代 302 插件（双进程控制面 :8000 不抢绑反代端口，统一交由 :8001 播放面承载）。"""
    _ = (timeout_seconds, throttle_key)
    try:
        from app.services.playback_sync import is_control_with_split_playback

        if is_control_with_split_playback():
            return True, "delegated_to_playback_process"
        from app.services import dl2_reverse_proxy

        status = dl2_reverse_proxy.reload_reverse_proxy()
        return True, str(status.get("note") or "ok")
    except Exception as exc:
        logger.warning("python reverse proxy reload failed: %s", exc)
        return False, str(exc)


def submit_cas_task(*, drive_type: str, account: str, fast_compute: bool = False, timeout_seconds: float = 20.0):
    return _call_external_dl302_rpc(
        "SubmitCASTask",
        lambda pb: pb.SubmitCASTaskRequest(
            drive_type=str(drive_type or ""),
            account=str(account or ""),
            fast_compute=bool(fast_compute),
        ),
        timeout_seconds=timeout_seconds,
        fallback="submit cas task failed",
        retries=1,
    )


def submit_cas_task_delta(
    *,
    drive_type: str,
    account: str,
    base_path: str = "",
    dir_paths: list[str] | None,
    file_paths: list[str] | None,
    fast_compute: bool = False,
    timeout_seconds: float = 30.0,
):
    return _call_external_dl302_rpc(
        "SubmitCASTaskDelta",
        lambda pb: pb.SubmitCASTaskDeltaRequest(
            drive_type=str(drive_type or ""),
            account=str(account or ""),
            base_path=str(base_path or ""),
            dir_paths=[str(item or "") for item in (dir_paths or []) if str(item or "").strip()],
            file_paths=[str(item or "") for item in (file_paths or []) if str(item or "").strip()],
            fast_compute=bool(fast_compute),
        ),
        timeout_seconds=timeout_seconds,
        fallback="submit cas task delta failed",
        retries=1,
    )


def get_cas_task(*, task_id: str, timeout_seconds: float = 8.0):
    return _call_external_dl302_rpc(
        "GetCASTask",
        lambda pb: pb.GetCASTaskRequest(task_id=str(task_id or "")),
        timeout_seconds=timeout_seconds,
        fallback="get cas task failed",
        retries=1,
    )


def list_cas_tasks(*, drive_type: str, account: str, limit: int = 5, timeout_seconds: float = 8.0):
    return _call_external_dl302_rpc(
        "ListCASTasks",
        lambda pb: pb.ListCASTasksRequest(
            drive_type=str(drive_type or ""),
            account=str(account or ""),
            limit=int(limit or 5),
        ),
        timeout_seconds=timeout_seconds,
        fallback="list cas tasks failed",
        retries=1,
    )


def list_cas_task_items(*, task_id: str, timeout_seconds: float = 20.0):
    return _call_external_dl302_rpc(
        "ListCASTaskItems",
        lambda pb: pb.GetCASTaskRequest(task_id=str(task_id or "")),
        timeout_seconds=timeout_seconds,
        fallback="list cas task items failed",
        retries=1,
    )


def pause_cas_task(*, task_id: str, timeout_seconds: float = 8.0):
    return _call_external_dl302_rpc(
        "PauseCASTask",
        lambda pb: pb.GetCASTaskRequest(task_id=str(task_id or "")),
        timeout_seconds=timeout_seconds,
        fallback="pause cas task failed",
        retries=1,
    )


def resume_cas_task(*, task_id: str, timeout_seconds: float = 8.0):
    return _call_external_dl302_rpc(
        "ResumeCASTask",
        lambda pb: pb.GetCASTaskRequest(task_id=str(task_id or "")),
        timeout_seconds=timeout_seconds,
        fallback="resume cas task failed",
        retries=1,
    )


def cancel_cas_task(*, task_id: str, timeout_seconds: float = 8.0):
    return _call_external_dl302_rpc(
        "CancelCASTask",
        lambda pb: pb.GetCASTaskRequest(task_id=str(task_id or "")),
        timeout_seconds=timeout_seconds,
        fallback="cancel cas task failed",
        retries=1,
    )


def submit_copy_task(
    *,
    src_drive_type: str,
    src_account: str,
    src_path: str,
    dst_drive_type: str,
    dst_account: str,
    dst_parent_id: str = "",
    dst_path: str = "",
    conflict_policy: str = "",
    concurrency: int = 0,
    auto_wash: bool = True,
    timeout_seconds: float = 20.0,
):
    return _call_external_dl302_rpc(
        "SubmitCopyTask",
        lambda pb: pb.CopyTaskRequest(
            src_drive_type=str(src_drive_type or ""),
            src_account=str(src_account or ""),
            src_path=str(src_path or ""),
            dst_drive_type=str(dst_drive_type or ""),
            dst_account=str(dst_account or ""),
            dst_parent_id=str(dst_parent_id or ""),
            dst_path=str(dst_path or ""),
            conflict_policy=str(conflict_policy or ""),
            concurrency=int(concurrency or 0),
            auto_wash=bool(auto_wash),
        ),
        timeout_seconds=timeout_seconds,
        fallback="submit copy task failed",
        retries=1,
    )


def get_copy_task(*, task_id: str, timeout_seconds: float = 15.0):
    return _call_external_dl302_rpc(
        "GetCopyTask",
        lambda pb: pb.GetCopyTaskRequest(task_id=str(task_id or "")),
        timeout_seconds=timeout_seconds,
        fallback="get copy task failed",
        retries=1,
    )


def list_copy_task_items(*, task_id: str, timeout_seconds: float = 25.0):
    return _call_external_dl302_rpc(
        "ListCopyTaskItems",
        lambda pb: pb.GetCopyTaskRequest(task_id=str(task_id or "")),
        timeout_seconds=timeout_seconds,
        fallback="list copy task items failed",
        retries=1,
    )


def cancel_copy_task(*, task_id: str, timeout_seconds: float = 10.0):
    return _call_external_dl302_rpc(
        "CancelCopyTask",
        lambda pb: pb.GetCopyTaskRequest(task_id=str(task_id or "")),
        timeout_seconds=timeout_seconds,
        fallback="cancel copy task failed",
        retries=1,
    )


def list_cloud189_families(*, account: str, timeout_seconds: float = 20.0) -> list[dict]:
    """兼容旧外部 gRPC 查天翼家庭云；默认场景已由 Cloud189Adapter.list_families() 原生 Python 完成。"""
    resp = _call_external_dl302_rpc(
        "ListCloud189Families",
        lambda pb: pb.ListCloud189FamiliesRequest(account=str(account or "")),
        timeout_seconds=timeout_seconds,
        fallback="list cloud189 families failed",
        retries=1,
    )
    out: list[dict] = []
    for item in getattr(resp, "families", []) or []:
        family_id = str(getattr(item, "family_id", "") or "").strip()
        if not family_id:
            continue
        out.append(
            {
                "family_id": family_id,
                "remark_name": str(getattr(item, "remark_name", "") or "").strip() or family_id,
            }
        )
    return out
