"""Library migrations retire only verified file pairs, never the source directory."""

from hashlib import sha256

from sqlalchemy.orm import Session

from app.services.media_lineage.store import record_ingest
from app.services.storage_mutation_envelope import resume_envelope, stage_envelope


def retire_migrated_files(db, job_id, source, target, pairs, *, total):
    if not pairs or len(pairs) != total:
        raise RuntimeError("存在跳过或未核验的文件，已保留源文件")
    keys = []
    for src, destination in pairs:
        key = sha256(f"library:{job_id}:{destination['path']}".encode()).hexdigest()
        record = record_ingest(db, account_id=target.id, drive_type=target.drive_type,
            fid=destination["fid"], full_path=destination["path"], file_size=destination["size"],
            source_kind="library_migrate", source_task_id=job_id)
        if not record:
            raise RuntimeError("目标入库记录未提交，已保留源文件")
        stage_envelope(db, operation_id=key, source_kind="library_migrate", account_id=source.id,
            target_account_id=target.id, created=dict(destination, lineage_id=record.id), removed=src)
        keys.append(key)
    db.commit()
    done = retry = 0
    for key in keys:
        with Session(db.get_bind()) as worker:
            state = resume_envelope(worker, key)
        done += int(state in {"source_retired", "completed"})
        retry += int(state == "source_retired")
    return {"ok": done == total, "retired": done, "pending": total - done, "cache_pending": retry}
