"""本地目录适配器：把「容器内本地绝对路径」当 fid 用。

与 `app/extensions/adapters/base_adapter.py` 的原语**同签名语义**，方便 scanner / runner
按 `MonitorSource.source_type` 无差别切换（account 走网盘适配器，local 走本适配器）：

    ls_dir(pdir_fid, max_items=0)  -> {"code": 0, "data": {"list": [{"fid","file_name","dir","size","updated_at"}]}}
    mkdir(dir_path)                -> {"code": 0, "data": {"fid": <目录绝对路径>}}
    rename(fid, new_name)          -> {"code": 0, "data": {"fid": <新路径>, "file_name": new_name}}
    move_files(fids, to_pdir_fid)  -> {"code": 0, "message": "ok"}
    get_fids(file_paths)           -> [{"file_path": <入参原样>, "fid": <绝对路径>}]
    delete(filelist)               -> {"code": 0}

安全约定：
- 所有读写原语均经 `validate_local_organize_path()` 做 realpath 白名单校验，拒绝系统敏感目录与路径逃逸；
- `ls_dir` 跳过符号链接，防止软链跳出监控根目录；
- 失败不抛异常，返回 `code=-1` + `message`（与网盘适配器的响应字典语义一致）。
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime
from typing import Any, Iterable

from app.core.net_safety import validate_local_organize_path

logger = logging.getLogger(__name__)


def _norm(path: Any) -> str:
    """把路径归一成绝对路径（空值按根目录处理）。"""
    raw = str(path or "").strip()
    if not raw:
        return "/"
    return os.path.normpath(raw)


def _check_safe(path: str, *, label: str = "path") -> str | None:
    """返回错误消息（None 表示校验通过）。"""
    try:
        validate_local_organize_path(path, field_name=label)
    except ValueError as exc:
        return str(exc)
    return None


def _mtime_text(path: str) -> str:
    """更新时间统一成 `YYYY-mm-dd HH:MM:SS`（与网盘返回的 updated_at 同形）。"""
    try:
        return datetime.fromtimestamp(os.stat(path).st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError as _exc:
        logger.debug("handled exception at services/monitor_organize/local_adapter.py:53: %s", _exc)
        return ""


def _entry(full_path: str, name: str, *, is_dir: bool, size: int) -> dict[str, Any]:
    return {
        "fid": full_path,
        "file_name": name,
        "dir": bool(is_dir),
        "size": 0 if is_dir else int(size),
        "updated_at": _mtime_text(full_path),
    }


class LocalAdapter:
    """本地目录原语实现（路径即 fid，带 realpath 边界防护）。"""

    DRIVE_TYPE = "local"
    DRIVE_NAME = "本地目录"
    supports_move: bool = True

    def __init__(self, root: str | None = None) -> None:
        self.root = _norm(root) if root else None

    # -------------------------------------------------- 读取
    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs: Any) -> dict[str, Any]:
        """列目录一层；`max_items=0` 表示不限制。跳过符号链接避免目录逃逸。"""
        directory = _norm(pdir_fid)
        err = _check_safe(directory, label="dir_path")
        if err:
            return {"code": -1, "message": err, "data": {"list": []}}
        if not os.path.isdir(directory):
            return {"code": -1, "message": f"目录不存在：{directory}", "data": {"list": []}}
        try:
            names = sorted(os.listdir(directory))
        except OSError as exc:
            logger.warning("本地 ls_dir 失败 dir=%s: %s", directory, exc)
            return {"code": -1, "message": str(exc), "data": {"list": []}}

        if max_items and max_items > 0:
            names = names[:max_items]

        entries: list[dict[str, Any]] = []
        for name in names:
            full = os.path.join(directory, name)
            try:
                if os.path.islink(full):
                    logger.info("本地 ls_dir 跳过符号链接：%s", full)
                    continue
                is_dir = os.path.isdir(full)
                size = 0 if is_dir else os.path.getsize(full)
            except OSError as exc:  # 列目录过程中文件被删/无权限：跳过该条
                logger.warning("本地 ls_dir 跳过条目 path=%s: %s", full, exc)
                continue
            entries.append(_entry(full, name, is_dir=is_dir, size=size))
        return {"code": 0, "data": {"list": entries}}

    def get_fids(self, file_paths: Iterable[str]) -> list[dict[str, Any]]:
        """路径 → fid（本地 fid 就是绝对路径）；不存在或越界的路径不返回。"""
        items: list[dict[str, Any]] = []
        for path in file_paths or []:
            full = _norm(path)
            if _check_safe(full, label="file_path"):
                continue
            if os.path.exists(full):
                items.append({"file_path": str(path), "fid": full})
        return items

    # -------------------------------------------------- 写入
    def mkdir(self, dir_path: str) -> dict[str, Any]:
        """建目录（含缺失的父级）。"""
        target = _norm(dir_path)
        err = _check_safe(target, label="target_dir")
        if err:
            return {"code": -1, "message": err}
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as exc:
            logger.warning("本地 mkdir 失败 path=%s: %s", target, exc)
            return {"code": -1, "message": str(exc)}
        return {"code": 0, "data": {"fid": target}}

    def rename(self, fid: str, file_name: str) -> dict[str, Any]:
        """原地改名（同一个父目录内）。"""
        source = _norm(fid)
        new_name = str(file_name or "").strip()
        if not new_name:
            return {"code": -1, "message": "新文件名为空"}
        if os.sep in new_name or "/" in new_name or new_name in (".", ".."):
            return {"code": -1, "message": f"rename 只接受合法文件名，不接受路径：{new_name}"}
        err = _check_safe(source, label="source")
        if err:
            return {"code": -1, "message": err}
        if not os.path.exists(source):
            return {"code": -1, "message": f"文件不存在：{source}"}
        destination = os.path.join(os.path.dirname(source), new_name)
        err_dst = _check_safe(destination, label="destination")
        if err_dst:
            return {"code": -1, "message": err_dst}
        try:
            os.rename(source, destination)
        except OSError as exc:
            logger.warning("本地 rename 失败 src=%s dst=%s: %s", source, destination, exc)
            return {"code": -1, "message": str(exc)}
        return {"code": 0, "data": {"fid": destination, "file_name": new_name}}

    def move_files(self, fids: Iterable[str], to_pdir_fid: str) -> dict[str, Any]:
        """把文件移动到目标目录（同名覆盖交给上层的冲突策略决定）。"""
        target_dir = _norm(to_pdir_fid)
        err_dir = _check_safe(target_dir, label="target_dir")
        if err_dir:
            return {"code": -1, "message": err_dir}
        if not os.path.isdir(target_dir):
            return {"code": -1, "message": f"目标目录不存在：{target_dir}"}
        moved_destinations: list[str] = []
        for fid in fids or []:
            source = _norm(fid)
            err_src = _check_safe(source, label="source")
            if err_src:
                return {"code": -1, "message": err_src}
            if not os.path.exists(source):
                return {"code": -1, "message": f"文件不存在：{source}"}
            destination = os.path.join(target_dir, os.path.basename(source))
            err_dst = _check_safe(destination, label="destination")
            if err_dst:
                return {"code": -1, "message": err_dst}
            if os.path.abspath(source) == os.path.abspath(destination):
                moved_destinations.append(destination)
                continue
            try:
                shutil.move(source, destination)
            except (OSError, shutil.Error) as exc:
                logger.warning("本地 move 失败 src=%s dst=%s: %s", source, destination, exc)
                return {"code": -1, "message": str(exc)}
            moved_destinations.append(destination)
        data: dict[str, Any] = {"fids": moved_destinations}
        if moved_destinations:
            data["fid"] = moved_destinations[-1]
        return {"code": 0, "message": "ok", "data": data}

    def delete(self, filelist: Iterable[str]) -> dict[str, Any]:
        """删除文件或**空目录**（非空目录会失败，交给调用方判定是否继续向上）。"""
        for path in filelist or []:
            target = _norm(path)
            err = _check_safe(target, label="target")
            if err:
                return {"code": -1, "message": err}
            try:
                if os.path.islink(target) or os.path.isfile(target):
                    os.remove(target)
                elif os.path.isdir(target):
                    os.rmdir(target)
                else:
                    return {"code": -1, "message": f"路径不存在：{target}"}
            except OSError as exc:
                logger.warning("本地 delete 失败 path=%s: %s", target, exc)
                return {"code": -1, "message": str(exc)}
        return {"code": 0}


__all__ = ["LocalAdapter"]
