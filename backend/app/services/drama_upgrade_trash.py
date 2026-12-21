"""追剧跨号洗版的独立入口。默认只读核验，不复用同账号的改名和播放缓存写入逻辑。"""

import logging
import posixpath

from sqlalchemy import select

from app.db import session
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import drama_upgrade_identity as identity, drive_trash, storage_mutation_target as target
from app.services.delete_protection import assert_no_protected_delete_conflicts
from app.services.drama_upgrade_identity import Review
from app.services.drive_trash_ledger import NATIVE_UPGRADE
from app.services.drive_trash_upgrade import UpgradeRecycle, enabled
from app.services.media_lineage.fingerprints import hash_key
from app.services.media_lineage.store import lineage_key_hash, record_ingest
from app.services.storage_mutation_retirement import clean_source_output

logger = logging.getLogger(__name__)


def _writer(row, reader):
    cfg = AdapterRegistry.parse_config_json(row.drive_type, row.config_json, row.cookie)
    if row.drive_type == "115":
        # 回收只走 Web 会话。目录核验不能优先使用可能属于另一账号的开放平台令牌。
        cfg = {k: v for k, v in cfg.items() if k not in ("open_access_token", "open_refresh_token")}
    writer = AdapterFactory.create_adapter(row.drive_type, cookie=cfg["cookie"], config=cfg,
                                           generation=(row.id, row.credential_epoch),
                                           account_name=row.name, no_login=False, use_cache=False)
    if not writer or writer is reader:
        raise Review("无法单独登录旧账号")
    identity.require_recycle(writer, row.drive_type)
    if getattr(writer, "account_name", None) != row.name or getattr(writer, "DRIVE_TYPE", None) != row.drive_type:
        raise Review("旧账号登录身份不符")
    if not writer.is_active and not writer.init():
        raise Review("旧账号写入凭据无效")
    identity.check_binding(writer, row)
    return writer


def _prepare(db, old, reader, aid, dest):
    src = dict(fid=old.fid, path=old.full_path, size=old.size)
    old_id = identity.account_id(old.account_id)
    if not old_id or not aid or aid == old_id:
        raise Review("新旧账号归属不明确")
    if not identity.genuine(old.fid) or not identity.genuine(dest["fid"]) or old.fid == dest["fid"]:
        raise Review("文件标识无效或新旧标识重复")
    identity.check_path(src["path"])
    identity.check_path(dest["path"])
    if old.fid == old.file_name or dest["fid"] == posixpath.basename(dest["path"]):
        raise Review("文件名不能代替网盘标识")
    if posixpath.basename(src["path"]) != old.file_name:
        raise Review("旧文件名与记录不一致")
    source = identity.account(db, old_id, old.account_name, old.drive_type, old=True)
    account = identity.account(db, aid, reader.account_name, reader.DRIVE_TYPE)
    identity.check_binding(reader, account)
    identity.check_distinct_credentials(source, account)
    epochs = source.credential_epoch, account.credential_epoch
    assert_no_protected_delete_conflicts(db, account_id=old_id, paths=[src["path"]])
    cached = target.cached(db, old_id, src["path"])
    if (not cached or cached.fid != old.fid or cached.name != old.file_name or cached.size != old.size
            or not old.size or cached.drive_type not in ("", None, source.drive_type)):
        raise Review("旧文件缓存记录缺失或已变化")
    src["source_version"] = cached.updated_at_remote.isoformat() if cached.updated_at_remote else ""
    db.expunge(source)
    db.expunge(cached)
    db.commit()
    writer = _writer(source, reader)
    new = identity.live_file(reader, dest)
    previous = identity.live_file(writer, src)
    identity.check_version(old, cached, previous)
    identity.check_pair(previous, new)
    return writer, UpgradeRecycle(old_id, aid, old, src, dest, reader, epochs, (previous, new))


def _check_lineage(db, aid, drive, item, new):
    # 常规入库允许复用标识。洗版不能用本次入库覆盖先前的冲突证据。
    key = lineage_key_hash(aid, drive, item["fid"], item["path"])
    row = db.scalar(select(target.Lineage).where(target.Lineage.lineage_key_hash == key).with_for_update())
    if not row:
        return
    digest = hash_key(drive, new["content_hash"] or "", item["size"])
    if (row.status != "active" or (row.target_path or row.origin_path) != item["path"]
            or (row.file_size and row.file_size != item["size"])
            or (row.content_hash and (not digest or (row.content_hash_algo, row.content_hash) != (digest.algo, digest.value)))):
        raise Review("新文件与已有入库记录冲突")


def _commit_target(db, plan, task_id):
    aid, item, new = plan.target_account_id, plan.dest, plan.evidence[1]
    drive = plan.reader.DRIVE_TYPE
    _check_lineage(db, aid, drive, item, new)
    cached = target.cached(db, aid, item["path"])
    if cached:
        if (cached.fid != item["fid"] or cached.size != item["size"] or cached.name != new["name"]
                or cached.drive_type not in ("", None, drive)
                or (cached.content_hash and cached.content_hash != new["content_hash"])
                or (cached.updated_at_remote and identity.timestamp(cached.updated_at_remote)
                    != identity.timestamp(new["updated_at_remote"]))):
            raise Review("新文件与目录记录冲突")
    else:
        db.add(DriveAccountLsdirCache(account_id=aid, drive_type=drive, full_path=item["path"],
            name=new["name"], fid=item["fid"], size=item["size"], parent_fid=new["parent"],
            updated_at_remote=new["updated_at_remote"], content_hash=new["content_hash"], pick_code=new["pick_code"]))
    lineage = record_ingest(db, account_id=aid, drive_type=drive, fid=item["fid"], full_path=item["path"],
        file_size=item["size"], source_kind="drama_follow", source_task_id=task_id,
        source_ref=f"task/{task_id}" if task_id else "", content_hash=new["content_hash"] or "")
    if not lineage:
        raise Review("新文件入库记录未保存")
    item["lineage_id"] = lineage.id
    db.commit()
    plan.verify_output(db, write=True)
    db.commit()


def recycle_upgrade(hook, old, aid, dest, record_outcome):
    plan = None
    simulation = True
    try:
        with session.SessionLocal() as db:
            simulation = not enabled(db)
            writer, plan = _prepare(db, old, hook.adapter, aid, dest)
            if simulation:
                hook._line("INFO: 跨账号洗版回收已关闭（dry_run / disabled），新旧文件核验通过，仅模拟，保留旧文件")
                record_outcome(False, "disabled")
                return False, dest["fid"]
            _commit_target(db, plan, hook.task_data.get("task_id"))
            result = drive_trash.trash_drive_files(db, account_id=plan.account_id, fids=[old.fid],
                dry_run=False, confirm=True, permanent=False, require_safe_trash=True, adapter_override=writer,
                path_hints={old.fid: old.full_path}, deleted_by=NATIVE_UPGRADE,
                trigger="drama_quality_upgrade", sync_strm_delete=False, upgrade_recycle=plan)
            if not result.get("ok") or result.get("trashed_count") != 1 or not plan.recorded:
                raise Review("旧文件回收未确认")
            hook._evict_upgrade_playback_cache(old.drive_type, old.full_path)
            clean_source_output(db, plan, plan.src, dest)
            db.commit()
        hook._line("OK: 旧文件已移入旧账号的回收站，已登记还原记录")
        record_outcome(True, "")
        return True, dest["fid"]
    except Exception as exc:
        review = exc if isinstance(exc, Review) else exc.__context__
        reason = str(review) if isinstance(review, Review) else "账号、文件或播放链接未通过核验"
        if isinstance(exc, target.Blocked) and str(exc).startswith(("strm_", "manifest_")):
            reason = "新播放链接未能写入或读取"
        logger.warning("跨账号洗版需核对（%s）", str(exc) if isinstance(exc, target.Blocked) else type(exc).__name__)
        prefix = "回收已关闭，仅模拟核验（dry_run / disabled）。" if simulation else ""
        action = "请检查旧账号回收站" if plan and plan.submitted else "已保留旧文件"
        hook._line(f"WARN: 跨账号洗版待人工确认（跨账号保护）。{prefix}{reason}，{action}")
        record_outcome(bool(plan and plan.recorded), "disabled" if simulation else "manual_review")
        return bool(plan and plan.recorded), dest["fid"]
