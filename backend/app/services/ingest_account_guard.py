"""写锁内复核实际使用的适配器及其账号代次。"""
from contextlib import contextmanager

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.models.drive_account import DriveAccount
from app.services.drive_account_roles import get_account_role, is_non_ingest_role


class IngestAccountError(RuntimeError):
    pass


def verify_ingest_account(db, adapter, name, drive, generation, *, allow_no_login=False):
    row = db.scalar(select(DriveAccount).where(DriveAccount.name == name).execution_options(populate_existing=True))
    actual_drive = str(getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
    if actual_drive == "189":
        actual_drive = "cloud189"
    if (not name or row is None or not row.enabled or row.name != name or row.drive_type != drive
            or getattr(adapter, "account_name", None) != name or actual_drive != drive
            or (not allow_no_login and getattr(adapter, "no_login", False))):
        raise IngestAccountError("账号已停用或与当前网盘不匹配，请重新选择账号。")
    # 离线适配器由工厂显式绑定代次，不能用当前数据库值补全缺失的身份。
    if (getattr(adapter, "account_id", None if allow_no_login else row.id) != row.id
            or getattr(adapter, "credential_epoch", None if allow_no_login else row.credential_epoch) != row.credential_epoch
            or generation is not None and generation != (row.id, row.credential_epoch)):
        raise IngestAccountError("账号或登录信息已更改，与当前账号不匹配，请重新运行。")
    if is_non_ingest_role(get_account_role(row)) or is_non_ingest_role(get_account_role(adapter)):
        raise IngestAccountError(f"账号「{name}」没有入库权限，已停止操作。")
    if row.runtime_status in {"inactive", "disabled", "error"}:
        raise IngestAccountError(f"账号「{name}」登录失效，请重新登录。")
    return int(row.id)


def recheck_bound_account(db, adapter, name, drive, generation, *, allow_no_login=False):
    # 内存 SQLite 只有一条物理连接，加入外层事务以免短会话关闭时回滚调用方。
    bind = db.get_bind()
    if bind.dialect.name == "sqlite" and getattr(bind, "url", None) and bind.url.database in (None, "", ":memory:"):
        bind = db.connection()
    with Session(bind=bind, autoflush=False) as fresh:
        return verify_ingest_account(fresh, adapter, name, drive, generation, allow_no_login=allow_no_login)


@contextmanager
def acquire_offline_write(db, account, adapter, *, path, owner):
    """离线适配器跳过登录探测。等锁前固定身份，持锁后按原库中最新提交的账号复核。"""
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

    name, drive = account.name, account.drive_type
    generation = (account.id, account.credential_epoch)
    with acquire_account_write(normalize_account_key(name), paths=[path], owner=owner, wait_seconds=60.0):
        try:
            recheck_bound_account(db, adapter, name, drive, generation, allow_no_login=True)
        except IngestAccountError as exc:
            raise bad_request("OFFLINE_ACCOUNT_REQUIRED", str(exc)) from exc
        yield
