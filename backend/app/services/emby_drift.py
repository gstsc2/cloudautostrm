"""v2.26.0 / C 方案：Emby 反向对账（第 4 方）。

现有 `three_way_reconcile` 覆盖「DB ↔ 网盘 ↔ `.strm`」三方；本模块补上**第 4 方 Emby 条目**，
用来发现两类漂移：

- `strm_only`：本地有 `.strm` 但 Emby 没有条目 —— 最常见（刚生成还没刷库），也可能是
  「用户在 Emby 里删了条目」留下的孤儿；
- `emby_only`：Emby 有条目但本地 `.strm` 已不在 —— 死条目，点开会 404。

**只报告，不自动删**：`emby_only` 到底该删条目还是该补文件，判断权交给人（自动删风险太大）。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Callable

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import mask_secrets, validate_outbound_url
from app.models.media_post import ExternalMediaTarget
from app.services.dl302_strm import load_effective_strm_config

logger = logging.getLogger(__name__)

_ITEM_TYPES = "Movie,Episode"
_PAGE = 500
_MAX_ITEMS = 500_000
_BARE_EPISODE = re.compile(r"^(?:s\d+e\d+|ep?\d+|第\d+集|\d+)(?:[ ._-]|$)", re.I)


def text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def suffix_index(local: set[str]) -> dict[str, str | None]:
    """建立「任意后缀 → 完整相对路径」索引。

    原因：Emby 媒体库的 Locations 可能指向 strm 根的子目录（例如
    `/media/strm/cloudautostrm/电影/外语电影`），此时从条目 Path 减去 location
    得到的相对路径比本地 rel 少几级；用后缀匹配才能正确对齐。
    """
    index: dict[str, str | None] = {}
    for rel in local:
        parts = rel.split("/")
        for i in range(len(parts)):
            suffix = "/".join(parts[i:])
            if index.setdefault(suffix, rel) != rel:
                index[suffix] = None
    return index


def build_strict_strm_match_index(
    local: set[str], *, is_safe_suffix: Callable[[str], bool], allowed: set[str] | None = None,
) -> dict[str, Any]:
    """一次性预建严格 STRM 匹配索引，将全库 Emby 对齐复杂度从 O(M*N) 降至 O(M+N)。"""
    rel_lower_map: dict[str, list[str]] = {}
    safe_suffix_unique: dict[str, str | None] = {}
    # 相同后缀必有相同文件名。增量时仍检查全库，仅为可能撞名的路径分配索引。
    names = None if allowed is None or allowed == local else {p.rsplit("/", 1)[-1].lower() for p in allowed}
    for rel in local:
        if names is not None and rel.rsplit("/", 1)[-1].lower() not in names:
            continue
        low = rel.lower()
        rel_lower_map.setdefault(low, []).append(rel)
        parts = [p for p in low.split("/") if p]
        for i in range(len(parts)):
            if len(parts) - i < 2:
                break
            suf = "/".join(parts[i:])
            if not is_safe_suffix(suf):
                continue
            if suf not in safe_suffix_unique:
                safe_suffix_unique[suf] = rel
            elif safe_suffix_unique[suf] != rel:
                safe_suffix_unique[suf] = None
    return {
        "scoped_names": names,
        "rel_lower_map": rel_lower_map,
        "safe_suffix_unique": safe_suffix_unique,
    }


def _path(value: Any) -> str:
    return text(value).replace("\\", "/").rstrip("/")


def select_emby_source(
    item: dict[str, Any], target_path: str, override: list[dict[str, Any]] | None = None,
    *, expected_media_source_id: str = "",
) -> tuple[dict[str, Any] | None, bool]:
    """先锁定条目版本，再核验 PlaybackInfo。路径和源 ID 任何一项冲突都不能接收。"""
    original = item.get("MediaSources") or []
    if not isinstance(original, list):
        return None, True
    sources = override if override is not None else original
    multi = len(original) > 1 or len(sources) > 1
    expected = _path(target_path or item.get("Path")).lower()
    source_id = text(item.get("MediaSourceId"))
    if source_id and expected_media_source_id and source_id != expected_media_source_id:
        return None, True
    source_id = source_id or text(expected_media_source_id)
    if override is not None and original:
        previous, _ = select_emby_source(item, target_path, expected_media_source_id=source_id)
        if previous is None:
            return None, True
        source_id = text(previous.get("Id")) or source_id
        expected = expected or _path(previous.get("Path")).lower()
    if not sources and override is None:
        return {}, False  # 允许读取条目级缓存，或继续探测未入库的媒体流。
    valid = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        path = _path(source.get("Path")).lower()
        sid = text(source.get("Id"))
        if (expected and path and path != expected) or (source_id and sid and sid != source_id):
            continue
        if source_id and not sid and not (expected and path == expected):
            continue
        # 路径已核实时，保留上次明确给出的源 ID，即使本页省略了这个字段。
        valid.append({**source, "Id": source_id} if source_id and not sid else source)
    if not multi:
        return (valid[0], False) if valid else (None, True)
    by_path = [s for s in valid if expected and _path(s.get("Path")).lower() == expected]
    if len(by_path) == 1:
        return by_path[0], True
    # Jellyfin 有时用条目 ID 作为默认源 ID。只在没有明确版本时用于消歧。
    lookup = source_id or text(item.get("Id"))
    by_id = [s for s in (by_path or valid) if lookup and text(s.get("Id")) == lookup]
    if len(by_id) == 1:
        return by_id[0], True
    return None, True


class StrmMatches:
    """全库索引用于消歧，只有 allowed 中的路径可成为写入目标。"""

    FULL_PATH = 2
    MAPPED = 3

    def __init__(
        self, allowed: set[str], index: dict[str, Any], *, strm_root_dir: str = "",
        path_prefix: str = "", strm_path_map: Any = None,
    ) -> None:
        self.allowed = allowed
        self.names = index.get("scoped_names")
        self.by_rel = index["rel_lower_map"]
        self.by_suffix = index["safe_suffix_unique"]
        self.root = _path(strm_root_dir)
        self.prefix = _path(path_prefix)
        self.mappings: list[tuple[str, str]] = []
        if strm_path_map:
            from app.services.media_post.refresh import parse_strm_path_map

            self.mappings = sorted(
                [(_path(src), _path(dst)) for src, dst in parse_strm_path_map(strm_path_map)],
                key=lambda pair: len(pair[1]), reverse=True,
            )
        self.best: dict[str, tuple[int, dict[str, Any] | None]] = {}
        self.ambiguous_skipped = 0
        self.unmatched = 0

    def _exact(self, rel: str, rank: int) -> tuple[str | None, int]:
        hits = self.by_rel.get(rel.lower(), ())
        if len(hits) > 1:
            return None, -1
        if not hits:
            return None, -1 if self.by_suffix.get(rel.lower(), "") is None else 0
        return (hits[0] if hits[0] in self.allowed else None), rank

    def resolve(self, path: str, locations: list[str]) -> tuple[str | None, int]:
        """只接受显式映射或完整本地相对路径。负值表示歧义。"""
        norm = _path(path)
        low = norm.lower()
        if not low.endswith(".strm") or ".." in low.split("/"):
            return None, 0
        mapped: set[str] = set()
        longest = -1
        for src, dst in self.mappings:
            if len(dst) < longest:
                break
            if low.startswith(dst.lower() + "/"):
                longest = len(dst)
                local = src + norm[len(dst):]
                if self.root and local.lower().startswith(self.root.lower() + "/"):
                    local = local[len(self.root):]
                mapped.add(local.lstrip("/"))
        if mapped:
            # 显式映射即使指向未变更、范围外或不存在的文件，也不能丢弃父目录再猜。
            return self._exact(mapped.pop(), self.MAPPED) if len(mapped) == 1 else (None, -1)
        for prefix in (self.prefix, self.root):
            if prefix and low.startswith(prefix.lower() + "/"):
                return self._exact(norm[len(prefix) + 1:], self.MAPPED)

        # 保留 Location 本身携带的分类信息，不得剥掉 Location 下的分类再尝试短后缀。
        anchors = (_path(loc).lower() for loc in locations)
        anchor = max((loc for loc in anchors if low.startswith(loc + "/")), key=len, default=None)
        tail = low[len(anchor) + 1:] if anchor is not None else None
        parts = low.strip("/").split("/")
        for i in range(len(parts) - 1):
            suffix = "/".join(parts[i:])
            if tail is not None and len(suffix) < len(tail):
                break
            if suffix not in self.by_suffix:
                continue
            rel = self.by_suffix[suffix]
            if rel is None:
                return None, -1
            if rel.lower() == suffix:
                return (rel if rel in self.allowed else None), self.FULL_PATH
            # Location 是媒体服务器的子库边界，不足以证明两个不同的盘目录相等。
            if suffix == tail:
                return None, -1
        if tail and "/" not in tail and not _BARE_EPISODE.match(tail):
            # 仅直接位于库根下的文件可按精确文件名命中，不搜索其他目录。
            return self._exact(tail, self.FULL_PATH)
        return None, 0

    def consume(self, rows: list[dict[str, Any]], locations: list[str]) -> None:
        for item in rows:
            if not isinstance(item, dict) or not item.get("Path"):
                continue
            rel, rank = self.resolve(item["Path"], locations)
            if not rel:
                if rank < 0:
                    self.ambiguous_skipped += 1
                elif rank == 0 and self.names is None:
                    self.unmatched += 1
                continue
            old_rank, old = self.best.get(rel, (0, None))
            if rank > old_rank:
                self.best[rel] = rank, item
            elif rank == old_rank and old is not None:
                # 同一条目可出现在多个子库或两次检索中。不同条目同级撞名时拒写。
                if old.get("Id") != item.get("Id") or _path(old["Path"]) != _path(item["Path"]) or (
                    not item.get("Id") and old != item
                ):
                    self.best[rel] = rank, None

    def remaining(self) -> set[str]:
        return self.allowed - {rel for rel, (rank, item) in self.best.items() if rank >= self.FULL_PATH and item is not None}

    def results(self, stats: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        resolved = [
            (rel, item) for rel, (_, item) in self.best.items()
            if item is not None and select_emby_source(item, item["Path"])[0] is not None
        ]
        stats["ambiguous_skipped"] = self.ambiguous_skipped + len(self.best) - len(resolved)
        stats["unmatched"] = self.unmatched
        return resolved


def local_strm_paths(root: Path) -> set[str]:
    """全库只枚举文件名。遇到不可读目录时不能用残缺索引判定唯一性。"""
    if not root.exists():
        return set()

    def fail(exc: OSError) -> None:
        raise exc

    out: set[str] = set()
    for directory, dirs, files in os.walk(root, onerror=fail):
        if os.name == "nt" and hasattr(os.path, "isjunction"):
            dirs[:] = [name for name in dirs if not os.path.isjunction(os.path.join(directory, name))]
        parent = Path(directory).relative_to(root)
        out.update((parent / name).as_posix() for name in files if name.lower().endswith(".strm"))
    return out


def _request_timeout(timeout: float) -> tuple[float, float]:
    return min(5.0, timeout), timeout


def emby_libraries(url: str, token: str, timeout: int) -> list[dict[str, Any]]:
    resp = requests.get(
        f"{url}/emby/Library/VirtualFolders",
        headers={"X-Emby-Token": token},
        timeout=_request_timeout(timeout),
        allow_redirects=False,
    )
    resp.raise_for_status()
    raw = resp.json()
    rows = raw if isinstance(raw, list) else (raw.get("Items") if isinstance(raw, dict) else [])
    libs = []
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        lid = text(item.get("ItemId") or item.get("Id"))
        if not lid:
            continue
        libs.append(
            {
                "id": lid,
                "name": text(item.get("Name")),
                "locations": [text(p) for p in (item.get("Locations") or []) if text(p)],
            }
        )
    return libs


# 兼容旧私有符号别名
_text = text
_suffix_index = suffix_index
_local_strm_paths = local_strm_paths
_emby_libraries = emby_libraries


class EmbyItems(list[dict[str, Any]]):
    """保持列表接口，同时让调用方区分完整结果与安全上限截断。"""

    truncated = False
    remaining: int | None = 0

    @property
    def partial(self) -> bool:
        return self.truncated


def read_emby_pages(fetch: Callable[[int, int], Any], *, names: set[str] | None = None) -> EmbyItems:
    items = EmbyItems()
    start = total = 0
    previous_page: set[str] | None = None
    while True:
        limit = min(_PAGE, _MAX_ITEMS - start)
        try:
            raw = fetch(start, limit)
        except Exception as exc:
            reason = mask_secrets(str(exc) or type(exc).__name__)[:120]
            raise RuntimeError(f"从第 {start + 1} 项开始读取失败：{reason}") from exc
        rows = raw.get("Items") if isinstance(raw, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"媒体库第 {start + 1} 项起返回的列表无效")
        total = max(total, int(raw.get("TotalRecordCount") or 0))
        if not rows:
            if start < total:
                items.truncated, items.remaining = True, total - start
            break
        # 在按文件名过滤前检查原始页。部分服务器会忽略 StartIndex，甚至重排同一页。
        page = {text(row.get("Id")) or _path(row.get("Path")) for row in rows}
        if page == previous_page and "" not in page:
            items.truncated = True
            items.remaining = total - start if total > start else None
            break
        previous_page = page
        count = min(len(rows), _MAX_ITEMS - start)
        # 按原始行数推进分页。限定目录时尽早释放无关条目的媒体流数据。
        if names is None:
            items.extend(rows[:count])
        else:
            items.extend(row for row in rows[:count] if _path(row.get("Path")).rsplit("/", 1)[-1].lower() in names)
        start += count
        if count < len(rows) or (start >= _MAX_ITEMS and (not total or start < total)):
            items.truncated = True
            items.remaining = total - start if total > start else None
            break
        if total > 0 and start >= total:
            break
    return items


def library_result(lib: dict[str, Any], items: EmbyItems | None = None, *, error: Exception | None = None) -> dict[str, Any]:
    result = {"id": lib.get("id"), "name": lib.get("name"), "ok": error is None}
    if error is not None:
        result["message"] = mask_secrets(str(error) or type(error).__name__)[:140]
    elif getattr(items, "truncated", False):
        result.update(partial=True, truncated=True, remaining=items.remaining)
    return result


def read_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    failed = sum(row.get("failed_libraries", int(not row["ok"])) for row in rows)
    truncated = [row for row in rows if row.get("truncated")]
    remaining = [row["remaining"] for row in truncated]
    return {
        "failed_libraries": failed,
        "partial": any(not row["ok"] or row.get("partial") for row in rows),
        "truncated": bool(truncated),
        "remaining": None if None in remaining else sum(remaining),
    }


def incomplete_message(stats: dict[str, Any]) -> str:
    parts = []
    if stats["failed_libraries"]:
        parts.append(f"{stats['failed_libraries']} 个媒体库读取失败")
    if stats["truncated"]:
        count = stats["remaining"]
        parts.append("列表未读完，" + (f"剩余 {count} 项" if count is not None else "剩余数量未知"))
    return "，".join(parts) or "部分目标读取失败"


def _emby_items(url: str, token: str, library_id: str, timeout: int) -> EmbyItems:
    def fetch(start: int, limit: int) -> Any:
        resp = requests.get(
            f"{url}/emby/Items",
            params={
                "ParentId": library_id,
                "Recursive": "true",
                "IncludeItemTypes": _ITEM_TYPES,
                "Fields": "Path",
                "EnableImages": "false",
                "Limit": limit,
                "StartIndex": start,
            },
            headers={"X-Emby-Token": token},
            timeout=_request_timeout(timeout),
            allow_redirects=False,
        )
        resp.raise_for_status()
        return resp.json()

    return read_emby_pages(fetch)


def build_emby_drift_report(db: Session, *, sample_limit: int = 20, timeout: int = 25) -> dict[str, Any]:
    """对账 Emby 条目 vs 本地 `.strm`，只报告不修改（提前提取目标并释放 DB 事务后再做磁盘/HTTP I/O）。"""
    cfg = load_effective_strm_config(db, create_if_missing=False)
    root = Path(str(cfg.get("strm_root_dir") or "/strm"))
    # 只对账「本项目 strm 目录下」的条目：容器内根是 `/strm`，Emby 侧看到的是
    # `/media/strm/cloudautostrm/...`；其它业务线的库（如 `/media/115/...`）一律跳过。
    markers = ("/strm/", "/" + root.name + "/")

    targets = db.execute(
        select(ExternalMediaTarget).where(
            ExternalMediaTarget.enabled.is_(True),
            ExternalMediaTarget.kind == "emby",
        )
    ).scalars().all()
    raw_targets = [
        (
            getattr(t, "id", None),
            _text(getattr(t, "name", "")),
            _text(getattr(t, "url", "")).rstrip("/"),
            _text(getattr(t, "token", "")),
        )
        for t in targets
    ]
    # 释放只读事务，避免遍历大量 .strm 或请求 Emby HTTP 时长期占住 SQLite 读快照/连接
    db.commit()

    local = _local_strm_paths(root) if raw_targets else set()
    local_index = _suffix_index(local)

    report: dict[str, Any] = {
        "ok": True,
        "strm_root": str(root),
        "local_strm_count": len(local),
        "targets": [],
        **read_summary([]),
        "strm_only_total": 0,
        "emby_only_total": 0,
        "strm_only_samples": [],
        "emby_only_samples": [],
        "message": "",
    }
    if not raw_targets:
        report["message"] = "没有启用中的 Emby 媒体库目标，跳过对账"
        return report

    strm_only_all: list[str] = []
    emby_only_all: list[str] = []

    for tid, tname, turl, ttoken in raw_targets:
        url = _text(turl).rstrip("/")
        token = _text(ttoken)
        entry: dict[str, Any] = {"target_id": tid, "name": _text(tname), "ok": True}
        if not url or not token:
            entry.update({"ok": False, "message": "缺少 url 或 token"})
            report["targets"].append(entry)
            continue
        try:
            validate_outbound_url(url)
            libs = _emby_libraries(url, token, timeout)
        except Exception as exc:
            entry.update({"ok": False, "message": f"读取媒体库失败：{mask_secrets(str(exc))}"[:200]})
            report["targets"].append(entry)
            continue

        emby_rel: set[str] = set()
        lib_stats: list[dict[str, Any]] = []
        ignored_total = 0
        ambiguous = 0
        for lib in libs:
            locs = [loc.rstrip("/") for loc in lib["locations"] if loc]
            if not locs:
                continue
            try:
                items = _emby_items(url, token, lib["id"], timeout)
            except Exception as exc:
                lib_stats.append(library_result(lib, error=exc))
                continue
            counted = 0
            ignored = 0
            for item in items:
                path = _text(item.get("Path"))
                if not path or not path.endswith(".strm"):
                    continue
                if not any(m in path for m in markers):
                    ignored += 1  # 属于其它业务线/其它媒体库，不参与本项目对账
                    continue
                for loc in locs:
                    if path.startswith(loc + "/"):
                        rel = path[len(loc) + 1 :]
                        # 子库根可能已包含盘名，补齐的每一级都必须实际出现在原路径中。
                        hit = local_index.get(rel, rel)
                        if hit is None or hit != rel or ("/" not in rel and _BARE_EPISODE.match(rel)):
                            # 相同后缀的子库优先核对 Location 中包含的完整本地目录。
                            parts = path.strip("/").split("/")
                            full = [s for i in range(len(parts) - 1) if (s := "/".join(parts[i:])) in local]
                            if len(full) != 1:
                                ambiguous += 1
                                break
                            hit = full[0]
                        emby_rel.add(hit)
                        counted += 1
                        break
            ignored_total += ignored
            lib_stats.append(
                {**library_result(lib, items), "strm_items": counted, "ignored_items": ignored}
            )

        entry.update(read_summary(lib_stats))
        if not lib_stats:
            entry.update(ok=False, partial=True, message="没有可对账的媒体库目录")
        elif entry["partial"]:
            reason = next((lib["message"] for lib in lib_stats if not lib["ok"]), "")
            entry.update(ok=False, message=incomplete_message(entry) + (f"（{reason}）" if reason else ""))

        entry["ambiguous_skipped"] = ambiguous
        if ambiguous and entry["ok"]:
            entry.update(ok=False, partial=True, message=f"{ambiguous} 项路径有多个候选，未判断缺失")
        strm_only = sorted(local - emby_rel) if entry["ok"] else []
        emby_only = sorted(emby_rel - local) if entry["ok"] else []
        entry.update(
            {
                "libraries": lib_stats,
                "emby_strm_count": len(emby_rel),
                "ignored_items": ignored_total,
                "strm_only": len(strm_only),
                "emby_only": len(emby_only),
            }
        )
        report["targets"].append(entry)
        strm_only_all.extend(strm_only)
        emby_only_all.extend(emby_only)

    failed_targets = [t for t in report["targets"] if not t.get("ok")]
    report.update(read_summary(report["targets"]))
    report["ambiguous_skipped"] = sum(t.get("ambiguous_skipped", 0) for t in report["targets"])
    report["ok"] = not failed_targets
    report["strm_only_total"] = len(set(strm_only_all))
    report["emby_only_total"] = len(set(emby_only_all))
    report["strm_only_samples"] = sorted(set(strm_only_all))[:sample_limit]
    report["emby_only_samples"] = sorted(set(emby_only_all))[:sample_limit]
    if failed_targets:
        reason = next((t["message"] for t in failed_targets if t.get("message")), "")
        details = reason if len(failed_targets) == 1 and reason else incomplete_message(report)
        report["message"] = f"Emby 对账未完成：{details}，未对不完整的目标判断缺失"
    else:
        report["message"] = (
            f"Emby 对账完成：本地 {len(local)} 个 .strm，"
            f"Emby 缺失 {report['strm_only_total']} 个、死条目 {report['emby_only_total']} 个"
        )
    return report


def reconcile_emby_drift(db: Session, *, action: str = "refresh_emby", trigger: str = "manual") -> dict[str, Any]:
    """v2.40.0: Emby 漂移一键安全对齐（refresh_emby 刷库补齐/清死条 | prune_stale_cache 清理过期台账与刮削索引）。"""
    from sqlalchemy import delete as sa_delete
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.models.monitor_file_record import MonitorFileRecord
    from app.models.monitor_source import MonitorSource
    from app.services.media_post.refresh import refresh_all_enabled
    from app.services.media_sync_hooks import prune_dead_strm_scrape_items, resolve_strm_root_dir

    act = str(action or "").strip().lower()
    if act == "refresh_emby":
        ref = refresh_all_enabled(db, paths=None, trigger=f"emby_drift:{trigger}")
        db.commit()
        return {
            "ok": bool(ref.get("ok")),
            "action": act,
            "refreshed_targets": int(ref.get("success") or 0),
            "failed_targets": int(ref.get("failed") or 0),
            "message": f"已触发 {ref.get('success', 0)} 个媒体库目标刷库（失败 {ref.get('failed', 0)}）",
        }

    if act == "prune_stale_cache":
        strm_root = resolve_strm_root_dir(db)
        pruned_scrape = prune_dead_strm_scrape_items(db, strm_root=strm_root)

        # 清理在有 lsdir_cache 账号上已彻底消失的历史 MonitorFileRecord（绝不触碰网盘）
        acc_map = {str(a.name or "").strip(): int(a.id) for a in db.execute(select(DriveAccount)).scalars().all()}
        cache_aids = set(int(x) for x in db.execute(select(DriveAccountLsdirCache.account_id).distinct()).scalars().all())
        cached_paths: dict[int, set[str]] = {aid: set() for aid in cache_aids}
        all_cached_paths: set[str] = set()
        if cache_aids:
            for r_aid, r_fp in db.execute(
                select(DriveAccountLsdirCache.account_id, DriveAccountLsdirCache.full_path).where(
                    DriveAccountLsdirCache.is_dir.is_(False)
                )
            ).all():
                norm = ("/" + str(r_fp or "").replace("\\", "/").strip("/")).lower()
                cached_paths.setdefault(int(r_aid), set()).add(norm)
                all_cached_paths.add(norm)

        stale_mfr_ids: list[int] = []
        mrows = db.execute(
            select(
                MonitorFileRecord.id,
                MonitorFileRecord.dest_path,
                MonitorFileRecord.plan_json,
                MonitorSource.source_type,
                MonitorSource.account_name,
            )
            .outerjoin(MonitorSource, MonitorFileRecord.source_id == MonitorSource.id)
            .where(MonitorFileRecord.status.in_(("applied", "organized", "done")))
        ).all()
        for mid, dp, pjson, stype, aname in mrows:
            tp = str(dp or "").strip()
            if not tp:
                continue
            if str(stype or "account").lower() in ("local", "offline"):
                if not Path(tp).is_file():
                    stale_mfr_ids.append(int(mid))
            else:
                # 优先取 plan_json 中记录的实际目标账号，避免跨账号整理时误按源账号缓存删掉有效台账
                target_acc_name = ""
                if pjson:
                    try:
                        pj = json.loads(pjson)
                        if isinstance(pj, dict):
                            target_acc_name = str(pj.get("target_account_name") or pj.get("target_account") or "").strip()
                    except (ValueError, TypeError):
                        target_acc_name = ""
                eff_acc_name = target_acc_name or str(aname or "").strip()
                aid = acc_map.get(eff_acc_name) if eff_acc_name else None
                if aid is not None and aid in cache_aids:
                    norm = ("/" + tp.replace("\\", "/").strip("/")).lower()
                    # 若在目标/源账号缓存中不存在，但仍在其他任意已缓存账号中存在（跨账号落盘），保护不误删
                    if norm not in cached_paths.get(aid, set()) and norm not in all_cached_paths:
                        stale_mfr_ids.append(int(mid))

        pruned_mfr = 0
        for i in range(0, len(stale_mfr_ids), 500):
            batch = stale_mfr_ids[i:i + 500]
            res = db.execute(sa_delete(MonitorFileRecord).where(MonitorFileRecord.id.in_(batch)))
            pruned_mfr += res.rowcount
        db.commit()
        return {
            "ok": True,
            "action": act,
            "pruned_scrape_items": pruned_scrape,
            "pruned_monitor_records": pruned_mfr,
            "message": f"已清理失效刮削索引 {pruned_scrape} 条、已删文件的过期入库台账 {pruned_mfr} 条（未动网盘文件）",
        }

    return {"ok": False, "action": act, "message": f"不支持的对齐动作：{act}"}


__all__ = ["build_emby_drift_report", "reconcile_emby_drift"]
