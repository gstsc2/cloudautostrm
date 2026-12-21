"""v3.3.2 (UX-INV-2): O(1) 只读抽样 1 条有效 `.strm` 文件供 302 播放探针一键测速。

设计红线：
1. 零 `planned_tree` 构建、零后台任务提交（`background_jobs.running_total == 0`）；
2. 短会话读取有效 `strm_root_dir` 与最多 8 条 `strm_manifest_entries` 后立即退出会话，零长持 DB 连接跨磁盘 I/O；
3. 每条候选均做 `Path.resolve()` + `is_path_within(strict_child=True)` + `is_file()` 核验，自动跳过失效幽灵行；
4. 清单为空或全部失效时，回退 `iter_safe_strm_files` 有界扫描（最多 64 个 `.strm` / 1.0s 截止）；
5. 空库返回 HTTP 200 `{ok: False, empty: True, strm_rel_path: None, source: "empty"}`。
"""

from __future__ import annotations

import logging
from pathlib import Path
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import is_path_within
from app.db.session import session_scope
from app.services.dl302_strm_parts.manifest_paths import effective_manifest_rel_path
from app.models.strm_manifest_entry import StrmManifestEntry
from app.services.dl302_strm import load_effective_strm_config
from app.services.dl302_strm_parts.audit import iter_safe_strm_files
from app.services.dl302_strm_parts.manifest_store import compute_strm_root_key

logger = logging.getLogger(__name__)

_MANIFEST_SAMPLE_LIMIT = 8
_FALLBACK_SCAN_LIMIT = 64
_FALLBACK_SCAN_TIMEOUT_SEC = 1.0


def _load_root_and_manifest_candidates(db: Session) -> tuple[str, list[str]]:
    cfg = load_effective_strm_config(db)
    strm_root_raw = str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm"
    root_key = compute_strm_root_key(strm_root_raw)
    rows = (
        db.execute(
            select(effective_manifest_rel_path(StrmManifestEntry))
            .where(StrmManifestEntry.root_key == root_key)
            .order_by(StrmManifestEntry.updated_at.desc(), StrmManifestEntry.id.desc())
            .limit(_MANIFEST_SAMPLE_LIMIT)
        )
        .scalars()
        .all()
    )
    candidates = [str(item or "").strip() for item in rows if str(item or "").strip()]
    return strm_root_raw, candidates


def sample_one_strm_file(db: Session | None = None) -> dict[str, Any]:
    """O(1) 抽样 1 条磁盘真实存在的 `.strm` 相对路径。"""
    if db is not None:
        strm_root_raw, candidates = _load_root_and_manifest_candidates(db)
    else:
        with session_scope(auto_commit=False) as short_db:
            strm_root_raw, candidates = _load_root_and_manifest_candidates(short_db)

    root_path = Path(strm_root_raw)
    if not root_path.exists() or not root_path.is_dir():
        return {"ok": False, "empty": True, "strm_rel_path": None, "source": "empty"}

    try:
        resolved_root = root_path.resolve()
    except OSError as exc:
        logger.debug("sample_strm resolve root failed root=%s err=%s", strm_root_raw, exc)
        return {"ok": False, "empty": True, "strm_rel_path": None, "source": "empty"}

    for raw_rel in candidates:
        clean_rel = raw_rel.replace("\\", "/").lstrip("/")
        if not clean_rel or not clean_rel.lower().endswith(".strm"):
            continue
        try:
            cand = (resolved_root / clean_rel).resolve()
            if is_path_within(cand, resolved_root, strict_child=True) and cand.is_file():
                return {
                    "ok": True,
                    "empty": False,
                    "strm_rel_path": cand.relative_to(resolved_root).as_posix(),
                    "source": "manifest",
                }
        except OSError as exc:
            logger.debug("sample_strm manifest candidate skipped rel=%s err=%s", clean_rel, exc)
            continue

    deadline = time.monotonic() + _FALLBACK_SCAN_TIMEOUT_SEC
    for idx, (cand_path, rel_posix) in enumerate(iter_safe_strm_files(resolved_root, deadline=deadline)):
        if idx >= _FALLBACK_SCAN_LIMIT:
            break
        try:
            if cand_path.is_file():
                return {
                    "ok": True,
                    "empty": False,
                    "strm_rel_path": rel_posix,
                    "source": "scan",
                }
        except OSError as exc:
            logger.debug("sample_strm fallback scan candidate skipped rel=%s err=%s", rel_posix, exc)
            continue

    return {"ok": False, "empty": True, "strm_rel_path": None, "source": "empty"}
