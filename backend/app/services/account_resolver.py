"""v2.26.0：统一的「拿到一个可写适配器」解析器。

背景：`renumber`（v2.25.2）和删除管线（v2.26.0）都需要「一定登录好、可写」的适配器。
此前各处自己拼 `DatabaseAccountManager` + `get_adapter_for_task`，参数一不一致就报
「取不到网盘账号适配器」，且事务里做网络登录会拉长写锁持有时间（R2-65 的教训）。

本模块只做三件事：
1. 指定账号名 → 精确取；取不到再按任务规格回落；
2. 未指定 → 取默认账号（is_default），没有再取同类型第一个；
3. 先 `db.commit()` 释放事务，再 `init()` 登录（网络 I/O 不占写锁）。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.extensions.runtime.account_manager import DatabaseAccountManager

logger = logging.getLogger(__name__)


def resolve_write_adapter(
    db: Session,
    account_name: str = "",
    *,
    prefer_drive_type: str = "",
) -> tuple[Any, str]:
    """返回 (adapter, 实际使用的账号名)。失败抛 400，带可读原因。"""
    if not isinstance(account_name, str) and hasattr(account_name, "name"):
        if not prefer_drive_type and hasattr(account_name, "drive_type"):
            prefer_drive_type = str(getattr(account_name, "drive_type", "") or "")
        account_name = str(getattr(account_name, "name", "") or "")
    name = str(account_name or "").strip()
    factory = None
    try:
        mgr = DatabaseAccountManager(db, no_login=True)
        factory = getattr(mgr, "manager", None)
    except Exception as exc:  # 账号表读不出来基本都是配置问题
        logger.warning("加载网盘账号失败: %s", exc)
        raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", f"加载网盘账号失败：{exc}") from exc

    adapter = None
    resolved = name
    if name:
        if factory is not None:
            try:
                adapter = factory.get_adapter(name)
            except Exception:
                adapter = None
        if adapter is None:
            spec = {"account_name": name, "drive_type": str(prefer_drive_type or "")}
            try:
                adapter = mgr.get_adapter_for_task(spec, allow_inactive=True)
            except Exception:
                adapter = None
    else:
        adapter = mgr.get_default_adapter() if factory is not None else None
        resolved = str(getattr(adapter, "account_name", "") or getattr(adapter, "name", "") or "")

    if adapter is None:
        label = resolved or "默认账号"
        raise bad_request(
            "DRIVE_ACCOUNT_UNAVAILABLE",
            f"取不到可用的网盘账号：{label}（请确认账号存在、已启用且已登录）",
        )

    # 关键顺序：先提交释放写锁，再登录（网络 I/O 不进事务）
    try:
        db.commit()
    except Exception:  # pragma: no cover - 提交失败说明上游有问题，交给调用方处理
        db.rollback()

    if not bool(getattr(adapter, "is_active", True)):
        try:
            adapter.init()
        except Exception as exc:
            raise bad_request(
                "DRIVE_ACCOUNT_INIT_FAILED",
                f"网盘账号登录失败：{resolved}（{exc}）",
            ) from exc
    return adapter, resolved or str(getattr(adapter, "account_name", "") or "")


__all__ = ["resolve_write_adapter"]
