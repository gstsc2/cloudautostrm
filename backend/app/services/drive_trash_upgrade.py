"""原生回收站的跨号洗版凭据。只在 drive_trash 的账号写锁内提交一次。"""

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.config_store import read_config_raw
from app.models.soft_delete_item import SoftDeleteItem
from app.services import drama_upgrade_identity as identity, storage_mutation_target as target
from app.services.delete_protection import assert_no_protected_delete_conflicts
from app.services.drama_upgrade_identity import Review
from app.services.drive_trash_ledger import NATIVE_UPGRADE

ENABLE_KEY = "cross_account_upgrade_trash_enabled"


def enabled(db):
    return read_config_raw(db, ENABLE_KEY) is True


@dataclass
class UpgradeRecycle:
    account_id: int
    target_account_id: int
    old: object
    src: dict
    dest: dict
    reader: object
    epochs: tuple
    evidence: tuple
    submitted: bool = False
    recorded: bool = False

    def verify_output(self, db, *, write):
        account, op = target.verify(db, self, self.dest, self.src)
        config = target.strm.load_effective_strm_config(db, create_if_missing=False)
        if config.get("strm_enabled"):
            if not target.strm_configured(config):
                raise Review("播放链接配置不完整")
            owners = target.Ownership(db, config, account)
            incoming = owners.project(account, op.full_path, fid=op.fid, pick_code=op.pick_code, file_size=op.file_size)
            if not incoming or owners.winner(incoming.rel, incoming, excluded=op.retiring) != incoming:
                raise Review("新文件尚未接管播放链接")
            target.sync_and_check(db, account, op, write=write)

    def locked_delete(self, db, account, adapter, targets):
        if (self.submitted or account.id != self.account_id or account.id == self.target_account_id
                or adapter is self.reader or len(targets) != 1 or targets[0]["is_dir"]
                or any(targets[0][k] != self.src[k] for k in ("path", "fid", "size"))):
            raise Review("回收对象与核验结果不一致")
        db.commit()
        new = identity.live_file(self.reader, self.dest)
        old = identity.live_file(adapter, self.src)
        if (old, new) != self.evidence:
            raise Review("等待回收期间文件发生变化")
        source = identity.account(db, self.account_id, self.old.account_name, self.old.drive_type, old=True)
        dest = identity.account(db, self.target_account_id, self.reader.account_name, self.reader.DRIVE_TYPE)
        if not enabled(db) or (source.credential_epoch, dest.credential_epoch) != self.epochs:
            raise Review("回收开关或账号授权已变化")
        identity.check_binding(adapter, source)
        identity.check_binding(self.reader, dest)
        identity.check_distinct_credentials(source, dest)
        identity.require_recycle(adapter, source.drive_type)
        assert_no_protected_delete_conflicts(db, account_id=source.id, paths=[self.src["path"]])
        cached = target.cached(db, source.id, self.src["path"])
        if not cached or not target.cached(db, dest.id, self.dest["path"]):
            raise Review("文件目录记录已变化")
        identity.check_version(self.old, cached, old)
        self.verify_output(db, write=False)
        if db.scalar(select(SoftDeleteItem.id).where(
            SoftDeleteItem.account_id == source.id, SoftDeleteItem.fid == self.src["fid"],
            SoftDeleteItem.restored_at.is_(None), SoftDeleteItem.purged_at.is_(None),
        ).limit(1)):
            raise Review("旧文件已有回收记录，请核对回收站")
        # 先提交待确认记录。网盘超时或进程退出后禁止盲重试，也绝不按隔离区规则二次删除。
        row = SoftDeleteItem(account_id=source.id, account_name=source.name, drive_type=source.drive_type,
            fid=self.src["fid"], size=self.src["size"], src_path=self.src["path"], dst_path="native:pending",
            deleted_by=NATIVE_UPGRADE, reason="跨账号洗版，等待网盘回执",
            purge_after=datetime(9999, 12, 31, tzinfo=timezone.utc))
        kwargs = {"expected_parent_fid": old["parent"]} if source.drive_type == "115" else {}
        db.add(row)
        db.commit()
        self.submitted = True
        reply = adapter.delete([self.src["fid"]], **kwargs)
        data = reply.get("data") if isinstance(reply, dict) else None
        if (not isinstance(reply, dict) or str(reply.get("code")) != "0" or reply.get("state") is False
                or str(reply.get("status", 200)) != "200" or reply.get("success") is False
                or (isinstance(data, dict) and (data.get("pending") or data.get("finish") is False))):
            raise Review("网盘回收回执不明确")
        row.dst_path = "native:recycle"
        row.reason = "跨账号洗版，已提交原生回收站，请从原账号回收站还原"
        db.commit()
        self.recorded = True
        return reply
