"""API-7 OpenList 通用只读播放逃生舱（v3.2.0 WP-4 · INV-43）。

严格物理隔离与零持锁出网约定：
1. 仅在原生盘直链解析失败（或原生账号全不可用）且用户显式配置了 OpenList 服务与路径映射时触发只读取链；
2. 全部外发请求过 `validate_openlist_outbound_url`（放行局域网 OpenList、开启 DNS 校验阻断云元数据 IP）与显式 timeout；
3. 读取 OpenList 配置与映射采用纯只读短会话 SELECT（严禁调用 `get_or_create` 写库），关闭 DB 会话后再发起远端 HTTP 请求；
4. 严禁写入或修改任何原生盘的 `drive_account_lsdir_cache` 或 `fid`，绝不污染原生盘元数据。
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
from typing import Any

from sqlalchemy.orm import Session

from app.db.session import session_scope
from app.extensions.plugins.openlist import OpenListEdgeReadonlyDriver
from app.services import pro_engine_bridge as _pro
from app.services.openlist_settings import (
    get_openlist_fallback_mappings,
    get_openlist_setting_readonly,
)

logger = logging.getLogger(__name__)


def _norm_posix(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return "/"
    if not s.startswith("/"):
        s = "/" + s
    out = posixpath.normpath(s)
    return "/" if out == "." else out


def parse_openlist_fallback_mappings(raw: Any) -> dict[str, str]:
    """解析 OpenList 回退映射配置（支持 JSON 字符串或 dict）。

    键格式支持：
    - `"189"` / `"115"` / `"quark"`（按驱动名映射到 OpenList 挂载根，如 `"/189"`）
    - `"189:/媒体库"`（按驱动+前缀映射到 OpenList 挂载子路径，如 `"/189/媒体库"`）
    """
    parsed: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except Exception as exc:
            logger.debug("parse_openlist_fallback_mappings invalid json: %s", exc)
            return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in parsed.items():
        key = str(k or "").strip()
        val = str(v or "").strip()
        if not key or not val:
            continue
        out[key] = _norm_posix(val)
    return out


def _read_db_openlist_snapshot(
    db: Session | None,
    *,
    session_bind: Any = None,
    need_mappings: bool = True,
) -> tuple[str, str, dict[str, str]]:
    """纯只读短会话读取 OpenList URL/Token 与映射，读完即释放数据库连接（绝不写库、绝不持锁出网）。"""

    def _query(sdb: Session) -> tuple[str, str, dict[str, str]]:
        item = get_openlist_setting_readonly(sdb)
        base_url = str(getattr(item, "url", "") or "").strip() if item is not None else ""
        token = str(getattr(item, "token", "") or "").strip() if item is not None else ""
        db_mappings = get_openlist_fallback_mappings(sdb) if need_mappings else {}
        return base_url, token, db_mappings

    if db is not None:
        return _query(db)
    with session_scope(bind=session_bind, auto_commit=False) as short_db:
        return _query(short_db)


def load_openlist_fallback_mappings(
    db: Session | None = None,
    *,
    session_bind: Any = None,
) -> dict[str, str]:
    """按优先级加载用户显式配置的 OpenList 播放回退映射：环境变量 > SystemConfig(openlist.fallback_mappings)。"""
    env_raw = os.getenv("OPENLIST_PLAYBACK_MAPPINGS", "").strip()
    if env_raw:
        env_map = parse_openlist_fallback_mappings(env_raw)
        if env_map:
            return env_map
    try:
        _, _, db_map = _read_db_openlist_snapshot(db, session_bind=session_bind, need_mappings=True)
        return db_map
    except Exception as exc:
        logger.debug("load_openlist_fallback_mappings skipped: %s", exc)
        return {}


def map_native_path_to_openlist(
    drive_key: str,
    file_path: str,
    mappings: dict[str, str],
) -> str | None:
    """将原生盘 `(drive_key, file_path)` 映射为 OpenList 挂载路径；未显式配置则返回 None。"""
    if not mappings:
        return None
    dk = str(drive_key or "").strip().lower()
    norm_file = _norm_posix(file_path)
    best_prefix_len = -1
    matched_path: str | None = None

    for raw_key, ol_mount in mappings.items():
        if ":" in raw_key:
            key_drive, key_prefix = raw_key.split(":", 1)
            if key_drive.strip().lower() != dk:
                continue
            norm_prefix = _norm_posix(key_prefix)
            if norm_file == norm_prefix or norm_file.startswith(norm_prefix.rstrip("/") + "/"):
                if len(norm_prefix) > best_prefix_len:
                    rel = norm_file[len(norm_prefix) :].lstrip("/")
                    matched_path = _norm_posix(posixpath.join(ol_mount, rel))
                    best_prefix_len = len(norm_prefix)
        elif raw_key.strip().lower() == dk:
            if 0 > best_prefix_len:
                rel = norm_file.lstrip("/")
                matched_path = _norm_posix(posixpath.join(ol_mount, rel))
                best_prefix_len = 0

    return matched_path


def resolve_openlist_readonly_download_spec(
    db: Session | None = None,
    *,
    session_bind: Any = None,
    drive_key: str,
    file_path: str,
    mappings: dict[str, str] | None = None,
    timeout_seconds: float = 10.0,
) -> dict[str, Any] | None:
    """API-7 播放兜底回退只读取链（Pro 能力）：短只读会话取快照后关闭 DB，再出网返回标准 DownloadSpec，绝不写原生盘缓存或 fid。"""
    if not _pro.enabled("openlist"):
        return None
    env_map: dict[str, str] = {}
    if mappings is None:
        env_raw = os.getenv("OPENLIST_PLAYBACK_MAPPINGS", "").strip()
        if env_raw:
            env_map = parse_openlist_fallback_mappings(env_raw)

    need_db_mappings = mappings is None and not env_map
    base_url, token, db_mappings = _read_db_openlist_snapshot(
        db,
        session_bind=session_bind,
        need_mappings=need_db_mappings,
    )
    eff_mappings = mappings if mappings is not None else (env_map or db_mappings)
    ol_path = map_native_path_to_openlist(drive_key, file_path, eff_mappings)
    if not ol_path or not base_url:
        return None

    try:
        driver = OpenListEdgeReadonlyDriver(
            url=base_url,
            token=token,
            timeout_seconds=timeout_seconds,
        )
        return driver.get_download_spec(ol_path)
    except Exception as exc:
        logger.warning(
            "[openlist_escape_hatch] readonly fallback failed drive=%s path=%s err=%s",
            drive_key,
            ol_path,
            exc,
        )
        return None
