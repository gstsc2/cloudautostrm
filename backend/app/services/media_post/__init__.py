"""整理后处理链（media post-process）对外入口。

整理模块只需记住一个函数：

    from app.services.media_post import run_post_actions
    run_post_actions(db, task=task, run=run, items=items, log=log)

子模块职责：
- `strm`    生成/增量更新 .strm（包 dl302 的 `maybe_auto_generate_dl302_strm`）
- `nfo`     在 STRM 输出目录下写 Emby/Jellyfin 兼容 NFO
- `refresh` 刷新自建「外部媒体库」目标（Emby / Plex / 飞牛影视）+ 留痕
- `notify`  发整理完成通知（复用 notifications.sender.send_runtime）
- `pipeline` 按 `task.post_actions_json` 的顺序编排上面几步
"""

from __future__ import annotations

from app.services.media_post.nfo import write_nfo_for_items
from app.services.media_post.notify import notify_run
from app.services.media_post.pipeline import (
    NFO,
    NOTIFY,
    REFRESH,
    STRM,
    SUPPORTED_ACTIONS,
    parse_post_actions,
    run_post_actions,
)
from app.services.media_post.refresh import (
    refresh_all_enabled,
    refresh_target,
    refresh_target_plugin,
    test_target,
)
from app.services.media_post.strm import generate_strm

__all__ = [
    "NFO",
    "NOTIFY",
    "REFRESH",
    "STRM",
    "SUPPORTED_ACTIONS",
    "generate_strm",
    "notify_run",
    "parse_post_actions",
    "refresh_all_enabled",
    "refresh_target",
    "refresh_target_plugin",
    "run_post_actions",
    "test_target",
    "write_nfo_for_items",
]
