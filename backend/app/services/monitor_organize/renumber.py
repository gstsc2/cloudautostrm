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

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
import os
import re
import threading
import time
import uuid
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.services.monitor_organize import applier, episode_seq, identify

logger = logging.getLogger(__name__)

RENUMBER_STRATEGIES = ("sequential", "slot")

_RENUMBER_LOCK = threading.Lock()
_RENUMBER_JOBS: dict[str, dict[str, Any]] = {}
_RENUMBER_CANCEL_EVENTS: dict[str, threading.Event] = {}
_RENUMBER_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="variety-renumber")
_MAX_RETAINED_RENUMBER_JOBS = 30

# 已带 SxxExx 的文件才参与重编（支持 1–6 位集号，兼容 Emby 槽位如 S01E0301 / S01E112601）
_SE_RE = re.compile(r"^(?P<prefix>.*?)[\s._-]*[Ss](?P<season>\d{1,2})[\s._-]*[Ee](?P<ep>\d{1,6})(?P<tail>.*?)(?P<ext>\.[A-Za-z0-9]{2,5})$")
_PERIOD_CN_RE = re.compile(r"第\s*(\d{1,4})\s*期")
_PERIOD_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})[.\-_月](\d{1,2})(?:日)?(?!\d)")
# 同一「期」内多版本的排序（与 v2.25.1 人工整库时的口径一致）：
#   有上/下的期：上正片 → 上·沉浸 → 中正片 → 中·沉浸 → 下正片 → 下·沉浸 → 抢先/抢鲜 → 加更
#   无上/下的期：正片 → 沉浸 → 抢先/抢鲜 → 加更 → 未删减 → 加长版
_RANK_WITH_PARTS = {
    ("上", ""): 0,
    ("上", "沉浸版"): 1,
    ("中", ""): 2,
    ("中", "沉浸版"): 3,
    ("下", ""): 4,
    ("下", "沉浸版"): 5,
    ("", "抢先版"): 6,
    ("", "抢鲜版"): 6,
    ("", "加更版"): 7,
}
_RANK_NO_PARTS = {"": 0, "沉浸版": 1, "抢先版": 2, "抢鲜版": 2, "加更版": 3, "未删减": 4, "加长版": 5}
_VARIANT_TOKENS = (
    "抢先版", "抢鲜版", "加更版", "沉浸版", "纯享版", "会员版", "超前版",
    "未删减", "加长版", "完整版", "导演剪辑版", "未播版", "舞台版",
    "加料版", "惊喜版", "彩蛋版", "精简版", "花絮版", "先导片",
)


def _variant_rank(period_items: list[dict[str, Any]], item: dict[str, Any]) -> int:
    """按「该期是否存在上/下分段」决定版本档位，避免抢先/抢鲜/加更插到上/下之前。"""
    has_parts = any(x["part"] for x in period_items)
    if has_parts:
        if item["part"]:
            rank = _RANK_WITH_PARTS.get((item["part"], item["variant"]))
            if rank is not None:
                return rank
            # 未覆盖的组合（如「上·抢鲜版」）排在该分段正片之后
            return {"上": 0, "中": 2, "下": 4}.get(item["part"], 6)
        # 同一期里的「整期」文件（无上/下）排在所有分段之后
        return {("", ""): 6, ("", "沉浸版"): 7, ("", "抢先版"): 8, ("", "抢鲜版"): 8, ("", "加更版"): 9}.get(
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


_SEASON_DIR_RE = re.compile(r"^(?:Season\s*\d{1,2}|S\d{1,2}|Specials)$", re.IGNORECASE)


def _derive_specials_dir(cur_dir: str) -> str:
    """推导当前目录对应的 Emby 特别篇目录 `Season 00`（若本身已在 `Season XX` 则取同级 `../Season 00`，否则取 `<cur_dir>/Season 00`）。"""
    clean = "/" + str(cur_dir or "").strip().replace("\\", "/").strip("/")
    base = clean.rsplit("/", 1)[-1] if clean != "/" else ""
    if base.lower() in ("season 00", "season 0", "s00", "specials"):
        return clean
    if _SEASON_DIR_RE.match(base) and "/" in clean.lstrip("/"):
        parent = clean.rsplit("/", 1)[0] or "/"
        return applier.norm_join(parent, "Season 00")
    return applier.norm_join(clean, "Season 00")


def _plan_dir(
    files: list[dict[str, Any]],
    *,
    strategy: str = "sequential",
    extra_policy: str = "same_season",
    extra_keywords: list[str] | None = None,
    cur_dir: str = "",
) -> list[dict[str, Any]]:
    """单个目录内的重编号计划。files: [{fid,name}]；返回 [{fid,old,new,changed,excluded,move_to_specials,target_dir,reason}]。

    strategy:
      - "sequential": 历史连续重编（S01E01..E0N）
      - "slot": Emby 综艺槽位重编（期号×100 + 档位偏移，如 S01E0301/0310/0330/0340，普通剧集保持原样）
    extra_policy (Issue #4):
      - "same_season": 默认，加更/衍生留在同季
      - "season00": 将命中的加更/衍生版本单独归入同作品下的 `Season 00` 并编为 `S00E...`
      - "exclude": 命中加更/衍生版本跳过不重编并标记 `excluded=True`
    """
    eff_extra_policy = episode_seq.normalize_variety_extra_policy(extra_policy)
    eff_extra_kws = episode_seq.normalize_variety_extra_keywords(extra_keywords)
    in_specials_dir = bool(
        cur_dir
        and str(cur_dir).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
        in ("season 00", "season 0", "s00", "specials")
    )
    specials_dir = _derive_specials_dir(cur_dir) if cur_dir else ""

    parsed: list[dict[str, Any]] = []
    for item in files:
        name = item["name"]
        ext = os.path.splitext(name)[1].lower()
        if ext not in _VIDEO_EXTS:
            continue
        m = _SE_RE.match(name)
        if not m:
            continue
        vtags = identify.parse_variety_tags(name)
        variant_val = vtags["version_tag"] or _variant_of(name)
        is_extra_hit, matched_extra_kw = episode_seq.is_variety_extra_file(
            name,
            version_tag=variant_val,
            extra_keywords=eff_extra_kws,
        )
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
                "period_no": vtags["period_no"],
                "date_period": vtags["date_period"],
                "part": vtags["part"] or _part_of(name),
                "variant": variant_val,
                "is_variety_tagged": bool(vtags["is_variety_tagged"] or is_extra_hit),
                "is_extra": bool(is_extra_hit),
                "extra_keyword": matched_extra_kw,
            }
        )
    plan: list[dict[str, Any]] = []

    # 1) 处理 extra_policy == "exclude"：命中的加更/衍生文件明确标为 excluded 跳过，不参与主季顺延
    active_parsed: list[dict[str, Any]] = []
    specials_group: list[dict[str, Any]] = []
    for item in parsed:
        if item["is_extra"] and eff_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_EXCLUDE:
            plan.append(
                {
                    "fid": item["fid"],
                    "old": item["old"],
                    "new": item["old"],
                    "changed": False,
                    "excluded": True,
                    "move_to_specials": False,
                    "target_dir": cur_dir or None,
                    "reason": f"按加更/衍生策略排除跳过（命中：{item['extra_keyword']}）",
                }
            )
            continue
        if item["is_extra"] and eff_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_SEASON00:
            specials_group.append(item)
            continue
        active_parsed.append(item)

    # 2) 处理 extra_policy == "season00"：统一编入 S00 并归入同作品下 Season 00
    if specials_group:
        used_s00_slots: set[int] = set()
        ordered_sp = sorted(specials_group, key=lambda x: (x["period"], x["ep"], x["old"]))
        for idx_sp, item in enumerate(ordered_sp, start=1):
            if strategy == "slot":
                pno = item["period_no"]
                if pno is None and item["date_period"] is None and 0 < item["ep"] < 100:
                    pno = item["ep"]
                slot = episode_seq.compute_variety_slot_episode(
                    period_no=pno,
                    date_period=item["date_period"],
                    part=item["part"],
                    version_tag=item["variant"],
                )
                if slot is None:
                    slot = idx_sp
                while slot in used_s00_slots:
                    slot += 1
                used_s00_slots.add(slot)
                new_name = f"{item['prefix']}.S00E{slot:04d}{item['tail']}{item['ext']}"
            else:
                new_name = f"{item['prefix']}.S00E{idx_sp:02d}{item['tail']}{item['ext']}"
            need_move = bool(specials_dir) and (not in_specials_dir) and (specials_dir != cur_dir)
            changed_flag = (new_name != item["old"]) or need_move
            plan.append(
                {
                    "fid": item["fid"],
                    "old": item["old"],
                    "new": new_name,
                    "changed": changed_flag,
                    "excluded": False,
                    "move_to_specials": need_move,
                    "target_dir": specials_dir if need_move else (cur_dir or None),
                    "reason": f"归入 Season 00 特别篇（命中：{item['extra_keyword']}）",
                }
            )

    by_season: dict[int, list[dict[str, Any]]] = {}
    for item in active_parsed:
        by_season.setdefault(item["season"], []).append(item)

    for season, group in by_season.items():
        if strategy == "slot":
            used_slots: set[int] = set()
            ordered = sorted(group, key=lambda x: (x["period"], x["ep"], x["old"]))
            for item in ordered:
                if not item["is_variety_tagged"]:
                    plan.append(
                        {
                            "fid": item["fid"],
                            "old": item["old"],
                            "new": item["old"],
                            "changed": False,
                            "reason": "无综艺期号/分段/版本特征，保持原样",
                        }
                    )
                    continue
                pno = item["period_no"]
                # 若文件名仅带分段/版本词而无显式「第N期」，回退用原 SxxExx（1..99）作期号
                if pno is None and item["date_period"] is None and 0 < item["ep"] < 100:
                    pno = item["ep"]
                slot = episode_seq.compute_variety_slot_episode(
                    period_no=pno,
                    date_period=item["date_period"],
                    part=item["part"],
                    version_tag=item["variant"],
                )
                if slot is None:
                    plan.append(
                        {
                            "fid": item["fid"],
                            "old": item["old"],
                            "new": item["old"],
                            "changed": False,
                            "reason": "无法推导槽位集号，跳过",
                        }
                    )
                    continue
                while slot in used_slots:
                    slot += 1
                used_slots.add(slot)
                new_name = f"{item['prefix']}.S{season:02d}E{slot:04d}{item['tail']}{item['ext']}"
                plan.append(
                    {
                        "fid": item["fid"],
                        "old": item["old"],
                        "new": new_name,
                        "changed": new_name != item["old"],
                        "reason": "",
                    }
                )
            continue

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
    strategy: str = "sequential",
    extra_policy: str = "same_season",
    extra_keywords: list[str] | None = None,
    max_depth: int = 5,
    max_dirs: int = 200,
    stop_after: int = 0,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """扫描 root 下的目录，对存量综艺文件按 sequential / slot 重编，并支持加更/衍生版归入 Season 00 或排除跳过。

    dry_run=True（默认）只返回预览，不动网盘。
    支持 progress_cb 实时汇报阶段/done/total/当前文件与 cancel_event 安全中止。
    """
    root = str(root or "").strip()
    if not root:
        raise ValueError("root 不能为空")
    strat = str(strategy or "sequential").strip().lower()
    if strat not in RENUMBER_STRATEGIES:
        raise ValueError(f"不支持的重编策略：{strategy}（可选 {'/'.join(RENUMBER_STRATEGIES)}）")
    raw_ep = str(extra_policy or "same_season").strip().lower()
    if raw_ep not in episode_seq.VARIETY_EXTRA_POLICIES:
        raise ValueError(f"不支持的加更版策略：{extra_policy}（可选 {'/'.join(episode_seq.VARIETY_EXTRA_POLICIES)}）")
    eff_extra_policy = raw_ep
    eff_extra_kws = episode_seq.normalize_variety_extra_keywords(extra_keywords)

    def _emit(payload: dict[str, Any]) -> None:
        if progress_cb is not None:
            try:
                progress_cb(payload)
            except Exception as cb_exc:  # noqa: BLE001 进度回调异常不影响主流程
                logger.debug("renumber progress_cb error: %s", cb_exc)

    _emit({"stage": "init", "done": 0, "total": 0, "current_file": "", "message": "正在初始化网盘账号连接..."})

    name = (account_name or "").strip()
    mgr = DatabaseAccountManager(db, no_login=True)
    if name:
        adapter = mgr.manager.get_adapter(name) or mgr.get_adapter_for_task({"account_name": name}, allow_inactive=True)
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

    _emit({"stage": "scan", "done": 0, "total": 0, "current_file": root, "message": f"正在定位网盘目录：{root}"})
    root_fid = applier.path_to_fid(adapter, root)
    if not root_fid:
        raise RuntimeError(f"目录不存在或不可访问：{root}")

    dirs_scanned = 0
    files_seen = 0
    changed = 0
    moved_to_specials = 0
    excluded_count = 0
    skipped = 0
    failed = 0
    cancelled = False
    pending: list[dict[str, Any]] = []
    excluded_items: list[dict[str, Any]] = []

    # 阶段 1：扫描目录并计算待改名/移入 Season 00 计划
    queue: list[tuple[str, str, int]] = [(root_fid, root, 0)]
    while queue and dirs_scanned < max_dirs:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        fid, path, depth = queue.pop(0)
        dirs_scanned += 1
        _emit(
            {
                "stage": "scan",
                "done": dirs_scanned,
                "total": 0,
                "current_file": path,
                "dirs_scanned": dirs_scanned,
                "files_seen": files_seen,
                "skipped": skipped,
                "failed": failed,
                "message": f"正在扫描目录 ({dirs_scanned})：{path}（已发现待处理 {len(pending)} 个）",
            }
        )
        try:
            entries = _entries_from_ls(adapter.ls_dir(fid))
        except Exception as exc:  # noqa: BLE001 网盘侧异常逐目录跳过
            logger.warning("renumber: 列目录失败 path=%s err=%s", path, exc)
            failed += 1
            continue
        sub_dirs = [e for e in entries if e["is_dir"]]
        plain_files = [{"fid": e["fid"], "name": e["name"]} for e in entries if not e["is_dir"]]
        files_seen += len(plain_files)
        plan = _plan_dir(
            plain_files,
            strategy=strat,
            extra_policy=eff_extra_policy,
            extra_keywords=eff_extra_kws,
            cur_dir=path,
        )
        for row in plan:
            if row.get("excluded"):
                excluded_count += 1
                skipped += 1
                excluded_items.append(
                    {
                        "dir": path,
                        "old": row["old"],
                        "new": row["old"],
                        "fid": row["fid"],
                        "dst_path": applier.norm_join(path, row["old"]),
                        "action": "excluded",
                        "reason": row.get("reason") or "按策略排除跳过",
                    }
                )
                continue
            if not row["changed"]:
                skipped += 1
                continue
            dst_dir = str(row.get("target_dir") or path)
            target = applier.norm_join(dst_dir, row["new"])
            move_sp = bool(row.get("move_to_specials"))
            pending.append(
                {
                    "dir": path,
                    "dst_dir": dst_dir,
                    "old": row["old"],
                    "new": row["new"],
                    "fid": row["fid"],
                    "dst_path": target,
                    "move_to_specials": move_sp,
                    "action": "move_to_specials" if move_sp else "rename",
                    "reason": row.get("reason") or "",
                }
            )
            if stop_after and len(pending) >= stop_after:
                break
        if depth < max_depth and not (stop_after and len(pending) >= stop_after):
            for sub in sub_dirs:
                queue.append((sub["fid"], applier.norm_join(path, sub["name"]), depth + 1))
        if stop_after and len(pending) >= stop_after:
            break

    if dry_run:
        changed = len(pending)
        moved_to_specials = sum(1 for x in pending if x.get("move_to_specials"))
        _emit(
            {
                "stage": "done",
                "done": changed,
                "total": changed,
                "current_file": "",
                "dirs_scanned": dirs_scanned,
                "files_seen": files_seen,
                "changed": changed,
                "skipped": skipped,
                "failed": failed,
                "cancelled": cancelled,
                "message": f"预览完成：扫描 {dirs_scanned} 个目录 / {files_seen} 个文件，待处理 {changed} 个"
                + (f"（含归入 Season 00 {moved_to_specials} 个）" if moved_to_specials else "")
                + (f"，已排除 {excluded_count} 个" if excluded_count else ""),
            }
        )
        preview_items = (pending + excluded_items)[:500]
        return {
            "ok": True,
            "dry_run": True,
            "strategy": strat,
            "extra_policy": eff_extra_policy,
            "extra_keywords": eff_extra_kws,
            "root": root,
            "account_name": resolved,
            "dirs_scanned": dirs_scanned,
            "files_seen": files_seen,
            "changed": changed,
            "moved_to_specials": moved_to_specials,
            "excluded": excluded_count,
            "skipped": skipped,
            "failed": failed,
            "cancelled": cancelled,
            "items": preview_items,
        }

    # 阶段 2：逐条执行网盘重命名与（可选）跨目录移入 Season 00，并实时汇报进度
    items: list[dict[str, Any]] = []
    dir_cache: dict[str, str] = {}
    total_to_rename = len(pending)
    for idx, entry in enumerate(pending, start=1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        move_sp = bool(entry.get("move_to_specials"))
        pair_text = f"{entry['old']} → {'Season 00/' if move_sp else ''}{entry['new']}"
        _emit(
            {
                "stage": "rename",
                "done": idx - 1,
                "total": total_to_rename,
                "current_file": pair_text,
                "dirs_scanned": dirs_scanned,
                "files_seen": files_seen,
                "changed": changed,
                "skipped": skipped,
                "failed": failed,
                "message": f"正在处理 ({idx}/{total_to_rename})：{pair_text}",
            }
        )
        try:
            cur_fid = str(entry["fid"])
            dst_dir = str(entry.get("dst_dir") or entry["dir"])
            if move_sp and getattr(adapter, "supports_move", True) is False:
                raise RuntimeError("当前网盘不支持移动，无法跨目录移入 Season 00")
            target_dir_fid = ""
            if move_sp:
                target_dir_fid = applier.ensure_dir_path(adapter, dst_dir, dir_cache, create=True) or ""
                if not target_dir_fid:
                    raise RuntimeError(f"无法创建目标目录：{dst_dir}")
                existing_sp_names = set(applier.list_dir_names(adapter, target_dir_fid, only_files=True) or ())
                if entry["new"] in existing_sp_names:
                    raise RuntimeError(f"目标目录已存在同名文件（安全不覆盖）：{entry['dst_path']}")
            if entry["new"] != entry["old"]:
                res = adapter.rename(cur_fid, entry["new"]) or {}
                code = res.get("code") if isinstance(res, dict) else 0
                if code not in (None, 0, "0"):
                    raise RuntimeError(str(res.get("message") or res)[:200])
                rdata = res.get("data") if isinstance(res, dict) else None
                if isinstance(rdata, dict) and rdata.get("fid"):
                    cur_fid = str(rdata["fid"])
            if move_sp:
                r_mv = adapter.move_files([cur_fid], target_dir_fid) or {}
                m_code = r_mv.get("code") if isinstance(r_mv, dict) else 0
                if m_code not in (None, 0, "0"):
                    raise RuntimeError(str(r_mv.get("message") or r_mv)[:200])
                ok_land, land_err = applier.verify_move_landed(
                    adapter,
                    target_dir_fid,
                    moved_fid=cur_fid,
                    expected_name=entry["new"],
                )
                if not ok_land:
                    raise RuntimeError(land_err)
                moved_to_specials += 1
            changed += 1
        except Exception as exc:  # noqa: BLE001 单条失败不影响整批
            entry["error"] = str(exc)[:200]
            failed += 1
        items.append(entry)
        _emit(
            {
                "stage": "rename",
                "done": idx,
                "total": total_to_rename,
                "current_file": pair_text,
                "dirs_scanned": dirs_scanned,
                "files_seen": files_seen,
                "changed": changed,
                "skipped": skipped,
                "failed": failed,
                "recent_items": items[-50:],
                "message": f"已完成 ({idx}/{total_to_rename})：{pair_text}",
            }
        )

    final_msg = (
        f"已安全停止：已处理 {changed}/{total_to_rename}，跳过 {skipped}，失败 {failed}"
        if cancelled
        else f"重编号完成：已处理 {changed}"
        + (f"（含归入 Season 00 {moved_to_specials} 个）" if moved_to_specials else "")
        + (f"，已排除 {excluded_count} 个" if excluded_count else "")
        + f"，跳过 {skipped}，失败 {failed}"
    )
    _emit(
        {
            "stage": "done",
            "done": len(items),
            "total": total_to_rename,
            "current_file": "",
            "dirs_scanned": dirs_scanned,
            "files_seen": files_seen,
            "changed": changed,
            "skipped": skipped,
            "failed": failed,
            "cancelled": cancelled,
            "recent_items": items[-50:],
            "message": final_msg,
        }
    )

    return {
        "ok": True,
        "dry_run": False,
        "strategy": strat,
        "extra_policy": eff_extra_policy,
        "extra_keywords": eff_extra_kws,
        "root": root,
        "account_name": resolved,
        "dirs_scanned": dirs_scanned,
        "files_seen": files_seen,
        "changed": changed,
        "moved_to_specials": moved_to_specials,
        "excluded": excluded_count,
        "skipped": skipped,
        "failed": failed,
        "cancelled": cancelled,
        "items": (items + excluded_items)[:500],
    }


def _prune_renumber_jobs_locked() -> None:
    if len(_RENUMBER_JOBS) <= _MAX_RETAINED_RENUMBER_JOBS:
        return
    finished_keys = [
        (jid, float(job.get("updated_mono") or 0.0))
        for jid, job in _RENUMBER_JOBS.items()
        if job.get("finished")
    ]
    finished_keys.sort(key=lambda pair: pair[1])
    overflow = len(_RENUMBER_JOBS) - _MAX_RETAINED_RENUMBER_JOBS
    for jid, _ in finished_keys[:overflow]:
        _RENUMBER_JOBS.pop(jid, None)
        _RENUMBER_CANCEL_EVENTS.pop(jid, None)


def _update_renumber_job(job_id: str, **fields: Any) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    now_mono = time.monotonic()
    with _RENUMBER_LOCK:
        job = _RENUMBER_JOBS.get(job_id)
        if job is None:
            return
        job.update(fields)
        job["updated_at"] = now_iso
        job["updated_mono"] = now_mono
        _prune_renumber_jobs_locked()


def _serialize_renumber_job(job: dict[str, Any], *, include_result: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "job_id": job["job_id"],
        "action": job["action"],
        "root": job["root"],
        "account_name": job.get("account_name") or "",
        "strategy": job.get("strategy") or "slot",
        "dry_run": bool(job.get("dry_run")),
        "status": job["status"],
        "finished": bool(job.get("finished")),
        "stage": str(job.get("stage") or ""),
        "done": int(job.get("done") or 0),
        "total": int(job.get("total") or 0),
        "current_file": str(job.get("current_file") or ""),
        "message": str(job.get("message") or ""),
        "dirs_scanned": int(job.get("dirs_scanned") or 0),
        "files_seen": int(job.get("files_seen") or 0),
        "changed": int(job.get("changed") or 0),
        "skipped": int(job.get("skipped") or 0),
        "failed": int(job.get("failed") or 0),
        "cancelled": bool(job.get("cancelled")),
        "cancel_requested": bool(job.get("cancel_requested")),
        "recent_items": list(job.get("recent_items") or []),
        "error": job.get("error"),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "finished_at": job.get("finished_at"),
    }
    if include_result:
        out["result"] = job.get("result")
    return out


def get_renumber_state() -> dict[str, Any]:
    with _RENUMBER_LOCK:
        active = [
            _serialize_renumber_job(j, include_result=False)
            for j in _RENUMBER_JOBS.values()
            if not j.get("finished")
        ]
    return {"running": bool(active), "active_jobs": active}


def get_renumber_job(job_id: str) -> dict[str, Any]:
    from app.core.errors import not_found

    clean_id = str(job_id or "").strip()
    with _RENUMBER_LOCK:
        job = _RENUMBER_JOBS.get(clean_id)
        if job is None:
            raise not_found("MONITOR_RENUMBER_JOB_NOT_FOUND", f"存量综艺重编号任务不存在或已过期：{clean_id}")
        return _serialize_renumber_job(job, include_result=True)


def cancel_renumber_job(job_id: str) -> dict[str, Any]:
    from app.core.errors import not_found

    clean_id = str(job_id or "").strip()
    with _RENUMBER_LOCK:
        job = _RENUMBER_JOBS.get(clean_id)
        if job is None:
            raise not_found("MONITOR_RENUMBER_JOB_NOT_FOUND", f"存量综艺重编号任务不存在或已过期：{clean_id}")
        ev = _RENUMBER_CANCEL_EVENTS.get(clean_id)
        if ev is not None:
            ev.set()
        if not job.get("finished"):
            job["cancel_requested"] = True
            job["message"] = "正在安全停止（当前文件改名完成后中止）..."
            job["updated_at"] = datetime.now(timezone.utc).isoformat()
            job["updated_mono"] = time.monotonic()
        return _serialize_renumber_job(job, include_result=False)


def submit_renumber_job(
    *,
    root: str,
    account_name: str = "",
    dry_run: bool = True,
    strategy: str = "slot",
    extra_policy: str = "same_season",
    extra_keywords: list[str] | None = None,
    max_depth: int = 5,
    max_dirs: int = 200,
    stop_after: int = 0,
) -> dict[str, Any]:
    """提交后台存量综艺重编号任务，立即返回 job_id 供前端实时轮询进度与安全停止。"""
    from app.core.errors import bad_request, conflict
    from app.db.session import SessionLocal

    clean_root = str(root or "").strip()
    if not clean_root:
        raise bad_request("MONITOR_RENUMBER_INVALID", "root 不能为空")
    strat = str(strategy or "sequential").strip().lower()
    if strat not in RENUMBER_STRATEGIES:
        raise bad_request("MONITOR_RENUMBER_INVALID", f"不支持的重编策略：{strategy}（可选 {'/'.join(RENUMBER_STRATEGIES)}）")
    raw_ep = str(extra_policy or "same_season").strip().lower()
    if raw_ep not in episode_seq.VARIETY_EXTRA_POLICIES:
        raise bad_request("MONITOR_RENUMBER_INVALID", f"不支持的加更版策略：{extra_policy}")
    eff_extra_kws = episode_seq.normalize_variety_extra_keywords(extra_keywords)
    clean_acct = str(account_name or "").strip()
    action = "preview" if dry_run else "apply"

    with _RENUMBER_LOCK:
        for existing in _RENUMBER_JOBS.values():
            if not existing.get("finished") and existing.get("root") == clean_root and existing.get("account_name") == clean_acct:
                raise conflict(
                    "MONITOR_RENUMBER_BUSY",
                    f"目录 {clean_root} 已有存量综艺重编号任务正在运行（job #{existing.get('job_id')}）",
                )
        job_id = uuid.uuid4().hex[:12]
        cancel_ev = threading.Event()
        now_iso = datetime.now(timezone.utc).isoformat()
        _RENUMBER_CANCEL_EVENTS[job_id] = cancel_ev
        _RENUMBER_JOBS[job_id] = {
            "job_id": job_id,
            "action": action,
            "root": clean_root,
            "account_name": clean_acct,
            "strategy": strat,
            "dry_run": bool(dry_run),
            "status": "running",
            "finished": False,
            "stage": "init",
            "done": 0,
            "total": 0,
            "current_file": "",
            "message": "任务已提交，准备扫描目录...",
            "dirs_scanned": 0,
            "files_seen": 0,
            "changed": 0,
            "skipped": 0,
            "failed": 0,
            "cancelled": False,
            "cancel_requested": False,
            "recent_items": [],
            "result": None,
            "error": None,
            "started_at": now_iso,
            "updated_at": now_iso,
            "updated_mono": time.monotonic(),
            "finished_at": None,
        }
        _prune_renumber_jobs_locked()

    def _on_progress(payload: dict[str, Any]) -> None:
        _update_renumber_job(job_id, **payload)

    def _worker() -> None:
        with SessionLocal() as bg_db:
            try:
                res = renumber_variety(
                    bg_db,
                    root=clean_root,
                    account_name=clean_acct,
                    dry_run=bool(dry_run),
                    strategy=strat,
                    extra_policy=raw_ep,
                    extra_keywords=eff_extra_kws,
                    max_depth=int(max_depth),
                    max_dirs=int(max_dirs),
                    stop_after=int(stop_after),
                    progress_cb=_on_progress,
                    cancel_event=cancel_ev,
                )
                is_cancelled = bool(res.get("cancelled"))
                _update_renumber_job(
                    job_id,
                    status="cancelled" if is_cancelled else "success",
                    finished=True,
                    stage="done",
                    account_name=str(res.get("account_name") or clean_acct),
                    dirs_scanned=int(res.get("dirs_scanned") or 0),
                    files_seen=int(res.get("files_seen") or 0),
                    changed=int(res.get("changed") or 0),
                    skipped=int(res.get("skipped") or 0),
                    failed=int(res.get("failed") or 0),
                    cancelled=is_cancelled,
                    result=res,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                )
            except Exception as exc:  # noqa: BLE001 后台任务异常收敛到 job.error 供前端展示
                logger.warning("renumber async job failed job_id=%s err=%s", job_id, exc)
                _update_renumber_job(
                    job_id,
                    status="failed",
                    finished=True,
                    stage="done",
                    error=f"重编号失败：{exc}",
                    message=f"重编号失败：{exc}",
                    finished_at=datetime.now(timezone.utc).isoformat(),
                )

    _RENUMBER_EXECUTOR.submit(_worker)
    return {"ok": True, "async": True, **get_renumber_job(job_id)}
