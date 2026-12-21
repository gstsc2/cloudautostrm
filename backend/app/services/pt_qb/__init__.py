"""Optional PT and qBittorrent integration."""

from app.core.errors import bad_request
from app.db.session import session_scope
from app.services import pro_engine_bridge
from app.services.builtin_extensions import is_builtin_module_enabled


def is_pt_qb_enabled():
    with session_scope(auto_commit=False) as db:
        return is_builtin_module_enabled(db, "pt_qb")


def require_enabled():
    pro_engine_bridge.require_pro("PT 下载与保种属于 Pro 进阶能力，请在『设置 → 授权与版本』激活授权后使用")
    if not is_pt_qb_enabled():
        raise bad_request("PT_QB_PLUGIN_DISABLED", "请先在插件扩展中启用 PT 下载与保种")
