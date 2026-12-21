"""漏扫只能产生候选。隔离前按原账号、稳定文件 ID 复查，旧路径失效不算删除。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import logging

from app.services.storage_identity import real_fid

from .contracts import QuarantinePayload, ScanScope, StrmProjectionItem

logger = logging.getLogger(__name__)


class VerifyState(str, Enum):
    CONFIRMED_NOT_FOUND = "CONFIRMED_NOT_FOUND"
    STILL_EXISTS = "STILL_EXISTS"
    UNCERTAIN_KEEP = "UNCERTAIN_KEEP"


@dataclass(frozen=True, slots=True)
class PointEvidence:
    """由适配器明确归因。只有按稳定 ID 查询得到的业务层不存在才可置 confirmed_missing。"""

    account_id: int
    source_id: str
    status: int
    confirmed_missing: bool = False


Lookup = Callable[[int, str], PointEvidence]
# 必须覆盖从扫描开始到此刻的文件与祖先目录移动、重命名、版本变化。
# 事件记录缺失或存在空档时返回 None，只有明确的 False 才能解除保护。
MoveCheck = Callable[[StrmProjectionItem], bool | None]


def point_verify(item: StrmProjectionItem, lookup: Lookup, *, moved_since_scan: MoveCheck) -> VerifyState:
    keep = VerifyState.UNCERTAIN_KEEP
    if not real_fid(item.source_id):
        return keep
    try:
        if moved_since_scan(item) is not False:
            return keep
        reply = lookup(item.account_id, item.source_id)
        if (not isinstance(reply, PointEvidence) or type(reply.account_id) is not int
                or reply.account_id != item.account_id or reply.source_id != item.source_id
                or type(reply.status) is not int):
            return keep
        if reply.status == 200 and reply.confirmed_missing is False:
            return VerifyState.STILL_EXISTS
        if reply.status == 404 and reply.confirmed_missing is True and moved_since_scan(item) is False:
            return VerifyState.CONFIRMED_NOT_FOUND
    except Exception as exc:
        # 适配器异常中可能含带凭据的 URL。取消和进程退出仍向上传递。
        logger.warning("无法核实文件是否还在，已保留原文件（%s）", type(exc).__name__)
    return keep


def verify_for_quarantine(
    item: StrmProjectionItem,
    scope: ScanScope,
    batch_id: str,
    lookup: Lookup,
    *,
    moved_since_scan: MoveCheck,
) -> QuarantinePayload | None:
    # 数据面只接受与对应删除记录同版本的候选，不隔离仍在使用的投影。
    if item.account_id != scope.account_id or item.op != "delete":
        return None
    state = point_verify(item, lookup, moved_since_scan=moved_since_scan)
    if state is not VerifyState.CONFIRMED_NOT_FOUND:
        return None
    return QuarantinePayload(
        database_instance_uuid=scope.database_instance_uuid,
        restore_generation_id=scope.restore_generation_id, expected_root_dir=scope.root_path,
        batch_id=batch_id, rel_path=item.rel_path, account_id=item.account_id,
        source_id=item.source_id, source_epoch=item.source_epoch, confirmation=state.value,
    )
