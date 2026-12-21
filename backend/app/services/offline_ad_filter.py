"""v2.36.0: 115 磁力离线下载后智能广告文件过滤引擎（支持默认规则 + 自定义正则 + 试运行 dry_run）。

设计要点：
1. 规则持久化于 `system_configs`（`config_key="offline_ad_filter"`），零数据库迁移；
2. 绝不误删正常字幕（`.srt`/`.ass`/`.ssa`/`.vtt`/`.sub`/`.sup`/`.idx`）与海报/NFO（`.nfo`/`.jpg`/`.png`/`.webp`）；
3. 四维广告判定：
   - 危险/推广扩展名（`.url`/`.lnk`/`.apk`/`.exe`/`.html`/`.htm`/`.chm`/`.mht`/`.bat`/`.scr` 等）；
   - 文件名关键字黑名单（宣传/广告/博彩/澳门/扫码/公众号/最新地址/免翻/同城/棋牌/福利/防失联等）；
   - 用户自定义正则黑名单（带 ReDoS 长度与语法安全校验）；
   - 小体积广告视频阈值（默认 `< 50 MB` 的视频文件，如片头宣传片、赌博水印广告短片）；
4. 可选顺手清理删光后的空广告子目录（绝不删除根离线目录本身）。
"""

from __future__ import annotations

from collections import deque
import inspect
import json
import logging
from pathlib import PurePosixPath
import re
from typing import Any

from sqlalchemy.orm import Session

from app.services import operation_logs
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

AD_FILTER_CONFIG_KEY = "offline_ad_filter"

from app.services.media_parser.types import VIDEO_EXTS as VIDEO_EXTENSIONS
PROTECTED_SIDE_EXTENSIONS = frozenset({
    ".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx", ".nfo",
    ".jpg", ".jpeg", ".png", ".webp", ".flac", ".aac", ".mka",
})

DEFAULT_BLOCKED_EXTENSIONS: list[str] = [
    ".url", ".lnk", ".apk", ".exe", ".bat", ".cmd", ".html", ".htm",
    ".chm", ".mht", ".scr", ".msi", ".com", ".vbs", ".torrent",
]

# v3.5.0 止血：弱关键词（易撞《澳门风云》《澳门葡京风云》《广告狂人》/福利番外/正常预告样片）仅标记，严禁触发破坏性删除或删整目录
WEAK_KEYWORDS: frozenset[str] = frozenset({
    "澳门", "葡京", "威尼斯人", "太阳城", "广告", "福利", "宣传", "同城", "微信", "sample", "promo", "av.",
})

DEFAULT_BLOCKED_KEYWORDS: list[str] = [
    "宣传", "广告", "博彩", "澳门", "威尼斯人", "太阳城", "葡京",
    "微信", "扫码", "公众号", "最新地址", "免翻", "同城", "约炮",
    "裸聊", "棋牌", "捕鱼", "福利", "加群", "联系客服", "网址发布",
    "防失联", "永久地址", "回家地址", "promo", "sample",
    "点击进入", "下载app", "官方群",
]


def default_ad_filter_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "blocked_extensions": list(DEFAULT_BLOCKED_EXTENSIONS),
        "blocked_keywords": list(DEFAULT_BLOCKED_KEYWORDS),
        "custom_regexes": [],
        "min_video_size_mb": 50.0,
        "delete_small_txt": True,
        "small_txt_max_kb": 256,
        # v3.5.0 止血：默认关闭整目录/父目录破坏性清理，单子项异常绝不授权删除父目录
        "remove_empty_dirs": False,
    }


def _normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    base = default_ad_filter_config()
    if not isinstance(raw, dict):
        return base
    if "enabled" in raw:
        base["enabled"] = bool(raw["enabled"])
    if isinstance(raw.get("blocked_extensions"), list):
        exts = []
        for x in raw["blocked_extensions"]:
            s = str(x or "").strip().lower()
            if s:
                exts.append(s if s.startswith(".") else f".{s}")
        base["blocked_extensions"] = exts
    if isinstance(raw.get("blocked_keywords"), list):
        base["blocked_keywords"] = [str(x or "").strip().lower() for x in raw["blocked_keywords"] if str(x or "").strip()]
    if isinstance(raw.get("custom_regexes"), list):
        valid_res: list[str] = []
        for pat in raw["custom_regexes"][:50]:
            p = str(pat or "").strip()
            if not p or len(p) > 200:
                continue
            try:
                re.compile(p)
                valid_res.append(p)
            except re.error as exc:
                logger.debug("offline_ad_filter ignore invalid regex %r: %s", p, exc)
        base["custom_regexes"] = valid_res
    if raw.get("min_video_size_mb") is not None:
        try:
            base["min_video_size_mb"] = max(0.0, min(2048.0, float(raw["min_video_size_mb"])))
        except (TypeError, ValueError) as exc:
            logger.debug("offline_ad_filter invalid min_video_size_mb: %s", exc)
    if "delete_small_txt" in raw:
        base["delete_small_txt"] = bool(raw["delete_small_txt"])
    if raw.get("small_txt_max_kb") is not None:
        try:
            base["small_txt_max_kb"] = max(1, min(10240, int(raw["small_txt_max_kb"])))
        except (TypeError, ValueError) as exc:
            logger.debug("offline_ad_filter invalid small_txt_max_kb: %s", exc)
    if "remove_empty_dirs" in raw:
        base["remove_empty_dirs"] = bool(raw["remove_empty_dirs"])
    return base


def get_ad_filter_config(db: Session) -> dict[str, Any]:
    loaded = read_config_raw(db, AD_FILTER_CONFIG_KEY)
    if not isinstance(loaded, dict):
        return default_ad_filter_config()
    return _normalize_config(loaded)


def save_ad_filter_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    cur = get_ad_filter_config(db)
    merged = dict(cur)
    merged.update(payload or {})
    normalized = _normalize_config(merged)
    write_config_raw(db, AD_FILTER_CONFIG_KEY, normalized)
    return normalized


def classify_ad_entry_detailed(
    name: str,
    size_bytes: int,
    *,
    is_dir: bool = False,
    rules: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """三态判定 `(action, reason)`：`delete`（强规则确凿广告）| `mark_only`（仅标记不删）| `keep`。

    v3.5.0 止血护栏：
    - 目录绝不按关键词/正则或单子项触发整目录删除（最多 mark_only，继续递归仅处置内部确凿广告文件）；
    - 受保护字幕/海报/NFO 绝不删除；
    - 弱关键词（澳门/福利/宣传/同城/微信/sample/promo）与 `<50MB` 小视频仅标记（mark_only），绝不删除。
    """
    cfg = _normalize_config(rules)
    fname = str(name or "").strip()
    if not fname:
        return "keep", ""
    lower_name = fname.lower()
    ext = PurePosixPath(lower_name).suffix

    # 目录永不触发破坏性删除，防止误删《澳门风云》等正片目录
    if is_dir:
        for kw in cfg["blocked_keywords"]:
            if kw and kw in lower_name:
                return "mark_only", f"目录命中关键词（仅标记不删目录）:{kw}"
        for pat in cfg["custom_regexes"]:
            try:
                if re.search(pat, fname, re.IGNORECASE):
                    return "mark_only", f"目录命中自定义正则（仅标记不删目录）:{pat}"
            except re.error as exc:
                logger.debug("ad_filter dir regex error: %s", exc)
        return "keep", ""

    # 1. 危险/推广扩展名（.url/.apk/.exe/.html 等）属于高置信广告，允许删除
    if ext and ext in set(cfg["blocked_extensions"]):
        return "delete", f"拦截广告扩展名:{ext}"

    # 2. 受保护字幕与常规元数据文件（.srt/.ass/.nfo/.jpg 等）绝不删除
    if ext in PROTECTED_SIDE_EXTENSIONS:
        return "keep", ""

    # 3. 关键字黑名单：区分强广告词 vs 弱关键词；视频扩展名上的纯关键词命中一律降级为 mark_only，绝不误删正片
    weak_hit = ""
    is_video = ext in VIDEO_EXTENSIONS
    for kw in cfg["blocked_keywords"]:
        if not kw or kw not in lower_name:
            continue
        if kw in WEAK_KEYWORDS or is_video:
            weak_hit = weak_hit or f"命中弱关键词（仅标记不删除）:{kw}"
            continue
        return "delete", f"命中强广告关键词:{kw}"

    # 4. 自定义正则黑名单（显式用户规则）
    for pat in cfg["custom_regexes"]:
        try:
            if re.search(pat, fname, re.IGNORECASE):
                return "delete", f"命中自定义正则:{pat}"
        except re.error as exc:
            logger.debug("ad_filter file regex error: %s", exc)

    # 5. 小体积 .txt 宣传文件
    if ext == ".txt" and cfg["delete_small_txt"]:
        max_txt_bytes = int(cfg["small_txt_max_kb"]) * 1024
        if 0 <= int(size_bytes or 0) <= max_txt_bytes:
            return "delete", f"清理小型推广文本(≤{cfg['small_txt_max_kb']}KB)"

    if weak_hit:
        return "mark_only", weak_hit

    # 6. 小体积视频（<50MB 可能是正常短剧/番外）：v3.5.0 止血仅标记不删除
    if ext in VIDEO_EXTENSIONS and float(cfg["min_video_size_mb"]) > 0:
        threshold_bytes = int(float(cfg["min_video_size_mb"]) * 1024 * 1024)
        if 0 < int(size_bytes or 0) < threshold_bytes:
            mb = round(int(size_bytes) / (1024 * 1024), 2)
            return "mark_only", f"小体积视频仅标记不删除({mb}MB < {cfg['min_video_size_mb']}MB)"

    return "keep", ""


def classify_ad_entry(
    name: str,
    size_bytes: int,
    *,
    is_dir: bool = False,
    rules: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """判定单个文件是否应执行破坏性删除，返回 `(is_ad, reason)`（弱规则与目录一律返回 False）。"""
    action, reason = classify_ad_entry_detailed(name, size_bytes, is_dir=is_dir, rules=rules)
    return (action == "delete"), (reason if action == "delete" else "")


def _resolve_dir_fid(adapter: Any, save_dir: str) -> str | None:
    clean = "/" + str(save_dir or "/").strip().strip("/")
    if clean == "/":
        return "0"
    if hasattr(adapter, "get_fids"):
        res = adapter.get_fids([clean])
        if isinstance(res, list) and res:
            fid = str(res[0].get("fid") or "").strip()
            if fid:
                return fid
    return None


def _ls_entries(adapter: Any, cid: str) -> list[dict[str, Any]] | None:
    resp = adapter.ls_dir(cid)
    if not isinstance(resp, dict) or resp.get("code", 0) not in (0, "0") or resp.get("state") is False:
        return None
    data = resp.get("data", resp)
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        return None
    if not data["list"] and any(layer.get(k) not in (None, False, 0, "0", "")
                                for layer in (resp, data)
                                for k in ("truncated", "has_more", "hasMore", "count", "total", "total_count")):
        return None
    return data["list"]


def _in_parent(entry, parent):
    evidence = {str(entry[k]) for k in ("pdir_fid", "parent_id", "parent_fid", "pid", "cid") if k in entry}
    return evidence == {parent}


def _delete_bound(adapter, batch, parent):
    # 在调用前检查签名，绝不因删除内部抛 TypeError 再试一次。
    try:
        inspect.signature(adapter.delete).bind(batch, expected_parent_fid=parent)
    except TypeError:
        return adapter.delete(batch)
    return adapter.delete(batch, expected_parent_fid=parent)


def _cleanup_ad_directories(adapter, manual, cfg, dir_depths, delete_errors, matched_items,
                            dry_run, actually_deleted_fids, dir_tree_children, dir_paths):
    # v3.5.0 止血：仅显式开启 remove_empty_dirs 且目录下全部子项已被确凿删除（无任何保留/仅标记项）时，
    # 才允许记录或删除空目录；单文件可疑绝不授权清理父目录。
    deleted_dirs = 0
    if manual and cfg["remove_empty_dirs"] and dir_depths and not delete_errors:
        deleted_fid_set = {item["fid"] for item in matched_items} if dry_run else set(actually_deleted_fids)
        for _d, dfid, parent in sorted(dir_depths, key=lambda x: x[0], reverse=True):
            if dfid in deleted_fid_set:
                continue
            kids = dir_tree_children.get(dfid, [])
            if not kids:
                continue
            remaining = [k for k in kids if k[0] not in deleted_fid_set]
            if not remaining:
                if not dry_run:
                    if not any(str(e.get("fid") or e.get("id")) == dfid and (e.get("dir") or e.get("is_dir"))
                               and _in_parent(e, parent) for e in (_ls_entries(adapter, parent) or [])):
                        continue
                    if _ls_entries(adapter, dfid) != []:
                        continue
                    res = _delete_bound(adapter, [dfid], parent)
                    if not isinstance(res, dict) or int(res.get("code", 1)) != 0:
                        delete_errors.append("空目录删除失败")
                        continue
                    deleted_dirs += 1
                deleted_fid_set.add(dfid)
                matched_items.append(
                    {
                        "fid": dfid,
                        "path": dir_paths.get(dfid, dfid),
                        "name": PurePosixPath(dir_paths.get(dfid, dfid)).name,
                        "size": 0,
                        "is_dir": True,
                        "action": "delete",
                        "reason": "清理空广告子目录",
                    }
                )

    return deleted_dirs


def filter_offline_directory(
    adapter: Any,
    save_dir: str,
    *,
    rules: dict[str, Any] | None = None,
    dry_run: bool = False,
    task_fids: set[str] | None = None,
    expected_root_fid: str | None = None,
    manual: bool = False,
    max_depth: int = 4,
    max_items: int = 1500,
) -> dict[str, Any]:
    """扫描网盘离线保存目录并清理广告文件与空广告目录（支持 dry_run 预览）。"""
    cfg = _normalize_config(rules)
    clean_dir = "/" + str(save_dir or "/离线下载").strip().strip("/")
    root_fid = _resolve_dir_fid(adapter, clean_dir)
    if not root_fid:
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "save_dir": clean_dir,
            "scanned_files": 0,
            "matched_count": 0,
            "deleted_count": 0,
            "deleted_dirs": 0,
            "items": [],
            "message": f"未找到目录「{clean_dir}」，跳过广告过滤",
        }

    # 只有显式手动清理才按目录授权。自动模式不从目录、文件名或时间推断归属。
    protected = clean_dir in ("/", "/0") or root_fid == "0" or (
        (expected_root_fid is not None or (not manual and not dry_run))
        and str(expected_root_fid or "").strip() != root_fid
    )
    manual = manual and not protected
    allowed = set() if protected else (task_fids or set()) - {"", "0", root_fid}
    queue: deque[tuple[str, str, int]] = deque([(root_fid, clean_dir, 0)])
    scanned_files = 0
    matched_items: list[dict[str, Any]] = []
    marked_items: list[dict[str, Any]] = []
    candidates: dict[str, list[dict[str, Any]]] = {}
    dir_tree_children: dict[str, list[tuple[str, str, bool]]] = {}
    dir_paths: dict[str, str] = {root_fid: clean_dir}
    dir_depths: list[tuple[int, str, str]] = []

    while queue and scanned_files < max_items:
        cur_fid, cur_path, depth = queue.popleft()
        entries = _ls_entries(adapter, cur_fid) or []
        children_meta: list[tuple[str, str, bool]] = []
        for entry in entries:
            efid = str(entry.get("fid") or entry.get("id") or "").strip()
            ename = str(entry.get("file_name") or entry.get("name") or "").strip()
            is_dir = bool(entry.get("dir") or entry.get("is_dir"))
            esize = int(entry.get("size") or 0)
            if not efid or efid == "0" or not ename:
                continue
            epath = f"{cur_path.rstrip('/')}/{ename}"
            children_meta.append((efid, epath, is_dir))
            if not is_dir:
                scanned_files += 1

            action, reason = classify_ad_entry_detailed(ename, esize, is_dir=is_dir, rules=cfg)
            if action == "delete" and not is_dir and not dry_run and (
                not _in_parent(entry, cur_fid) or (not manual and efid not in allowed)
            ):
                action, reason = "mark_only", "根目录受保护或不能确认文件属于本次下载"
            if action == "delete" and not is_dir:
                candidates.setdefault(cur_fid, []).append(
                    {
                        "fid": efid, "path": epath, "name": ename, "size": esize,
                        "is_dir": False, "action": "delete", "reason": reason,
                    }
                )
                continue
            if action == "mark_only":
                marked_items.append(
                    {
                        "fid": efid, "path": epath, "name": ename, "size": esize,
                        "is_dir": is_dir, "action": "mark_only", "reason": reason,
                    }
                )

            if (is_dir and depth < max_depth and not protected and efid not in dir_paths
                    and (dry_run or _in_parent(entry, cur_fid))):
                dir_paths[efid] = epath
                dir_depths.append((depth + 1, efid, cur_fid))
                queue.append((efid, epath, depth + 1))

        dir_tree_children[cur_fid] = children_meta

    parent_of = {dfid: par for _d, dfid, par in dir_depths}

    def _ancestors_still_within_root(folder_fid: str) -> bool:
        cur = str(folder_fid or "")
        visited: set[str] = set()
        while cur and cur != root_fid:
            if cur in visited:
                return False
            visited.add(cur)
            anc_parent = parent_of.get(cur)
            if not anc_parent or anc_parent == "0":
                return False
            entries = _ls_entries(adapter, anc_parent) or []
            if not any(
                str(e.get("fid") or e.get("id") or "") == cur
                and (e.get("dir") or e.get("is_dir"))
                and _in_parent(e, anc_parent)
                for e in entries
            ):
                return False
            cur = anc_parent
        return cur == root_fid

    deleted_count = 0
    delete_errors: list[str] = []
    actually_deleted_fids: set[str] = set()
    for parent, items in candidates.items():
        if dry_run:
            matched_items.extend(items)
            continue
        if parent != root_fid and not _ancestors_still_within_root(parent):
            for item in items:
                marked_items.append(dict(item, action="mark_only", reason="子目录归属已变更，已跳过删除"))
            continue
        for i in range(0, len(items), 100):
            # 删除前重新列出父目录，拒绝已移走、改名、替换或变成目录的条目。
            fresh = {
                (str(e.get("fid") or e.get("id") or ""), str(e.get("file_name") or e.get("name") or ""),
                 int(e.get("size") or 0))
                for e in (_ls_entries(adapter, parent) or [])
                if not (e.get("dir") or e.get("is_dir")) and _in_parent(e, parent)
            } if parent != "0" else set()
            batch = []
            for item in items[i:i + 100]:
                if (item["fid"], item["name"], item["size"]) in fresh:
                    matched_items.append(item)
                    batch.append(item["fid"])
                else:
                    marked_items.append(dict(item, action="mark_only", reason="无法复核文件所在目录"))
            if not batch:
                continue
            res = _delete_bound(adapter, batch, parent)
            if isinstance(res, dict) and int(res.get("code", 1)) == 0:
                deleted_count += len(batch)
                actually_deleted_fids.update(batch)
            else:
                delete_errors.append(str((res or {}).get("message") or "删除失败"))

    deleted_dirs = _cleanup_ad_directories(
        adapter, manual, cfg, dir_depths, delete_errors, matched_items,
        dry_run, actually_deleted_fids, dir_tree_children, dir_paths,
    )

    summary = (
        f"广告过滤预演：扫描 {scanned_files} 个文件，命中可清理 {len(matched_items)} 项，仅标记 {len(marked_items)} 项（未删除）"
        if dry_run
        else f"广告过滤完成：扫描 {scanned_files} 个文件，清理 {deleted_count} 个广告文件 / {deleted_dirs} 个空目录（仅标记 {len(marked_items)} 项已保留）"
    )
    return {
        "ok": len(delete_errors) == 0,
        "dry_run": bool(dry_run),
        "save_dir": clean_dir,
        "scanned_files": scanned_files,
        "matched_count": len(matched_items),
        "marked_count": len(marked_items),
        "deleted_count": deleted_count,
        "deleted_dirs": deleted_dirs,
        "errors": delete_errors,
        "items": matched_items[:200],
        "marked_items": marked_items[:200],
        "message": summary,
    }


def run_ad_filter_for_account(
    db: Session,
    *,
    account_name: str | None = None,
    save_dir: str = "/离线下载",
    dry_run: bool = True,
    trigger: str = "manual",
) -> dict[str, Any]:
    from app.services.cache_freshness_coordinator import notify_mutation
    from app.services.ingest_account_guard import acquire_offline_write
    from app.services.offline_downloads import build_offline_adapter, resolve_offline_account

    account = resolve_offline_account(db, account_name)
    adapter = build_offline_adapter(account)
    rules = get_ad_filter_config(db)
    if dry_run:
        res = filter_offline_directory(adapter, save_dir, rules=rules, dry_run=True, manual=trigger == "manual")
    else:
        res: dict[str, Any] = {}
        with acquire_offline_write(db, account, adapter, path=save_dir, owner=f"offline_ad_filter:{account.id}"):
            try:
                res = filter_offline_directory(adapter, save_dir, rules=rules, dry_run=False, manual=trigger == "manual")
            finally:
                if int(res.get("deleted_count") or 0) > 0 or int(res.get("deleted_dirs") or 0) > 0:
                    notify_mutation(
                        account,
                        [str(res.get("save_dir") or save_dir or "/")],
                        write_through_done=False,
                        invalidate_adapter_cache=True,
                        source="offline_ad_filter",
                    )
    res["account_name"] = account.name
    if not dry_run:
        try:
            operation_logs.write_operation_log(
                db,
                module="offline_ad_filter",
                action="clean",
                status="success" if res.get("ok") else "failed",
                trigger=trigger,
                target_type="drive_account",
                target_id=str(account.id),
                target_name=f"{account.name}:{res['save_dir']}",
                summary=res["message"],
                detail={
                    "scanned_files": res["scanned_files"],
                    "matched_count": res["matched_count"],
                    "deleted_count": res["deleted_count"],
                    "deleted_dirs": res["deleted_dirs"],
                },
            )
        except Exception as exc:
            logger.debug("write offline_ad_filter oplog failed: %s", exc)
    return res
