"""F-149 / R2-156：存量库「每文件一集」一次性重编号（产品版）。

背景：综艺「同一期的多个版本（原版/沉浸版/加更版/抢鲜版、上/下分段）」早期共用同一个
集号，导致 Emby 把它们当成「同一集的多个版本」合并显示（36 个文件只剩 7 集）。
本模块把同一目录内同季的文件按「期号 → 上/下 → 版本」排序后重编 E01..E0N，
默认 dry_run（只预览不改），幂等（已经是目标命名时 changed=0）。

设计约束：
- 只改名，不移动、不删除、不改目录结构；
- 只处理同一目录内的文件（跨目录不合并，避免误伤）；
- 返回体给出每一处的 old→new 便于人工核对；
- 失败逐条记录，不中断整批。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from sqlalchemy.orm import Session

from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.services.monitor_organize import applier

logger = logging.getLogger(__name__)

# 已带 SxxExx 的文件才参与重编（其它命名交给人）
_SE_RE = re.compile(r"^(?P<prefix>.*?)[\s._-]*[Ss](?P<season>\d{1,2})[\s._-]*[Ee](?P<ep>\d{1,4})(?P<tail>.*?)(?P<ext>\.[A-Za-z0-9]{2,5})$")
_PERIOD_CN_RE = re.compile(r"第\s*(\d{1,4})\s*期")
_PERIOD_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})[.\-_月](\d{1,2})(?:日)?(?!\d)")
# 同一「期」内多版本的排序（与 v2.25.1 人工整库时的口径一致）：
#   有上/下的期：上正片 → 上·沉浸 → 中正片 → 中·沉浸 → 下正片 → 下·沉浸 → 抢鲜 → 加更
#   无上/下的期：正片 → 沉浸 → 抢鲜 → 加更 → 未删减 → 加长版
_RANK_WITH_PARTS = {
    ("上", ""): 0,
    ("上", "沉浸版"): 1,
    ("中", ""): 2,
    ("中", "沉浸版"): 3,
    ("下", ""): 4,
    ("下", "沉浸版"): 5,
    ("", "抢鲜版"): 6,
    ("", "加更版"): 7,
}
_RANK_NO_PARTS = {"": 0, "沉浸版": 1, "抢鲜版": 2, "加更版": 3, "未删减": 4, "加长版": 5}
_VARIANT_TOKENS = ("抢鲜版", "加更版", "沉浸版", "未删减", "加长版")


def _variant_rank(period_items: list[dict[str, Any]], item: dict[str, Any]) -> int:
    """按「该期是否存在上/下分段」决定版本档位，避免抢鲜/加更插到上/下之前。"""
    has_parts = any(x["part"] for x in period_items)
    if has_parts:
        if item["part"]:
            rank = _RANK_WITH_PARTS.get((item["part"], item["variant"]))
            if rank is not None:
                return rank
            # 未覆盖的组合（如「上·抢鲜版」）排在该分段正片之后
            return {"上": 0, "中": 2, "下": 4}.get(item["part"], 6)
        # 同一期里的「整期」文件（无上/下）排在所有分段之后
        return {("", ""): 6, ("", "沉浸版"): 7, ("", "抢鲜版"): 8, ("", "加更版"): 9}.get(
            (item["part"], item["variant"]), 9
        )
    return _RANK_NO_PARTS.get(item["variant"], 9)
_VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv", ".rmvb", ".webm", ".iso"}


def _entries_from_ls(raw: Any) -> list[dict[str, Any]]:
    """把各驱动 ls_dir 的返回统一成 [{fid,name,is_dir}]。"""
    out: list[dict[str, Any]] = []
    items: Any = []
    if isinstance(raw, dict):
        data = raw.get("data")
        if isinstance(data, dict):
            items = data.get("list") or data.get("items") or data.get("files") or []
        elif isinstance(data, list):
            items = data
        if not items and isinstance(raw.get("list"), list):
            items = raw.get("list")
    elif isinstance(raw, list):
        items = raw
    for it in items or []:
        if not isinstance(it, dict):
            continue
        fid = it.get("fid") or it.get("file_id") or it.get("fs_id") or it.get("id") or it.get("fileId")
        name = it.get("file_name") or it.get("name") or it.get("server_filename") or it.get("filename") or ""
        is_dir = it.get("dir") or it.get("is_dir") or it.get("isDir") or it.get("isdir") or (str(it.get("file_type") or "") in ("0", "dir"))
        if not fid:
            continue
        out.append({"fid": str(fid), "name": str(name), "is_dir": bool(is_dir)})
    return out


def _period_of(name: str) -> int:
    m = _PERIOD_CN_RE.search(name)
    if m:
        return int(m.group(1))  # 正则保证是纯数字，不会抛
    m = _PERIOD_DATE_RE.search(name)
    if m:
        return int(m.group(1)) * 100 + int(m.group(2))
    return 0


def _variant_of(name: str) -> str:
    for token in _VARIANT_TOKENS:
        if token and token in name:
            return token
    return ""


def _part_of(name: str) -> str:
    for token in ("上", "中", "下"):
        if token in name:
            return token
    return ""


def _plan_dir(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """单个目录内的重编号计划。files: [{fid,name}]；返回 [{fid,old,new,changed}]。"""
    parsed: list[dict[str, Any]] = []
    for item in files:
        name = item["name"]
        ext = os.path.splitext(name)[1].lower()
        if ext not in _VIDEO_EXTS:
            continue
        m = _SE_RE.match(name)
        if not m:
            continue
        parsed.append(
            {
                "fid": item["fid"],
                "old": name,
                "season": int(m.group("season")),
                "ep": int(m.group("ep")),
                "prefix": m.group("prefix").strip(" ._-") or "video",
                "tail": m.group("tail"),
                "ext": m.group("ext"),
                "period": _period_of(name),
                "part": _part_of(name),
                "variant": _variant_of(name),
            }
        )
    plan: list[dict[str, Any]] = []
    by_season: dict[int, list[dict[str, Any]]] = {}
    for item in parsed:
        by_season.setdefault(item["season"], []).append(item)
    for season, group in by_season.items():
        if len(group) < 2:
            for item in group:
                plan.append({"fid": item["fid"], "old": item["old"], "new": item["old"], "changed": False, "reason": "同季只有一个文件，跳过"})
            continue
        by_period: dict[Any, list[dict[str, Any]]] = {}
        for item in group:
            by_period.setdefault(item["period"], []).append(item)
        # 文件名里已无「期号」时（多半是之前已重编过一次），按现有集号排 = 幂等，
        # 否则会把已规整的库再洗一遍（v2.25.3 自测踩到）。
        has_period = any(x["period"] for x in group)
        if has_period:
            ordered = sorted(
                group,
                key=lambda x: (
                    x["period"],
                    _variant_rank(by_period.get(x["period"], [x]), x),
                    x["old"],
                ),
            )
        else:
            ordered = sorted(group, key=lambda x: (x["ep"], _variant_rank(group, x), x["old"]))
        for idx, item in enumerate(ordered, start=1):
            new_name = f"{item['prefix']}.S{season:02d}E{idx:02d}{item['tail']}{item['ext']}"
            if not has_period and idx == item["ep"]:
                new_name = item["old"]
            plan.append(
                {
                    "fid": item["fid"],
                    "old": item["old"],
                    "new": new_name,
                    "changed": new_name != item["old"],
                    "reason": "",
                }
            )
    return plan


def renumber_variety(
    db: Session,
    *,
    root: str,
    account_name: str = "",
    dry_run: bool = True,
    max_depth: int = 5,
    max_dirs: int = 200,
    stop_after: int = 0,
) -> dict[str, Any]:
    """扫描 root 下的目录，对「同目录同季 ≥2 个 SxxExx 文件」按 (期号, 上/下, 版本) 重编集号。

    dry_run=True（默认）只返回预览，不调用 rename。
    """
    root = str(root or "").strip()
    if not root:
        raise ValueError("root 不能为空")
    name = (account_name or "").strip()
    mgr = DatabaseAccountManager(db, no_login=True)
    if name:
        adapter = mgr.get_adapter(name) or mgr.get_adapter_for_task({"account_name": name}, allow_inactive=True)
        if adapter is None:
            raise RuntimeError(f"账号不存在或未启用：{name}")
    else:
        # 未指定账号：用默认账号（多个同类型账号时按 priority/is_default 取第一个）
        adapter = mgr.manager.get_default_adapter()
        if adapter is None:
            raise RuntimeError("没有可用的默认网盘账号，请先在「网盘账号」里启用一个")
    resolved = str(getattr(adapter, "account_name", "") or name or "")
    try:
        db.commit()  # 事务内不做网络 I/O
    except Exception:
        db.rollback()
    if not getattr(adapter, "is_active", False):
        adapter.init()  # 网络 I/O 放在 commit 之后
    if not getattr(adapter, "is_active", False):
        raise RuntimeError(
            f"网盘账号登录失败：{resolved}（{getattr(adapter, 'last_init_error', '') or '原因未知'}）"
        )

    root_fid = applier.path_to_fid(adapter, root)
    if not root_fid:
        raise RuntimeError(f"目录不存在或不可访问：{root}")

    dirs_scanned = 0
    files_seen = 0
    changed = 0
    skipped = 0
    failed = 0
    items: list[dict[str, Any]] = []

    queue: list[tuple[str, str, int]] = [(root_fid, root, 0)]
    while queue and dirs_scanned < max_dirs:
        fid, path, depth = queue.pop(0)
        dirs_scanned += 1
        try:
            entries = _entries_from_ls(adapter.ls_dir(fid))
        except Exception as exc:  # noqa: BLE001 网盘侧异常逐目录跳过
            logger.warning("renumber: 列目录失败 path=%s err=%s", path, exc)
            failed += 1
            continue
        sub_dirs = [e for e in entries if e["is_dir"]]
        plain_files = [{"fid": e["fid"], "name": e["name"]} for e in entries if not e["is_dir"]]
        files_seen += len(plain_files)
        plan = _plan_dir(plain_files)
        for row in plan:
            if not row["changed"]:
                skipped += 1
                continue
            target = applier.norm_join(path, row["new"])
            entry = {"dir": path, "old": row["old"], "new": row["new"], "fid": row["fid"], "dst_path": target}
            if dry_run:
                items.append(entry)
                changed += 1
                continue
            try:
                res = adapter.rename(row["fid"], row["new"]) or {}
                code = res.get("code") if isinstance(res, dict) else 0
                if code not in (None, 0, "0"):
                    entry["error"] = str(res.get("message") or res)[:200]
                    failed += 1
                else:
                    changed += 1
            except Exception as exc:  # noqa: BLE001 单条失败不影响整批
                entry["error"] = str(exc)[:200]
                failed += 1
            items.append(entry)
            if stop_after and (changed + failed) >= stop_after:
                break
        if depth < max_depth:
            for sub in sub_dirs:
                queue.append((sub["fid"], applier.norm_join(path, sub["name"]), depth + 1))
        if stop_after and (changed + failed) >= stop_after:
            break

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "root": root,
        "account_name": resolved,
        "dirs_scanned": dirs_scanned,
        "files_seen": files_seen,
        "changed": changed,
        "skipped": skipped,
        "failed": failed,
        "items": items[:500],
    }
