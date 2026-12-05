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

VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".webm",
    ".flv", ".wmv", ".rmvb", ".rm", ".mpg", ".mpeg", ".vob", ".ogv",
})
PROTECTED_SIDE_EXTENSIONS = frozenset({
    ".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup", ".idx", ".nfo",
    ".jpg", ".jpeg", ".png", ".webp", ".flac", ".aac", ".mka",
})

DEFAULT_BLOCKED_EXTENSIONS: list[str] = [
    ".url", ".lnk", ".apk", ".exe", ".bat", ".cmd", ".html", ".htm",
    ".chm", ".mht", ".scr", ".msi", ".com", ".vbs", ".torrent",
]

DEFAULT_BLOCKED_KEYWORDS: list[str] = [
    "宣传", "广告", "博彩", "澳门", "威尼斯人", "太阳城", "葡京",
    "微信", "扫码", "公众号", "最新地址", "免翻", "同城", "约炮",
    "裸聊", "棋牌", "捕鱼", "福利", "加群", "联系客服", "网址发布",
    "防失联", "永久地址", "回家地址", "av.", "promo", "sample",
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
        "remove_empty_dirs": True,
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


def classify_ad_entry(
    name: str,
    size_bytes: int,
    *,
    is_dir: bool = False,
    rules: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """判定单个文件/目录是否命中广告过滤规则，返回 `(is_ad, reason)`。"""
    cfg = _normalize_config(rules)
    fname = str(name or "").strip()
    if not fname:
        return False, ""
    lower_name = fname.lower()
    ext = PurePosixPath(lower_name).suffix

    # 目录仅按关键字或自定义正则判定（避免误删正片季目录）
    if is_dir:
        for kw in cfg["blocked_keywords"]:
            if kw and kw in lower_name:
                return True, f"目录命中广告关键词:{kw}"
        for pat in cfg["custom_regexes"]:
            try:
                if re.search(pat, fname, re.IGNORECASE):
                    return True, f"目录命中自定义正则:{pat}"
            except re.error as exc:
                logger.debug("ad_filter dir regex error: %s", exc)
        return False, ""

    # 1. 危险/推广扩展名优先命中
    if ext and ext in set(cfg["blocked_extensions"]):
        return True, f"拦截广告扩展名:{ext}"

    # 2. 受保护字幕与常规元数据文件（除非命中明确关键字，否则绝不按体积误删）
    is_protected_sidecar = ext in PROTECTED_SIDE_EXTENSIONS

    # 3. 关键字黑名单
    for kw in cfg["blocked_keywords"]:
        if kw and kw in lower_name:
            return True, f"命中广告关键词:{kw}"

    # 4. 自定义正则黑名单
    for pat in cfg["custom_regexes"]:
        try:
            if re.search(pat, fname, re.IGNORECASE):
                return True, f"命中自定义正则:{pat}"
        except re.error as exc:
            logger.debug("ad_filter file regex error: %s", exc)

    # 5. 小体积 .txt 宣传文件
    if ext == ".txt" and cfg["delete_small_txt"]:
        max_txt_bytes = int(cfg["small_txt_max_kb"]) * 1024
        if 0 <= int(size_bytes or 0) <= max_txt_bytes:
            return True, f"清理小型推广文本(≤{cfg['small_txt_max_kb']}KB)"

    # 6. 小体积广告视频（片头/宣传片）
    if not is_protected_sidecar and ext in VIDEO_EXTENSIONS and float(cfg["min_video_size_mb"]) > 0:
        threshold_bytes = int(float(cfg["min_video_size_mb"]) * 1024 * 1024)
        if 0 < int(size_bytes or 0) < threshold_bytes:
            mb = round(int(size_bytes) / (1024 * 1024), 2)
            return True, f"小体积广告视频({mb}MB < {cfg['min_video_size_mb']}MB)"

    return False, ""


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


def _ls_entries(adapter: Any, cid: str) -> list[dict[str, Any]]:
    resp = adapter.ls_dir(cid)
    if not isinstance(resp, dict):
        return []
    data = resp.get("data")
    if isinstance(data, dict) and isinstance(data.get("list"), list):
        return list(data["list"])
    if isinstance(resp.get("list"), list):
        return list(resp["list"])
    return []


def filter_offline_directory(
    adapter: Any,
    save_dir: str,
    *,
    rules: dict[str, Any] | None = None,
    dry_run: bool = False,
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

    queue: deque[tuple[str, str, int]] = deque([(root_fid, clean_dir, 0)])
    scanned_files = 0
    matched_items: list[dict[str, Any]] = []
    fids_to_delete: list[str] = []
    dir_tree_children: dict[str, list[tuple[str, str, bool]]] = {}
    dir_paths: dict[str, str] = {root_fid: clean_dir}
    dir_depths: list[tuple[int, str]] = []

    while queue and scanned_files < max_items:
        cur_fid, cur_path, depth = queue.popleft()
        entries = _ls_entries(adapter, cur_fid)
        children_meta: list[tuple[str, str, bool]] = []
        for entry in entries:
            efid = str(entry.get("fid") or entry.get("id") or "").strip()
            ename = str(entry.get("file_name") or entry.get("name") or "").strip()
            is_dir = bool(entry.get("dir") or entry.get("is_dir"))
            esize = int(entry.get("size") or 0)
            if not efid or not ename:
                continue
            epath = f"{cur_path.rstrip('/')}/{ename}"
            children_meta.append((efid, epath, is_dir))
            if not is_dir:
                scanned_files += 1

            is_ad, reason = classify_ad_entry(ename, esize, is_dir=is_dir, rules=cfg)
            if is_ad:
                fids_to_delete.append(efid)
                matched_items.append(
                    {
                        "fid": efid,
                        "path": epath,
                        "name": ename,
                        "size": esize,
                        "is_dir": is_dir,
                        "reason": reason,
                    }
                )
                continue

            if is_dir and depth < max_depth:
                dir_paths[efid] = epath
                dir_depths.append((depth + 1, efid))
                queue.append((efid, epath, depth + 1))

        dir_tree_children[cur_fid] = children_meta

    deleted_count = 0
    delete_errors: list[str] = []
    if not dry_run and fids_to_delete:
        for i in range(0, len(fids_to_delete), 100):
            batch = fids_to_delete[i : i + 100]
            res = adapter.delete(batch)
            if isinstance(res, dict) and int(res.get("code", 1)) == 0:
                deleted_count += len(batch)
            else:
                delete_errors.append(str((res or {}).get("message") or "删除失败"))

    # 可选清理删光后的空子目录（按深度从深到浅）
    deleted_dirs = 0
    if cfg["remove_empty_dirs"] and dir_depths:
        deleted_fid_set = set(fids_to_delete)
        empty_dir_fids: list[str] = []
        for _d, dfid in sorted(dir_depths, key=lambda x: x[0], reverse=True):
            if dfid in deleted_fid_set:
                continue
            kids = dir_tree_children.get(dfid, [])
            remaining = [k for k in kids if k[0] not in deleted_fid_set]
            if not remaining:
                empty_dir_fids.append(dfid)
                deleted_fid_set.add(dfid)
                matched_items.append(
                    {
                        "fid": dfid,
                        "path": dir_paths.get(dfid, dfid),
                        "name": PurePosixPath(dir_paths.get(dfid, dfid)).name,
                        "size": 0,
                        "is_dir": True,
                        "reason": "清理空广告子目录",
                    }
                )
        if not dry_run and empty_dir_fids:
            for i in range(0, len(empty_dir_fids), 100):
                batch = empty_dir_fids[i : i + 100]
                res = adapter.delete(batch)
                if isinstance(res, dict) and int(res.get("code", 1)) == 0:
                    deleted_dirs += len(batch)

    summary = (
        f"广告过滤预演：扫描 {scanned_files} 个文件，命中 {len(matched_items)} 项（未删除）"
        if dry_run
        else f"广告过滤完成：扫描 {scanned_files} 个文件，清理 {deleted_count} 个广告文件 / {deleted_dirs} 个空目录"
    )
    return {
        "ok": len(delete_errors) == 0,
        "dry_run": bool(dry_run),
        "save_dir": clean_dir,
        "scanned_files": scanned_files,
        "matched_count": len(matched_items),
        "deleted_count": deleted_count,
        "deleted_dirs": deleted_dirs,
        "errors": delete_errors,
        "items": matched_items[:200],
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
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
    from app.services.cache_freshness_coordinator import notify_mutation
    from app.services.offline_downloads import build_offline_adapter, resolve_offline_account

    account = resolve_offline_account(db, account_name)
    adapter = build_offline_adapter(account)
    rules = get_ad_filter_config(db)
    if dry_run:
        res = filter_offline_directory(adapter, save_dir, rules=rules, dry_run=True)
    else:
        res: dict[str, Any] = {}
        with acquire_account_write(
            normalize_account_key(account.name),
            paths=[save_dir],
            owner=f"offline_ad_filter:{account.id}",
            wait_seconds=60.0,
        ):
            try:
                res = filter_offline_directory(adapter, save_dir, rules=rules, dry_run=False)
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
