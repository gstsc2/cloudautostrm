"""只计算一次最终相对路径和播放地址。两个落盘端都直接消费投影结果。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
import unicodedata

from app.models.drive_account import DriveAccount
from app.services import dl302_strm as strm
from app.services.dl302_settings import extract_dl302_strm_output_subdir, extract_strm_preserve_scan_root
from app.services.dl302_strm_parts.manifest_store import compute_rel_path_hash
from app.services.dl302_strm_parts.ownership import account_rank, render
from app.services.dl302_strm_parts.streaming_writer import scope_scan_output

from .contracts import RankTuple, StrmProjectionItem


@dataclass(frozen=True, slots=True)
class ProjectionAccount:
    """开始扫描前取值，逐页扫描期间无需持有数据库会话。"""

    id: int
    drive_type: str
    name: str
    priority: int = 100
    output_subdir: str = ""
    preserve_scan_root: bool = False

    @classmethod
    def from_account(cls, account: DriveAccount) -> ProjectionAccount:
        priority, aid = account_rank(account)
        return cls(aid, account.drive_type, account.name, priority,
                   extract_dl302_strm_output_subdir(account), extract_strm_preserve_scan_root(account))


def scan_order(accounts: Iterable[ProjectionAccount]) -> list[ProjectionAccount]:
    """共享根先扫高优先级账号，避免先发布低优先级副本触发媒体分析。"""
    return sorted(accounts, key=account_rank)


_INVALID = str.maketrans('<>:"\\|?*', '＜＞：＂＼｜？＊')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


def _disk_component(part: str) -> str:
    name = "".join("_" if unicodedata.category(c) == "Cc" else c for c in part.translate(_INVALID))
    name = name.rstrip(" .") or "_"
    return "_" + name if name.partition(".")[0].upper() in _RESERVED else name


def project_strm(
    account: ProjectionAccount,
    config: Mapping[str, Any],
    *,
    full_path: str,
    source_id: str,
    source_epoch: int,
    scan_base_path: str = "/",
    use_full_path_for_url: bool = False,
    fid: str = "",
    pick_code: str = "",
    size: int = 0,
    quality_score: int = 0,
    updated_unix: int = 0,
) -> StrmProjectionItem:
    """投影已通过媒体筛选的单个源。只有真实网盘 fid 可用于签名，不能拿路径键冒充。"""
    for path in (full_path, scan_base_path, account.output_subdir):
        if any(c in path for c in "\x00\r\n") or ".." in path.replace("\\", "/").split("/"):
            raise ValueError("媒体路径包含无效字符或上级目录")
    if account.output_subdir.startswith(("/", "\\")) or "\\" in account.output_subdir:
        raise ValueError("输出目录必须是相对路径")
    full = strm._normalize_relative_media_path(full_path)
    rel = strm._to_relative_media_path(full, scan_base_path)
    if not rel or rel == "/" or strm.is_staging_path(full) or full.startswith("/_回收/"):
        raise ValueError("文件不在可投影的媒体范围内")
    mode = strm._normalize_strm_mode(config.get("strm_mode", "independent"))
    output = strm._normalize_strm_output_relative_path(rel)
    key = scope_scan_output(account.output_subdir, scan_base_path,
                            strm._media_path_to_strm_relative_path(output), account.preserve_scan_root)
    if mode == "independent" and str(config.get("strm_layout") or "").strip().lower() != "flat":
        name = strm._sanitize_path_segment(account.name.strip() or f"account-{account.id}")
        key = strm._join_relative_output(name, key)
    # 截断只作用于落盘名。播放路径保留真实后缀、未截断的中文和原始特殊字符。
    safe = "/".join(strm._safe_strm_path_parts([_disk_component(p) for p in PurePosixPath(key).parts]))
    url = render(config, mode, account, full if use_full_path_for_url else rel,
                 fid, pick_code, size, full.lower().endswith(".cas"))
    return StrmProjectionItem(
        rel_key_hash=compute_rel_path_hash(safe), rel_path=safe, strm_content=url,
        account_id=account.id, source_id=source_id, source_epoch=source_epoch,
        rank_tuple=RankTuple(account_priority=account.priority, quality_score=quality_score,
                             size=size, updated_unix=updated_unix),
        op="upsert",
    )
