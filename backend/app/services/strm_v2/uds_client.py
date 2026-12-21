"""复用数据面管理套接字。未接线时无网络副作用，不依赖官方镜像的控制服务。"""

from __future__ import annotations

from contextlib import AbstractContextManager
import os

import httpx

from app.core.internal_token import build_internal_auth_headers

from .contracts import (
    ApplyBatchPayload, BatchAck, DatabaseIdentity, NeedsResync, QuarantinePayload, RootMutation, ScanScope, ScopeScanReader,
    StrmProjectionItem, get_scope_scan_completeness,
)
from .point_verify import Lookup, MoveCheck, verify_for_quarantine

DEFAULT_SOCKET = "/run/cloudautostrm/dataplane.sock"
APPLY_PATH = "/go-admin/v1/strm/apply-batch"
COMPLETE_RESYNC_PATH = "/go-admin/v1/strm/complete-resync"
STATUS_PATH = "/go-admin/v1/strm/status"
QUARANTINE_PATH = "/go-admin/v1/strm/quarantine"


class InvalidAck(RuntimeError):
    """未取得可用于推进断点的回执。"""


def as_go_request(batch: ApplyBatchPayload) -> dict:
    """供集成层映射到当前引擎的 ApplyBatchRequest。批号留在管理接口信封中。"""
    data = batch.model_dump(mode="json")
    return {
        "database_instance_uuid": data["database_instance_uuid"],
        "restore_generation_id": data["restore_generation_id"],
        "expected_root_dir": data["expected_root_dir"],
        "changes": data["items"],
    }


def verify_echo(data: dict, sent: RootMutation) -> None:
    if (data.get("database_instance_uuid") != sent.database_instance_uuid
            or data.get("restore_generation_id") != sent.restore_generation_id
            or data.get("root_dir") != sent.expected_root_dir):
        raise InvalidAck("数据面回执缺失标识或数据库代次、输出目录不匹配")


class StrmUdsClient(AbstractContextManager):
    def __init__(self, *, socket_path: str | None = None, timeout: float = 10.0,
                 transport: httpx.BaseTransport | None = None):
        addr = socket_path or os.getenv("DATAPLANE_UDS_ADDR") or DEFAULT_SOCKET
        path = addr.removeprefix("unix://")
        if not (path.startswith("/") or os.path.isabs(path)) or "://" in path:
            raise ValueError("请指定本机数据面套接字的绝对路径")
        self._http = httpx.Client(
            base_url="http://dataplane", timeout=timeout, trust_env=False,
            transport=transport if transport is not None else httpx.HTTPTransport(uds=path),
        )
        self.needs_resync = False

    def __exit__(self, *args) -> None:
        self._http.close()

    def _check_ready(self) -> None:
        if self.needs_resync:
            raise NeedsResync("数据面清单需要重建，已暂停投递和孤儿清理")

    def get_status(self) -> dict:
        response = self._http.get(STATUS_PATH, headers=build_internal_auth_headers())
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or data.get("ok", True) is not True or data.get("error"):
            raise InvalidAck("无法读取数据面状态")
        if data.get("needs_resync") is True:
            self.needs_resync = True
        return data

    def complete_resync(self, identity: DatabaseIdentity, *, expected_root_dir: str) -> dict:
        """Only an explicit, matching end-of-snapshot reply can unfreeze cleanup."""
        self.needs_resync = True
        sent = RootMutation(**identity.model_dump(), expected_root_dir=expected_root_dir)
        body = sent.model_dump(mode="json")
        response = self._http.post(COMPLETE_RESYNC_PATH, json=body, headers=build_internal_auth_headers())
        response.raise_for_status()
        data = response.json()
        if (not isinstance(data, dict) or data.get("ok", True) is not True or data.get("error")
                or data.get("needs_resync") is not False or data.get("reset", False) is not False
                or data.get("durable", True) is not True):
            raise InvalidAck("数据面未确认快照重建完成")
        verify_echo(data, sent)
        self.needs_resync = False
        return data

    def _send(self, path: str, payload: ApplyBatchPayload | QuarantinePayload, *, snapshot: bool = False) -> BatchAck:
        if not snapshot:
            self._check_ready()
        response = self._http.post(path, json=payload.model_dump(mode="json"), headers=build_internal_auth_headers())
        try:
            data = response.json()
        except ValueError as exc:
            raise InvalidAck("数据面未返回有效回执") from exc
        if not isinstance(data, dict):
            raise InvalidAck("数据面返回的回执格式不正确")
        # 冲突响应也可能携带重建信号，必须先检查，再处理 HTTP 状态。
        reset = data.get("reset") is True
        if reset or data.get("needs_resync") is True:
            self.needs_resync = True
            if reset or not snapshot or not response.is_success or data.get("reset") is not False:
                self._check_ready()
        response.raise_for_status()
        if (data.get("ok", True) is not True or data.get("durable") is not True
                or data.get("batch_id") != payload.batch_id or data.get("reset", False) is not False
                or type(data.get("needs_resync", False)) is not bool or data.get("error")):
            raise InvalidAck("数据面未确认本批文件已保存")
        verify_echo(data, payload)
        if isinstance(payload, ApplyBatchPayload):
            counts = (data.get("accepted"), data.get("ignored"))
            if any(type(n) is not int or n < 0 for n in counts) or sum(counts) != len(payload.items):
                raise InvalidAck("回执中的文件数不符")
        try:
            return BatchAck(batch_id=payload.batch_id, durable=True, needs_resync=self.needs_resync,
                            accepted=data.get("accepted", 0), ignored=data.get("ignored", 0),
                            committed_dirs=data.get("committed_dirs", []))
        except ValueError as exc:
            raise InvalidAck("已提交的目录列表无效") from exc

    def apply_batch(self, payload: ApplyBatchPayload) -> BatchAck:
        return self._send(APPLY_PATH, payload)

    def apply_snapshot_batch(self, payload: ApplyBatchPayload) -> BatchAck:
        """只供重建任务使用。快照可分批确认，清理须等集成层完成全量核对后另行开启。"""
        self.needs_resync = True
        return self._send(APPLY_PATH, payload, snapshot=True)

    def quarantine(
        self, item: StrmProjectionItem, *, scope: ScanScope, reader: ScopeScanReader, batch_id: str,
        lookup: Lookup, moved_since_scan: MoveCheck,
    ) -> BatchAck | None:
        """每次重试都重新点查。不接受调用方传入的判定字符串或先前缓存的请求。"""
        self._check_ready()
        if not get_scope_scan_completeness(reader, scope):
            return None
        request = verify_for_quarantine(item, scope, batch_id, lookup, moved_since_scan=moved_since_scan)
        if request is None or not get_scope_scan_completeness(reader, scope):
            return None
        return self._send(QUARANTINE_PATH, request)
