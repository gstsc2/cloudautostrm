"""v2.48.0: 分网盘自适应监控整理策略注册表与单源增量状态持久化。

设计原则：
1. 默认 `monitor_mode="auto"` 按网盘/数据源协议能力自动择优，同时允许用户手动切回 `full_poll`；
2. 不伪造网盘不存在的原生事件流：无事件流的网盘（夸克/UC/123/迅雷/光鸭）诚实采用「倒序轮询 + 站内写后事件直推」；
3. 所有增量策略严格 Fail-Closed：首次建基线、手动点击扫描、每 6 小时安全全量对账或上游报错时自动退回标准全树遍历，绝不漏文件。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any

from app.core.settings import settings

logger = logging.getLogger(__name__)

VALID_MONITOR_MODES: frozenset[str] = frozenset(
    {"auto", "life_event", "local_watch", "mtime_prune", "fast_listall", "recent_poll", "full_poll"}
)
MTIME_PRUNE_MONITOR_DRIVES: frozenset[str] = frozenset({"cloud189", "cloud139", "aliyun"})
RECENT_POLL_DRIVES: frozenset[str] = frozenset({"quark", "uc", "123pan", "pan123", "xunlei", "guangya"})

# 增量策略默认每 6 小时自动执行一次全量安全对账，防止极端漏事件或外部变更遗漏
FULL_RECONCILE_INTERVAL_SECONDS = 6 * 3600


@dataclass(frozen=True, slots=True)
class ResolvedMonitorStrategy:
    strategy: str
    label: str
    hint: str
    supports_internal_hook: bool = True


_STRATEGY_META: dict[str, tuple[str, str]] = {
    "life_event": (
        "115 生活事件 + 站内直推",
        "通过 115 生活日志秒级感知上传/转存/改名/移动，无变更时 0 次扫盘（需 115 App 开启「最近操作」；注：115 离线下载不会生成生活事件，监控 /云下载 或离线目录请勾选「此目录含 115 离线下载」或使用离线磁力类型）。",
    ),
    "local_watch": (
        "本地实时监听 (inotify)",
        "基于操作系统文件事件实时感知新落盘视频并防抖触发，同时保留低频 mtime 剪枝兜底（兼容 SMB/NFS/FUSE）。",
    ),
    "mtime_prune": (
        "目录时间剪枝 + 站内直推",
        "比对目录变更时间戳跳过未改动子树（省 70%+ API 请求）；已配开放平台 Token 的阿里云盘额外启用 openFile/search 无变更短路。",
    ),
    "fast_listall": (
        "百度 listall 极速 + 站内直推",
        "非根目录监控源优先走 xpan listall 按时间倒序批量拉取整棵子树，触顶或异常自动 Fail-Closed 回退标准遍历。",
    ),
    "recent_poll": (
        "站内直推 + 定时兜底",
        "该网盘无官方事件推送；站内转存/离线完成后 8 秒自动直推定向快扫，定时轮询仅作外部上传与离线落盘兜底。",
    ),
    "full_poll": (
        "标准全树轮询",
        "每次按 poll_seconds 递归扫描监控目录并做指纹比对（兼容性最强，适合排查问题时手动指定）。",
    ),
}


_CLOUD115_OFFLINE_DIR_ROOTS: tuple[str, ...] = ("/云下载", "/离线下载", "/离线磁力", "/lixian")


def _is_115_offline_dir(dir_path: str | None) -> bool:
    """识别 115 常见离线落盘目录（/云下载、/离线下载、/lixian 及其子目录）。

    115 离线下载任务完成不会写入生活事件（behavior/detail），因此离线目录在 auto 模式下
    必须避开 life_event 改走轻量目录轮询 + 离线完成即时直推唤醒。
    """
    norm = "/" + str(dir_path or "").strip().strip("/")
    low = norm.lower()
    for root in _CLOUD115_OFFLINE_DIR_ROOTS:
        if low == root or low.startswith(root + "/"):
            return True
    return False


def _normalize_drive_type(drive_type: str | None) -> str:
    raw = str(drive_type or "").strip().lower()
    if raw in {"123", "pan123", "123pan"}:
        return "123pan"
    if raw in {"115", "cloud115", "pan115"}:
        return "115"
    if raw in {"tianyi", "189", "cloud189"}:
        return "cloud189"
    if raw in {"yidong", "mobile", "139", "cloud139"}:
        return "cloud139"
    if raw in {"alipan", "ali", "aliyun"}:
        return "aliyun"
    if raw in {"baidupan", "baidu"}:
        return "baidu"
    return raw


def resolve_monitor_strategy(
    *,
    source_type: str | None,
    drive_type: str | None,
    requested_mode: str | None = "auto",
    dir_path: str | None = None,
) -> ResolvedMonitorStrategy:
    """按监控源类型、网盘类型与用户配置解析实际生效的监控策略。"""
    stype = str(source_type or "account").strip().lower()
    dtype = _normalize_drive_type(drive_type)
    mode = str(requested_mode or "auto").strip().lower()
    if mode not in VALID_MONITOR_MODES:
        mode = "auto"

    if mode == "full_poll":
        label, hint = _STRATEGY_META["full_poll"]
        return ResolvedMonitorStrategy("full_poll", label, hint, supports_internal_hook=(stype != "local"))

    if stype == "local":
        eff = "local_watch" if mode in {"auto", "local_watch"} else "full_poll"
        label, hint = _STRATEGY_META[eff]
        return ResolvedMonitorStrategy(eff, label, hint, supports_internal_hook=False)

    # 显式模式但与当前网盘不兼容时自动安全回落到该网盘的 auto 推荐策略
    norm_dir = str(dir_path or "/").strip().rstrip("/") or "/"
    if mode != "auto":
        if mode == "life_event" and dtype == "115":
            label, hint = _STRATEGY_META["life_event"]
            return ResolvedMonitorStrategy("life_event", label, hint)
        if mode == "mtime_prune" and dtype in MTIME_PRUNE_MONITOR_DRIVES:
            label, hint = _STRATEGY_META["mtime_prune"]
            return ResolvedMonitorStrategy("mtime_prune", label, hint)
        if mode == "fast_listall" and dtype == "baidu" and norm_dir != "/":
            label, hint = _STRATEGY_META["fast_listall"]
            return ResolvedMonitorStrategy("fast_listall", label, hint)
        if mode == "recent_poll":
            label, hint = _STRATEGY_META["recent_poll"]
            return ResolvedMonitorStrategy("recent_poll", label, hint)

    if dtype == "115":
        if stype == "offline" or _is_115_offline_dir(norm_dir):
            return ResolvedMonitorStrategy(
                "recent_poll",
                "站内直推 + 定时兜底（115 离线目录避开生活事件）",
                "115 离线下载不会生成生活事件；离线目录自动改走站内直推 + 定时兜底，避免漏检或等待 6 小时全量对账。",
            )
        label, hint = _STRATEGY_META["life_event"]
        return ResolvedMonitorStrategy("life_event", label, hint)
    if dtype in MTIME_PRUNE_MONITOR_DRIVES:
        label, hint = _STRATEGY_META["mtime_prune"]
        return ResolvedMonitorStrategy("mtime_prune", label, hint)
    if dtype == "baidu" and norm_dir != "/":
        label, hint = _STRATEGY_META["fast_listall"]
        return ResolvedMonitorStrategy("fast_listall", label, hint)
    if dtype in RECENT_POLL_DRIVES or dtype == "baidu":
        label, hint = _STRATEGY_META["recent_poll"]
        return ResolvedMonitorStrategy("recent_poll", label, hint)

    label, hint = _STRATEGY_META["full_poll"]
    return ResolvedMonitorStrategy("full_poll", label, hint)


def _state_file_path(source_id: int) -> Path:
    return Path(settings.resolved_app_data_dir) / "cache" / "monitor_organize" / f"source_{int(source_id)}_strategy_state.json"


def load_source_strategy_state(source_id: int) -> dict[str, Any]:
    path = _state_file_path(source_id)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("monitor strategy state read skipped source_id=%s err=%s", source_id, exc)
        return {}


def save_source_strategy_state(source_id: int, state: dict[str, Any]) -> None:
    path = _state_file_path(source_id)
    path.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    payload = dict(state or {})
    payload["source_id"] = int(source_id)
    payload["updated_at"] = int(time.time())
    stream = tempfile.NamedTemporaryFile(  # media-fs-perm: allowed-private-data
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False,
    )
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def delete_source_strategy_state(source_id: int) -> None:
    path = _state_file_path(source_id)
    try:
        if path.exists():
            path.unlink()
    except OSError as exc:
        logger.debug("monitor strategy state delete ignored source_id=%s err=%s", source_id, exc)


def needs_full_reconcile(state: dict[str, Any], *, now_ts: int | None = None) -> bool:
    cur = int(now_ts if now_ts is not None else time.time())
    last_full = int(state.get("last_full_reconcile_ts") or 0)
    if last_full <= 0:
        return True
    return (cur - last_full) >= FULL_RECONCILE_INTERVAL_SECONDS
