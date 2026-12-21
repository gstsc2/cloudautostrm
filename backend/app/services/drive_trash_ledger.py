"""软删隔离区记录与原生回收站凭据分流，原生记录绝不能触发第二次删除或反向移动。"""

from datetime import datetime, timezone
import logging
import posixpath

from sqlalchemy import select, update

from app.models.soft_delete_item import SoftDeleteItem

NATIVE_UPGRADE = "drama_cross_account_upgrade"


def isolated_items(account_id=None):
    stmt = select(SoftDeleteItem).where(
        SoftDeleteItem.deleted_by != NATIVE_UPGRADE,
        SoftDeleteItem.restored_at.is_(None),
        SoftDeleteItem.purged_at.is_(None),
    )
    if account_id is not None:
        stmt = stmt.where(SoftDeleteItem.account_id == int(account_id))
    return stmt


def expired_items(db, now, account_id):
    stmt = isolated_items(account_id).where(SoftDeleteItem.purge_after <= now)
    return list(db.scalars(stmt.order_by(SoftDeleteItem.account_id, SoftDeleteItem.id)))


def mark_restored(db, account_id, before, restored, adapter):
    """115 的回收站记录号可能与原文件标识不同。同名同大小只用于筛选，销账前必须读回原文件。"""
    from app.services.drama_upgrade_identity import live_file

    matches = [item for item in before or [] if isinstance(item, dict)
               and str(item.get("record_id") or item.get("id") or item.get("fid")) in restored]
    fids = {str(item["fid"]) for item in matches if item.get("fid")}
    names = {(str(item.get("file_name") or ""), item["size"]) for item in matches
             if type(item.get("size")) is int and item["size"] > 0}
    item = SoftDeleteItem
    active = (item.account_id == account_id, item.deleted_by == NATIVE_UPGRADE,
              item.restored_at.is_(None), item.purged_at.is_(None))
    candidates = db.execute(select(item.id, item.fid, item.src_path, item.size).where(
        *active, item.fid.in_(fids) | item.size.in_([size for _, size in names]))).all()
    if not candidates:
        return
    db.commit()
    verified = []
    for key, fid, path, size in candidates:
        if fid not in fids and (posixpath.basename(path), size) not in names:
            continue
        try:
            live_file(adapter, dict(fid=fid, path=path, size=size))
        except Exception as exc:
            logging.getLogger(__name__).warning("还原后未核实原文件，保留回收记录（%s）", type(exc).__name__)
        else:
            verified.append(key)
    if verified:
        db.execute(update(item).where(*active, item.id.in_(verified)).values(restored_at=datetime.now(timezone.utc)))
