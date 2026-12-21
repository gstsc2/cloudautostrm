"""在筛选重试项、跳过已有文件或执行清理之前，检查完整的目标路径集合。"""

from contextlib import contextmanager
from contextvars import ContextVar
import os
import posixpath


def destination_key(path: str, *, local: bool) -> str:
    return os.path.normcase(path) if local else path.casefold()


def reserve_destination(seen: set[str], path: str, *, local: bool) -> None:
    key = destination_key(path, local=local)
    if key in seen:
        raise RuntimeError(f"多个源文件对应同一目标路径，已停止同步，请检查文件名和假后缀：{path}")
    seen.add(key)


# 原生执行器与迁移共用目录遍历。仅在当前同步任务的调用范围内应用账号和改名策略。
_native_plan: ContextVar[tuple[int | None, str] | None] = ContextVar("native_sync_plan", default=None)


@contextmanager
def native_sync_plan(account_id: int | None, fake_ext: str):
    token = _native_plan.set((account_id, fake_ext))
    try:
        yield
    finally:
        _native_plan.reset(token)


def check_native_files(adapter, files):
    plan = _native_plan.get()
    if plan is None:
        return
    from app.extensions.runtime.sync_executor_dl302 import apply_fake_ext

    account_id, fake_ext = plan
    if not account_id or getattr(adapter, "account_id", None) != account_id:
        raise RuntimeError("源网盘账号与同步任务不一致，已停止同步")
    seen = set()
    for item in files:
        rel = posixpath.normpath(item["rel"].strip("/"))
        reserve_destination(seen, apply_fake_ext(rel, fake_ext), local=False)
