"""执行：把计划表落到网盘（mkdir / rename / move_files），支持 dry-run 与冲突策略。

设计要点：
- 只用适配器原语（ls_dir / get_fids / mkdir / rename / move_files），不直接写死某个网盘；
- 目录句柄按「完整路径」缓存，避免同一批里重复 mkdir；
- 冲突策略 skip（默认）/ replace / coexist；
- dry-run 只调 ls_dir 探测目标目录，不做任何写操作。
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import posixpath
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

CONFLICT_POLICIES = ("skip", "replace", "coexist", "redundant", "upgrade")

# 动作级重试次数：网盘对「刚由系统创建的目标目录」首次移动常常失败一次，重试即成功
DEFAULT_RETRIES = 2

# 伴随字幕扩展名默认白名单（与视频同 stem 或同 stem.<lang> 匹配）
DEFAULT_SIDECAR_EXTS: tuple[str, ...] = (".srt", ".ass", ".ssa", ".sub", ".vtt", ".sup", ".idx")

_RE_WIN_DRIVE = re.compile(r"^[A-Za-z]:")


@dataclass(slots=True)
class ApplyOutcome:
    """单个计划项的执行结果。"""

    status: str = "skipped"  # applied / skipped / failed / redundant / needs_confirm / unsupported
    dest_path: str = ""
    dest_fid: str | None = None
    error: str = ""
    message: str = ""
    old_redundant_path: str = ""
    old_redundant_fid: str | None = None
    old_origin_name: str = ""
    old_size: int = 0


def _is_rate_limit_error(exc: Exception) -> bool:
    txt = str(exc or "").lower()
    return any(k in txt for k in ("429", "too many request", "rate limit", "throttl", "频繁", "限流", "请求过快"))


def _call_with_retry(
    fn: Any,
    *args: Any,
    retries: int = DEFAULT_RETRIES,
    backoff: bool = True,
    **kwargs: Any,
) -> Any:
    """有限次重试 + 指数退避（429/限流拉长退避）；NotImplementedError 直接透传不重试。"""
    attempts = max(1, int(retries))
    last_exc: Exception | None = None
    skip_sleep = (not backoff) or (os.getenv("XXM_TESTING") == "1")
    for attempt in range(attempts):
        try:
            return fn(*args, **kwargs)
        except NotImplementedError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网盘客户端异常类型不统一
            last_exc = exc
            if attempt + 1 < attempts:
                if not skip_sleep:
                    delay = (1.5 if attempt == 0 else 3.5) if _is_rate_limit_error(exc) else (0.5 if attempt == 0 else 1.2)
                    time.sleep(delay)
                logger.warning("动作失败，准备第 %s 次重试：%s", attempt + 2, exc)
    assert last_exc is not None
    raise last_exc


def norm_join(base: str, *parts: str) -> str:
    """拼接网盘或本地绝对路径；POSIX/网盘统一成 /a/b/c，Windows 盘符路径保持 C:/a/b/c。"""
    base_clean = str(base or "").strip().replace("\\", "/")
    win_drive = ""
    if _RE_WIN_DRIVE.match(base_clean):
        win_drive = base_clean[:2]
        base_rest = base_clean[2:].strip("/")
    else:
        base_rest = base_clean.strip("/")

    pieces = [base_rest] if base_rest else []
    for p in parts:
        cleaned = str(p or "").strip().replace("\\", "/").strip("/")
        if cleaned:
            pieces.append(cleaned)
    joined = posixpath.join(*pieces) if pieces else ""
    if win_drive:
        return f"{win_drive}/{joined}" if joined else f"{win_drive}/"
    return "/" + joined.lstrip("/")


def _is_path_fid(val: str) -> bool:
    norm = str(val or "").strip().replace("\\", "/")
    return bool(norm) and (norm.startswith("/") or bool(_RE_WIN_DRIVE.match(norm)))


def _derive_renamed_fid(old_fid: str, new_name: str, resp_data: Any) -> str:
    """P0-R1: 推导 rename 后的新 fid（优先采用适配器返回的 data.fid；路径型 fid 缺失返回时自动推导新路径）。"""
    if isinstance(resp_data, dict):
        returned = resp_data.get("fid")
        if returned:
            return str(returned)
    raw = str(old_fid or "").strip()
    if not raw:
        return raw
    norm_raw = raw.replace("\\", "/")
    if norm_raw.startswith("/") or _RE_WIN_DRIVE.match(norm_raw):
        parent = posixpath.dirname(norm_raw.rstrip("/"))
        if _RE_WIN_DRIVE.match(norm_raw) and (not parent or parent == norm_raw[:2]):
            parent = f"{norm_raw[:2]}/"
        elif not parent:
            parent = "/"
        return norm_join(parent, new_name)
    return raw


def _norm_compare_fid(val: str) -> str:
    text = str(val or "").strip().replace("\\", "/")
    if text != "/" and not (_RE_WIN_DRIVE.match(text) and len(text) <= 3):
        text = text.rstrip("/")
    return text


def _filter_safe_backup_fids(
    staged_backups: list[tuple[str, str]],
    *,
    dest_path: str,
    move_fid: str,
    source_fid: str,
) -> list[str]:
    """P0-R1 硬断言：清理 replace 占位旧文件前，严禁删除与最终落盘路径或源/新 fid 相同的目标。"""
    protected = {
        _norm_compare_fid(dest_path),
        _norm_compare_fid(move_fid),
        _norm_compare_fid(source_fid),
    }
    protected.discard("")
    safe: list[str] = []
    for bf, _orig_name in staged_backups:
        if not bf:
            continue
        if _norm_compare_fid(bf) in protected or bf == dest_path or bf == move_fid or bf == source_fid:
            logger.error(
                "replace 安全硬断言命中：拒绝删除与目标或源文件冲突的 fid=%s dest=%s move_fid=%s",
                bf,
                dest_path,
                move_fid,
            )
            continue
        safe.append(bf)
    return safe


def path_to_fid(adapter: Any, path: str) -> str | None:
    """把网盘路径换成 fid（get_fids 原语）。"""
    try:
        items = adapter.get_fids([path]) or []
    except Exception as exc:  # 网络/鉴权异常只记录，交给上层决定
        logger.warning("get_fids 失败 path=%s: %s", path, exc)
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        fid = item.get("fid") or item.get("fs_id") or item.get("file_id") or item.get("id")
        if fid:
            return str(fid)
    return None


def resolve_fid_by_lsdir(adapter: Any, path: str) -> str | None:
    """R2-24 兜底：当 get_fids/path_list 解析不到新改名/冗余路径时，逐层 ls_dir 精确匹配 fid。"""
    norm = str(path or "").strip().replace("\\", "/")
    if not norm:
        return None
    segments = [seg for seg in norm.strip("/").split("/") if seg]
    if not segments:
        return path_to_fid(adapter, "/") or "0"

    # 从最深的可解析父目录起步，尽量少调 ls_dir
    cur_fid: str | None = None
    start_idx = 0
    for idx in range(len(segments) - 1, 0, -1):
        prefix = "/" + "/".join(segments[:idx])
        found = path_to_fid(adapter, prefix)
        if found:
            cur_fid = found
            start_idx = idx
            break
    if not cur_fid:
        cur_fid = path_to_fid(adapter, "/") or "0"
        start_idx = 0

    for seg in segments[start_idx:]:
        entries = _list_entries(adapter, cur_fid)
        matched_fid: str | None = None
        for entry in entries:
            if _entry_name(entry) == seg:
                raw_fid = entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id")
                if raw_fid:
                    matched_fid = str(raw_fid)
                    break
        if not matched_fid:
            return None
        cur_fid = matched_fid
    return cur_fid


def resolve_fid_with_fallback(adapter: Any, path: str) -> str | None:
    """优先 get_fids，失败时回退逐层 ls_dir 解析（R2-24）。"""
    return path_to_fid(adapter, path) or resolve_fid_by_lsdir(adapter, path)


def _list_entries(adapter: Any, pdir_fid: str) -> list[dict[str, Any]]:
    """列出目录下的一层条目，异常时返回空列表。"""
    try:
        payload = adapter.ls_dir(pdir_fid, max_items=0) or {}
    except Exception as exc:
        logger.warning("ls_dir 失败 fid=%s: %s", pdir_fid, exc)
        return []
    data = payload.get("data") if isinstance(payload, dict) else None
    entries = (data or {}).get("list") if isinstance(data, dict) else None
    return [item for item in (entries or []) if isinstance(item, dict)]


def _entry_is_dir(entry: dict[str, Any]) -> bool:
    for key in ("is_dir", "isdir", "dir"):
        if key in entry and entry[key] is not None:
            return bool(entry[key])
    kind = str(entry.get("kind") or entry.get("type") or entry.get("file_type") or "").lower()
    return kind in ("folder", "dir", "directory")


def _entry_name(entry: dict[str, Any]) -> str:
    for key in ("file_name", "server_filename", "fileName", "name", "title"):
        value = entry.get(key)
        if value:
            return str(value)
    return ""


def ensure_dir_fid(
    adapter: Any,
    path: str,
    cache: dict[str, str],
    *,
    create: bool = True,
) -> str | None:
    """确保目录存在并返回 fid；create=False（no_new_dirs）时找不到就返回 None。"""
    key = path.rstrip("/") or "/"
    if key in cache:
        return cache[key]

    fid = path_to_fid(adapter, path)
    if fid:
        cache[key] = fid
        return fid
    if not create:
        return None

    try:
        adapter.mkdir(path)
    except Exception as exc:
        logger.warning("mkdir 失败 path=%s: %s", path, exc)
        # 有些网盘并发建目录会报已存在，再查一次
        fid = path_to_fid(adapter, path)
        if fid:
            cache[key] = fid
        return fid

    fid = path_to_fid(adapter, path)
    if fid:
        cache[key] = fid
    return fid


def ensure_dir_path(adapter: Any, path: str, cache: dict[str, str], *, create: bool = True) -> str | None:
    """确保「多段路径」存在并返回末级 fid：`/媒体库/电影/外语电影` 逐段 ensure。

    分类目标现在是多段相对路径（电影/外语电影、电视剧/综艺），
    逐段创建的写法对「mkdir 只支持单层」的适配器也成立（quark 支持完整路径）。
    """
    target = str(path or "").strip().replace("\\", "/") or "/"
    if target == "/":
        return ensure_dir_fid(adapter, "/", cache, create=create)
    if _RE_WIN_DRIVE.match(target):
        # Windows 本地路径直接探测/建全路径，避免逐段 mkdir 触发根盘符权限问题
        return ensure_dir_fid(adapter, target, cache, create=create)
    fid: str | None = None
    current = ""
    for segment in [item for item in target.strip("/").split("/") if item]:
        current = f"{current}/{segment}"
        fid = ensure_dir_fid(adapter, current, cache, create=create)
        if not fid:
            return None
    return fid


def list_dir_names(adapter: Any, pdir_fid: str, *, only_files: bool = True) -> set[str]:
    """取目录下已存在的名字集合（用于冲突判定）。"""
    names: set[str] = set()
    for entry in _list_entries(adapter, pdir_fid):
        if only_files and _entry_is_dir(entry):
            continue
        name = _entry_name(entry)
        if name:
            names.add(name)
    return names


def pick_coexist_name(name: str, existing: set[str]) -> str:
    """冲突策略 coexist：在扩展名前加 (1)/(2)…"""
    if name not in existing:
        return name
    stem, ext = os.path.splitext(name)
    index = 1
    while True:
        candidate = f"{stem} ({index}){ext}"
        if candidate not in existing:
            return candidate
        index += 1


def _delete_fids(adapter: Any, fids: list[str]) -> bool:
    """冲突策略 replace 使用：优先调适配器 delete 原语并校验返回码，失败返回 False。"""
    delete = getattr(adapter, "delete", None)
    if not callable(delete) or not fids:
        return False
    try:
        resp = delete(fids)
        if isinstance(resp, dict):
            code = resp.get("code")
            if code not in (None, 0):
                logger.warning("delete 返回失败 fids=%s code=%s msg=%s", fids, code, resp.get("message"))
                return False
            if resp.get("ok") is False:
                logger.warning("delete 返回 ok=False fids=%s resp=%s", fids, resp)
                return False
        elif resp is False:
            return False
        return True
    except Exception as exc:
        logger.warning("delete 失败 fids=%s: %s", fids, exc)
        return False


# ---------------------------------------------------------------- 清理被搬空的源目录


def _path_inside(path: str, root: str, *, local: bool = False) -> bool:
    """path 是否严格位于 root 之下（root 本身不算）；本地路径使用 realpath 校验防软链逃逸。"""
    if local:
        from app.core.net_safety import is_path_within

        return is_path_within(path, root, strict_child=True)
    base = str(root or "").replace("\\", "/").rstrip("/")
    current = str(path or "").replace("\\", "/").rstrip("/")
    if not current or not base or current == base:
        return False
    return current.startswith(base + "/")


def _bottom_up(paths: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    """去重并按「越深越先」排序：先叶子目录，再逐级向上。"""
    unique = {str(path or "").replace("\\", "/").rstrip("/") for path in paths if str(path or "").strip()}
    return sorted(unique, key=lambda item: (item.count("/"), len(item)), reverse=True)


def _rmdir_local(path: str) -> bool:
    """本地删空目录：非空/无权限都算失败（os.rmdir 本身不做递归删除）。"""
    try:
        os.rmdir(path)
        return True
    except OSError as exc:
        logger.info("本地空目录未清理 path=%s: %s", path, exc)
        return False


def _is_cleanup_sidecar_name(name: str) -> bool:
    low = str(name or "").strip().lower()
    if not low:
        return False
    return low in {"tvshow.nfo", "season.nfo"} or low.endswith("-mediainfo.json") or low.endswith(".nfo")


def _remote_dir_is_empty(adapter: Any, pdir_fid: str, *, clean_sidecar_only: bool = False) -> bool:
    """确认网盘目录没有任何子项；R2-72: clean_sidecar_only=True 时若仅剩 sidecar（tvshow.nfo / *-mediainfo.json）一并清理后判空。"""
    try:
        payload = adapter.ls_dir(pdir_fid, max_items=0) or {}
    except Exception as exc:
        logger.warning("清理前 ls_dir 失败 fid=%s: %s", pdir_fid, exc)
        return False
    data = payload.get("data") if isinstance(payload, dict) else None
    entries = [item for item in ((data or {}).get("list") if isinstance(data, dict) else None) or [] if isinstance(item, dict)]
    if not entries:
        return True
    if not clean_sidecar_only:
        return False
    sidecar_fids: list[str] = []
    for item in entries:
        if _entry_is_dir(item):
            return False
        name = _entry_name(item)
        if not _is_cleanup_sidecar_name(name):
            return False
        fid = item.get("fid") or item.get("fs_id") or item.get("file_id") or item.get("id")
        if not fid:
            return False
        sidecar_fids.append(str(fid))
    return _delete_fids(adapter, sidecar_fids)


def _delete_remote_empty_dir(adapter: Any, path: str, *, clean_sidecar_only: bool = False) -> bool:
    """网盘删空目录：get_fids 拿 fid → ls_dir 确认无子项（或仅剩 sidecar）→ delete([fid])。"""
    delete = getattr(adapter, "delete", None)
    if not callable(delete):
        return False
    fid = path_to_fid(adapter, path)
    if not fid:
        return False
    if not _remote_dir_is_empty(adapter, fid, clean_sidecar_only=clean_sidecar_only):
        return False
    try:
        response = delete([fid])
    except Exception as exc:
        logger.warning("清理空目录 delete 失败 path=%s: %s", path, exc)
        return False
    if isinstance(response, dict) and response.get("code") not in (None, 0, "0"):
        logger.warning("清理空目录 delete 返回异常 path=%s: %s", path, response)
        return False
    return True


def clean_empty_dirs(
    adapter: Any,
    *,
    source_root: str,
    dir_paths: list[str] | tuple[str, ...] | set[str],
    local: bool = False,
    clean_sidecar_only: bool = False,
) -> list[str]:
    """自底向上清理「本次移动搬空」的源目录，返回清理掉的目录列表。

    安全约束：
    - 只处理 `dir_paths` 里出现过的目录及其**祖先**，绝不遍历/删除其它目录；
    - 遇到非空或删除失败立刻停止该分支（不再向上），符合「遇到非空立即停止向上」；
    - `source_root` 本身永不删除（它是监控根，可能还要继续监控）。
    """
    root = str(source_root or "").strip().rstrip("/") or "/"
    cleaned: list[str] = []
    for start in _bottom_up(dir_paths):
        current = start
        while _path_inside(current, root, local=local):
            removed = (
                _rmdir_local(current)
                if local
                else _delete_remote_empty_dir(adapter, current, clean_sidecar_only=clean_sidecar_only)
            )
            if not removed:
                break
            cleaned.append(current)
            current = posixpath.dirname(current)
    return cleaned


def default_redundant_root(target_root: str) -> str:
    """F-059: 按 target_root 推导同级 `/冗余` 根目录（例如 `/媒体库` → `/冗余`）。"""
    cleaned = str(target_root or "/媒体库").replace("\\", "/").rstrip("/")
    parent = posixpath.dirname(cleaned) if cleaned and cleaned != "/" else "/"
    if not parent or parent == "/":
        return "/冗余"
    return f"{parent.rstrip('/')}/冗余"


_REDUNDANT_SYSTEM_RESERVED_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/媒体库",
        "/转存目录",
        "/_回收",
        "/来自：分享",
        "/.trash",
        "/etc",
        "/proc",
        "/sys",
        "/dev",
        "/bin",
        "/sbin",
        "/usr",
        "/boot",
        "/root",
        "/app",
    }
)


def _is_system_reserved_redundant_path(norm_path: str) -> bool:
    low = str(norm_path or "").strip().lower().rstrip("/") or "/"
    for reserved in _REDUNDANT_SYSTEM_RESERVED_PATHS:
        r_low = reserved.lower()
        if r_low == "/":
            if low == "/":
                return True
        elif low == r_low or low.startswith(f"{r_low}/"):
            return True
    return False


def validate_redundant_root(
    redundant_root: str,
    *,
    source_root: str,
    target_root: str,
    local: bool = False,
    reject_reserved: bool = False,
) -> str:
    """F-059 / v2.60.0 安全红线 1: 冗余根不得含非法字符/穿越段、不得为根或系统保留路径，且不得与源扫描根或目标根重叠或互为父子目录。"""
    raw = str(redundant_root or "").strip()
    if not raw:
        raise ValueError("冗余区根目录不能为空")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("安全限制：冗余区路径不能包含控制字符")
    slash_raw = raw.replace("\\", "/")
    raw_segments = [seg for seg in slash_raw.split("/") if seg != ""]
    if any(seg in ("..", ".") for seg in raw_segments):
        raise ValueError(f"安全限制：冗余区路径（{raw}）禁止包含相对穿越段（. / ..）")
    if local and os.name == "nt" and re.match(r"^[A-Za-z]:/", slash_raw):
        norm_red = slash_raw.rstrip("/")
    else:
        if not slash_raw.startswith("/"):
            raise ValueError(f"冗余区根目录必须是绝对路径（以 / 开头），收到：{raw}")
        norm_red = "/" + "/".join(raw_segments) if raw_segments else "/"
        if norm_red == "/":
            raise ValueError("冗余区根目录必须是具体的绝对路径（如 /冗余），不能是根目录 /")
        if reject_reserved and _is_system_reserved_redundant_path(norm_red):
            raise ValueError(f"安全限制：冗余区路径（{norm_red}）不能使用系统或媒体库保留路径")
    for label, other in (("源扫描目录", source_root), ("目标根目录", target_root)):
        raw_other = str(other or "").strip().replace("\\", "/")
        if not raw_other:
            continue
        other_segments = [seg for seg in raw_other.split("/") if seg != ""]
        if local and os.name == "nt" and re.match(r"^[A-Za-z]:/", raw_other):
            norm_other = f"{raw_other[:2]}/{'/'.join(other_segments[1:])}" if len(other_segments) > 1 else raw_other[:2]
        elif raw_other.startswith("/"):
            norm_other = "/" + "/".join(other_segments) if other_segments else "/"
        else:
            norm_other = "/".join(other_segments)
        if not norm_other:
            continue
        if not local:
            cmp_red = norm_red.lower()
            cmp_other = norm_other.lower()
            overlapped = (
                cmp_other == "/"
                or cmp_red == cmp_other
                or cmp_red.startswith(f"{cmp_other}/")
                or cmp_other.startswith(f"{cmp_red}/")
            )
        else:
            overlapped = (
                norm_red == norm_other
                or _path_inside(norm_red, norm_other, local=True)
                or _path_inside(norm_other, norm_red, local=True)
            )
        if overlapped:
            raise ValueError(f"安全限制：冗余区路径（{norm_red}）不得与{label}（{norm_other}）重叠或嵌套")
    return norm_red


def _entry_size(entry: dict[str, Any]) -> int:
    for key in ("size", "file_size", "fileSize", "bytes"):
        val = entry.get(key)
        if val is None:
            continue
        try:
            return int(val)
        except (TypeError, ValueError) as exc:
            logger.debug("ignore non-int entry size=%r: %s", val, exc)
            continue
    return 0


def _move_to_redundant(
    adapter: Any,
    *,
    fid: str,
    origin_name: str,
    final_name: str,
    rel_dir: str,
    redundant_root: str,
    layout: str = "month",
    task_name: str | None = None,
    dir_cache: dict[str, str],
    retries: int = DEFAULT_RETRIES,
) -> ApplyOutcome:
    """F-059: 将重复源文件移动到 `/冗余/YYYY-MM/<rel_dir>/<name>.dup-<fid前8>`，绝不删除源文件。"""
    from datetime import datetime as _dt

    norm_layout = str(layout or "month").strip().lower()
    if norm_layout == "task":
        bucket = (str(task_name or "default").strip().replace("/", "_") or "default")
        sub_dir = norm_join(redundant_root, bucket, rel_dir) if rel_dir else norm_join(redundant_root, bucket)
    elif norm_layout == "flat":
        sub_dir = norm_join(redundant_root, rel_dir) if rel_dir else norm_join(redundant_root)
    else:
        month = _dt.now().strftime("%Y-%m")
        sub_dir = norm_join(redundant_root, month, rel_dir) if rel_dir else norm_join(redundant_root, month)

    # B-11: 改名前先确认适配器支持 move_files，避免不支持移动的网盘（如 BaiduAdapter）改名后留下 .dup-* 残骸
    if getattr(adapter, "supports_move", True) is False or not callable(getattr(adapter, "move_files", None)):
        return ApplyOutcome(
            status="unsupported",
            dest_path=sub_dir,
            message="该网盘不支持移动，请改用转存直落",
            error="该网盘不支持移动，请改用转存直落",
        )

    red_dir_fid = ensure_dir_path(adapter, sub_dir, dir_cache, create=True)
    if not red_dir_fid:
        return ApplyOutcome(status="skipped", dest_path=sub_dir, message=f"冗余区目录不可用，已跳过并保留源文件：{sub_dir}")

    short_fid = "".join(ch for ch in str(fid or "") if ch.isalnum())[:8] or "dup"
    # R2-25: .dup-xxxx 必须放在扩展名之前，保留真实视频扩展名，避免网盘 path_list / 二次扫描失效
    stem, ext = os.path.splitext(final_name)
    base_dup_name = f"{stem}.dup-{short_fid}{ext}" if stem else f"{final_name}.dup-{short_fid}"
    existing_red = list_dir_names(adapter, red_dir_fid, only_files=True)
    dup_name = pick_coexist_name(base_dup_name, existing_red) if base_dup_name in existing_red else base_dup_name
    red_dest = norm_join(sub_dir, dup_name)

    move_fid = str(fid)
    renamed_to_dup = False
    if dup_name != origin_name:
        try:
            r_ren = _call_with_retry(adapter.rename, fid, dup_name, retries=retries)
            ren_code = r_ren.get("code") if isinstance(r_ren, dict) else None
            if ren_code not in (None, 0):
                logger.warning("冗余区改名返回非 0（回退原名移动） fid=%s code=%s msg=%s", fid, ren_code, (r_ren or {}).get("message") if isinstance(r_ren, dict) else "")
                dup_name = origin_name
                red_dest = norm_join(sub_dir, dup_name)
            else:
                data = r_ren.get("data") if isinstance(r_ren, dict) else None
                move_fid = _derive_renamed_fid(str(fid), dup_name, data)
                renamed_to_dup = True
        except Exception as exc:
            logger.warning("冗余区改名失败（回退原名移动） fid=%s err=%s", fid, exc)
            dup_name = origin_name
            red_dest = norm_join(sub_dir, dup_name)

    def _rollback_dup_rename() -> None:
        if not renamed_to_dup:
            return
        try:
            rb_resp = _call_with_retry(adapter.rename, move_fid, origin_name, retries=1)
            rb_code = rb_resp.get("code") if isinstance(rb_resp, dict) else None
            if rb_code not in (None, 0):
                logger.warning("冗余区移动失败后回滚原名返回非 0 fid=%s origin=%s code=%s", move_fid, origin_name, rb_code)
        except Exception as rb_exc:
            logger.warning("冗余区移动失败后回滚原名失败 fid=%s origin=%s err=%s", move_fid, origin_name, rb_exc)

    try:
        resp = _call_with_retry(adapter.move_files, [move_fid], red_dir_fid, retries=retries)
    except NotImplementedError:
        _rollback_dup_rename()
        return ApplyOutcome(
            status="unsupported",
            dest_path=red_dest,
            message="该网盘不支持移动，请改用转存直落",
            error="该网盘不支持移动，请改用转存直落",
        )
    except Exception as exc:
        _rollback_dup_rename()
        return ApplyOutcome(status="skipped", dest_path=red_dest, message=f"移入冗余区失败，已保留源文件：{exc}")
    code = resp.get("code") if isinstance(resp, dict) else None
    if code not in (None, 0):
        _rollback_dup_rename()
        msg = (resp or {}).get("message") if isinstance(resp, dict) else ""
        return ApplyOutcome(status="skipped", dest_path=red_dest, message=f"移入冗余区返回异常（已保留源文件）：code={code} {msg}")
    # R2-24 / B-11: 返回移动后文件自身的 fid（供台账 dst_fid 与洗版失败回滚精准还原；路径型适配器推导新路径）
    moved_file_fid = move_fid
    if isinstance(resp, dict):
        rdata = resp.get("data")
        if isinstance(rdata, dict) and rdata.get("fid"):
            moved_file_fid = str(rdata["fid"])
        elif _is_path_fid(move_fid):
            moved_file_fid = norm_join(red_dir_fid, dup_name) if _is_path_fid(red_dir_fid) else red_dest
    elif _is_path_fid(move_fid):
        moved_file_fid = norm_join(red_dir_fid, dup_name) if _is_path_fid(red_dir_fid) else red_dest
    return ApplyOutcome(
        status="redundant",
        dest_path=red_dest,
        dest_fid=moved_file_fid,
        message=f"已移入冗余区：{red_dest}",
    )


def execute_item(
    adapter: Any,
    *,
    fid: str,
    origin_name: str,
    target_name: str,
    rel_dir: str,
    target_root: str,
    conflict_policy: str = "skip",
    dry_run: bool = True,
    no_new_dirs: bool = False,
    dir_cache: dict[str, str] | None = None,
    retries: int = DEFAULT_RETRIES,
    in_place: bool = False,
    source_size: int | None = None,
    redundant_root: str | None = None,
    redundant_layout: str = "month",
    redundant_task_name: str | None = None,
    dedupe_by: list[str] | None = None,
    force_redundant: bool = False,
    wash_rules: dict[str, Any] | None = None,
    existing_origin_name: str | None = None,
    source_root: str = "",
) -> ApplyOutcome:
    """执行单个计划项：确保目标目录 → 冲突判定 → rename → move。

    `in_place=True` 用于 action_type=rename（原地改名）：文件本来就在目标目录里，
    只改名、不发 move（部分网盘不允许「移动到原目录」）。
    """
    cache = dir_cache if dir_cache is not None else {}
    target_dir = norm_join(target_root, rel_dir) if rel_dir else norm_join(target_root)
    final_name = target_name or origin_name
    dest_path = norm_join(target_dir, final_name)

    # v2.60.0: 运行期二次复核冗余根目录，防止先改账号冗余目录/后改源或目标目录引发自循环
    if redundant_root:
        is_local_adapter = bool(
            getattr(adapter, "is_local", False)
            or str(getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower() == "local"
        )
        try:
            redundant_root = validate_redundant_root(
                redundant_root,
                source_root=source_root,
                target_root=target_root,
                local=is_local_adapter,
            )
        except ValueError as exc:
            return ApplyOutcome(
                status="skipped",
                dest_path=dest_path,
                message=f"安全拦截：冗余区路径复核失败，已阻断移入（{exc}）",
                error=str(exc),
            )

    if force_redundant and not redundant_root:
        return ApplyOutcome(
            status="skipped",
            dest_path=dest_path,
            message="安全拦截：未解析到合法冗余区目录，已跳过冲突文件防误覆盖",
        )

    if force_redundant and redundant_root:
        if dry_run:
            return ApplyOutcome(
                status="skipped",
                dest_path=norm_join(redundant_root, rel_dir, final_name),
                message=f"[dry-run] 计划移入冗余区 {redundant_root}",
            )
        return _move_to_redundant(
            adapter,
            fid=fid,
            origin_name=origin_name,
            final_name=final_name,
            rel_dir=rel_dir,
            redundant_root=redundant_root,
            layout=redundant_layout,
            task_name=redundant_task_name,
            dir_cache=cache,
            retries=retries,
        )

    if dry_run:
        # 试跑只做只读探测：绝不 mkdir（计划表里已经有目标路径了）
        return ApplyOutcome(
            status="skipped",
            dest_path=dest_path,
            dest_fid=path_to_fid(adapter, target_dir),
            message=f"[dry-run] 计划移动到 {dest_path}",
        )

    dir_fid = ensure_dir_path(adapter, target_dir, cache, create=not no_new_dirs)
    if not dir_fid:
        if no_new_dirs:
            return ApplyOutcome(status="skipped", dest_path=dest_path, message=f"目标目录不存在且禁止新建：{target_dir}")
        return ApplyOutcome(status="failed", dest_path=dest_path, error=f"目标目录不可用：{target_dir}")

    # v2.41.4 P0-2 / R2-128: 必须先校验移动能力位，严禁在不支持移动的网盘上先执行 replace 删目标旧文件或原地改名
    if not in_place and getattr(adapter, "supports_move", True) is False:
        return ApplyOutcome(
            status="unsupported",
            dest_path=dest_path,
            message="该网盘不支持移动，请改用转存直落",
            error="该网盘不支持移动，请改用转存直落",
        )

    entries = _list_entries(adapter, dir_fid)
    existing = {_entry_name(e) for e in entries if not _entry_is_dir(e) and _entry_name(e)}
    staged_replace_backups: list[tuple[str, str]] = []
    upgraded_old_backup: dict[str, Any] | None = None
    upgrade_cmp_detail = ""
    if final_name in existing:
        if conflict_policy == "upgrade" and redundant_root:
            from app.services.monitor_organize import wash_rules as wash_rules_mod

            matched_entries = [
                entry
                for entry in entries
                if not _entry_is_dir(entry)
                and _entry_name(entry) == final_name
                and (entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id"))
            ]
            old_entries = [
                entry
                for entry in matched_entries
                if str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id")) != str(fid)
            ]
            if not old_entries:
                if matched_entries:
                    return ApplyOutcome(
                        status="applied",
                        dest_path=dest_path,
                        dest_fid=dir_fid,
                        message=f"源文件已在目标位置且同名，无需重复洗版：{dest_path}",
                    )
            else:
                primary_old = old_entries[0]
                old_fid = str(primary_old.get("fid") or primary_old.get("fs_id") or primary_old.get("file_id") or primary_old.get("id"))
                old_size = _entry_size(primary_old)
                old_label_name = str(existing_origin_name or "").strip() or final_name
                should_upgrade, upgrade_cmp_detail = wash_rules_mod.compare_for_upgrade(
                    incoming_name=origin_name,
                    incoming_size=source_size,
                    existing_name=old_label_name,
                    existing_size=old_size,
                    rules=wash_rules,
                )
                if not should_upgrade:
                    red_out = _move_to_redundant(
                        adapter,
                        fid=fid,
                        origin_name=origin_name,
                        final_name=final_name,
                        rel_dir=rel_dir,
                        redundant_root=redundant_root,
                        layout=redundant_layout,
                        task_name=redundant_task_name,
                        dir_cache=cache,
                        retries=retries,
                    )
                    if red_out.status == "redundant":
                        red_out.message = f"智能洗版保留库内旧版（{upgrade_cmp_detail}），新文件已移入冗余区：{red_out.dest_path}"
                    return red_out
                # 新文件更优：先把旧目标安全移入冗余区，新文件确认落盘后再保留；若新文件失败则自动还原旧版
                old_red = _move_to_redundant(
                    adapter,
                    fid=old_fid,
                    origin_name=final_name,
                    final_name=final_name,
                    rel_dir=rel_dir,
                    redundant_root=redundant_root,
                    layout=redundant_layout,
                    task_name=redundant_task_name,
                    dir_cache=cache,
                    retries=retries,
                )
                if old_red.status != "redundant":
                    return ApplyOutcome(
                        status="skipped",
                        dest_path=dest_path,
                        message=f"智能洗版移走旧版失败（已保留原状）：{old_red.message}",
                    )
                upgraded_old_backup = {
                    "red_fid": str(old_red.dest_fid or old_fid),
                    "red_path": old_red.dest_path,
                    "orig_name": final_name,
                    "orig_label": old_label_name,
                    "orig_dir_fid": dir_fid,
                    "size": old_size,
                }
        elif conflict_policy == "redundant" and redundant_root:
            check_keys = [str(k).strip().lower() for k in (dedupe_by or ["target_name", "size"])]
            if "size" in check_keys and source_size is not None and int(source_size) > 0:
                matched_sizes = [
                    _entry_size(e)
                    for e in entries
                    if not _entry_is_dir(e) and _entry_name(e) == final_name and _entry_size(e) > 0
                ]
                if matched_sizes:
                    target_size = matched_sizes[0]
                    diff_ratio = abs(int(source_size) - int(target_size)) / max(int(source_size), int(target_size), 1)
                    if diff_ratio > 0.01:
                        return ApplyOutcome(
                            status="needs_confirm",
                            dest_path=dest_path,
                            message=(
                                f"目标存在同名但体积不同（源 {source_size} B vs 目标 {target_size} B，疑似不同清晰度），"
                                "已保留源文件等待人工确认"
                            ),
                        )
            return _move_to_redundant(
                adapter,
                fid=fid,
                origin_name=origin_name,
                final_name=final_name,
                rel_dir=rel_dir,
                redundant_root=redundant_root,
                layout=redundant_layout,
                task_name=redundant_task_name,
                dir_cache=cache,
                retries=retries,
            )
        if conflict_policy in ("redundant", "upgrade") and not redundant_root:
            return ApplyOutcome(
                status="skipped",
                dest_path=dest_path,
                message="安全拦截：未解析到合法冗余区目录，已跳过冲突文件防误覆盖",
            )
        if conflict_policy == "skip":
            return ApplyOutcome(status="skipped", dest_path=dest_path, message=f"目标已存在同名文件，按策略跳过：{dest_path}")
        if conflict_policy == "coexist":
            final_name = pick_coexist_name(final_name, existing)
            dest_path = norm_join(target_dir, final_name)
        elif conflict_policy == "replace":
            matching_fids = [
                str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id"))
                for entry in entries
                if not _entry_is_dir(entry)
                and _entry_name(entry) == final_name
                and (entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id"))
            ]
            # P0-4 (B-09): 严禁把源文件自身当作冲突旧目标删除（in_place 或同目录同名场景）
            old_fids = [cf for cf in matching_fids if cf != str(fid)]
            if not old_fids:
                if str(fid) in matching_fids:
                    return ApplyOutcome(
                        status="applied",
                        dest_path=dest_path,
                        dest_fid=dir_fid,
                        message=f"源文件已在目标位置且同名，无需重复替换：{dest_path}",
                    )
            else:
                # 优先将旧目标重命名为临时占位名，待新文件确认落盘后再删除，彻底杜绝先删后移双失丢片
                import uuid as _uuid

                can_stage_rename = callable(getattr(adapter, "rename", None))
                if can_stage_rename:
                    stage_ok = True
                    for old_fid in old_fids:
                        bak_name = f".replace_bak_{_uuid.uuid4().hex[:8]}_{final_name}"
                        try:
                            st_resp = _call_with_retry(adapter.rename, old_fid, bak_name, retries=retries)
                            st_code = st_resp.get("code") if isinstance(st_resp, dict) else None
                            if st_code not in (None, 0):
                                stage_ok = False
                                break
                            st_data = st_resp.get("data") if isinstance(st_resp, dict) else None
                            new_old_fid = _derive_renamed_fid(old_fid, bak_name, st_data)
                            staged_replace_backups.append((new_old_fid, final_name))
                        except Exception as st_exc:
                            logger.warning("replace 临时占位改名失败 old_fid=%s err=%s", old_fid, st_exc)
                            stage_ok = False
                            break
                    if not stage_ok:
                        # 恢复已改名的旧目标占位文件
                        for bak_fid, orig_old_name in staged_replace_backups:
                            try:
                                _call_with_retry(adapter.rename, bak_fid, orig_old_name, retries=1)
                            except Exception as rb_old_exc:
                                logger.warning("replace 占位恢复失败 fid=%s err=%s", bak_fid, rb_old_exc)
                        staged_replace_backups.clear()
                        if not _delete_fids(adapter, old_fids):
                            return ApplyOutcome(status="skipped", dest_path=dest_path, message="冲突策略 replace 删除旧目标文件失败或适配器不支持 delete，已跳过")
                else:
                    if not _delete_fids(adapter, old_fids):
                        return ApplyOutcome(status="skipped", dest_path=dest_path, message="冲突策略 replace 删除旧目标文件失败或适配器不支持 delete，已跳过")

    def _restore_staged_replace_backups() -> tuple[bool, str]:
        rollback_errors: list[str] = []
        for bak_fid, orig_old_name in staged_replace_backups:
            try:
                rb_resp = _call_with_retry(adapter.rename, bak_fid, orig_old_name, retries=1)
                rb_code = rb_resp.get("code") if isinstance(rb_resp, dict) else None
                if rb_code not in (None, 0):
                    msg = (rb_resp or {}).get("message") if isinstance(rb_resp, dict) else ""
                    rollback_errors.append(f"replace 占位恢复返回非 0（code={rb_code} {msg}）")
                    logger.warning("replace 失败后恢复旧目标返回非 0 fid=%s name=%s code=%s", bak_fid, orig_old_name, rb_code)
            except Exception as rb_old_exc:
                rollback_errors.append(f"replace 占位恢复异常（{rb_old_exc}）")
                logger.warning("replace 失败后恢复旧目标失败 fid=%s name=%s err=%s", bak_fid, orig_old_name, rb_old_exc)
        if upgraded_old_backup is not None:
            try:
                rb_fid = str(upgraded_old_backup["red_fid"])
                rb_name = str(upgraded_old_backup["orig_name"])
                r_ren = _call_with_retry(adapter.rename, rb_fid, rb_name, retries=1)
                ren_code = r_ren.get("code") if isinstance(r_ren, dict) else None
                if ren_code not in (None, 0):
                    rmsg = (r_ren or {}).get("message") if isinstance(r_ren, dict) else ""
                    rollback_errors.append(f"旧版改回原名失败（code={ren_code} {rmsg}）")
                    logger.warning("upgrade 失败后恢复旧版改名返回非 0 red_path=%s code=%s", upgraded_old_backup.get("red_path"), ren_code)
                else:
                    r_data = r_ren.get("data") if isinstance(r_ren, dict) else None
                    rb_move_fid = _derive_renamed_fid(rb_fid, rb_name, r_data)
                    r_mv = _call_with_retry(adapter.move_files, [rb_move_fid], upgraded_old_backup["orig_dir_fid"], retries=1)
                    mv_code = r_mv.get("code") if isinstance(r_mv, dict) else None
                    if mv_code not in (None, 0):
                        mmsg = (r_mv or {}).get("message") if isinstance(r_mv, dict) else ""
                        rollback_errors.append(f"旧版移回原目录失败（code={mv_code} {mmsg}）")
                        logger.warning("upgrade 失败后恢复旧版移回返回非 0 red_path=%s code=%s", upgraded_old_backup.get("red_path"), mv_code)
            except Exception as rb_upg_exc:
                rollback_errors.append(f"旧版恢复异常（{rb_upg_exc}）")
                logger.warning(
                    "upgrade 失败后恢复旧版失败 red_path=%s err=%s",
                    upgraded_old_backup.get("red_path"),
                    rb_upg_exc,
                )
        return (len(rollback_errors) == 0), "；".join(rollback_errors)

    # 先改名再移动：网盘 fid 不变，但本地/百度等路径型适配器改完名路径会变，优先用返回的新 fid 并在缺失时自动推导
    move_fid = str(fid)
    renamed_done = False
    if final_name != origin_name:
        try:
            response = _call_with_retry(adapter.rename, fid, final_name, retries=retries)
        except Exception as exc:
            rb_ok, rb_err = _restore_staged_replace_backups()
            suffix = f"；回滚警告：{rb_err}" if not rb_ok else ""
            return ApplyOutcome(status="failed", dest_path=dest_path, error=f"改名失败（已重试 {retries} 次）：{exc}{suffix}")
        rcode = response.get("code") if isinstance(response, dict) else None
        if rcode not in (None, 0):
            rb_ok, rb_err = _restore_staged_replace_backups()
            rmsg = (response or {}).get("message") if isinstance(response, dict) else ""
            suffix = f"；回滚警告：{rb_err}" if not rb_ok else ""
            return ApplyOutcome(status="failed", dest_path=dest_path, error=f"改名失败：code={rcode} {rmsg}{suffix}")
        data = response.get("data") if isinstance(response, dict) else None
        move_fid = _derive_renamed_fid(str(fid), final_name, data)
        renamed_done = True

    if in_place:
        if staged_replace_backups:
            safe_bak_fids = _filter_safe_backup_fids(
                staged_replace_backups,
                dest_path=dest_path,
                move_fid=move_fid,
                source_fid=str(fid),
            )
            if safe_bak_fids and not _delete_fids(adapter, safe_bak_fids):
                logger.warning("replace 原地落盘后清理旧占位文件未完全成功 dest=%s", dest_path)
        if upgraded_old_backup is not None:
            return ApplyOutcome(
                status="applied",
                dest_path=dest_path,
                dest_fid=dir_fid,
                message=f"智能洗版原地升级成功（{upgrade_cmp_detail}），旧版已移入冗余区：{upgraded_old_backup['red_path']}",
                old_redundant_path=str(upgraded_old_backup["red_path"] or ""),
                old_redundant_fid=str(upgraded_old_backup["red_fid"] or ""),
                old_origin_name=str(upgraded_old_backup["orig_label"] or final_name),
                old_size=int(upgraded_old_backup["size"] or 0),
            )
        return ApplyOutcome(status="applied", dest_path=dest_path, dest_fid=dir_fid, message=f"已原地改名为 {final_name}")

    def _rollback_rename_best_effort() -> tuple[bool, str]:
        errs: list[str] = []
        if renamed_done:
            try:
                rb_resp = _call_with_retry(adapter.rename, move_fid, origin_name, retries=1)
                rb_code = rb_resp.get("code") if isinstance(rb_resp, dict) else None
                if rb_code not in (None, 0):
                    errs.append(f"原名回滚返回非 0（code={rb_code}）")
                    logger.warning("移动失败后回滚原名返回非 0 fid=%s origin=%s code=%s", move_fid, origin_name, rb_code)
            except Exception as rb_exc:
                errs.append(f"原名回滚异常（{rb_exc}）")
                logger.warning("移动失败后回滚原名失败 fid=%s origin=%s err=%s", move_fid, origin_name, rb_exc)
        rb_ok, rb_err = _restore_staged_replace_backups()
        if not rb_ok and rb_err:
            errs.append(rb_err)
        return (len(errs) == 0), "；".join(errs)

    try:
        response = _call_with_retry(adapter.move_files, [move_fid], dir_fid, retries=retries)
    except NotImplementedError:
        rb_ok, rb_err = _rollback_rename_best_effort()
        suffix = f"；回滚警告：{rb_err}" if not rb_ok else ""
        return ApplyOutcome(
            status="unsupported",
            dest_path=dest_path,
            message=f"该网盘不支持移动，请改用转存直落{suffix}",
            error=f"该网盘不支持移动，请改用转存直落{suffix}",
        )
    except Exception as exc:
        rb_ok, rb_err = _rollback_rename_best_effort()
        suffix = f"；回滚警告：{rb_err}" if not rb_ok else ""
        return ApplyOutcome(status="failed", dest_path=dest_path, error=f"移动失败（已重试 {retries} 次）：{exc}{suffix}")

    code = response.get("code") if isinstance(response, dict) else None
    if code not in (None, 0):
        rb_ok, rb_err = _rollback_rename_best_effort()
        suffix = f"；回滚警告：{rb_err}" if not rb_ok else ""
        message = (response or {}).get("message") if isinstance(response, dict) else ""
        return ApplyOutcome(status="failed", dest_path=dest_path, error=f"移动失败：code={code} {message}{suffix}")

    # D-43: 移动调用返回成功后核验目标目录是否确实出现该文件，杜绝假成功
    verified, verify_err = verify_move_landed(
        adapter,
        dir_fid,
        moved_fid=move_fid,
        expected_name=final_name,
    )
    if not verified:
        rb_ok, rb_err = _rollback_rename_best_effort()
        suffix = f"；回滚警告：{rb_err}" if not rb_ok else ""
        return ApplyOutcome(status="failed", dest_path=dest_path, error=f"{verify_err}{suffix}")

    if staged_replace_backups:
        safe_bak_fids = _filter_safe_backup_fids(
            staged_replace_backups,
            dest_path=dest_path,
            move_fid=move_fid,
            source_fid=str(fid),
        )
        if safe_bak_fids and not _delete_fids(adapter, safe_bak_fids):
            logger.warning("replace 确认落盘后清理旧目标占位文件失败 dest=%s", dest_path)

    if upgraded_old_backup is not None:
        return ApplyOutcome(
            status="applied",
            dest_path=dest_path,
            dest_fid=dir_fid,
            message=f"智能洗版升级成功（{upgrade_cmp_detail}），旧版已移入冗余区：{upgraded_old_backup['red_path']}",
            old_redundant_path=str(upgraded_old_backup["red_path"] or ""),
            old_redundant_fid=str(upgraded_old_backup["red_fid"] or ""),
            old_origin_name=str(upgraded_old_backup["orig_label"] or final_name),
            old_size=int(upgraded_old_backup["size"] or 0),
        )

    return ApplyOutcome(status="applied", dest_path=dest_path, dest_fid=dir_fid, message=f"已移动到 {dest_path}")


def verify_move_landed(
    adapter: Any,
    target_dir_fid: str,
    *,
    moved_fid: str,
    expected_name: str,
    retry_delay: float = 0.5,
    expect_dir: bool = False,
) -> tuple[bool, str]:
    """D-43 / B-05: 移动后调用目标目录 ls_dir 核验文件或目录是否已落地（覆盖真网盘适配器及显式开启校验的测试适配器）。"""
    from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter

    if not (isinstance(adapter, BaseCloudDriveAdapter) or bool(getattr(adapter, "verify_move_after_call", False))):
        return True, ""
    ls_dir_fn = getattr(adapter, "ls_dir", None)
    if not callable(ls_dir_fn):
        return True, ""

    want_fid = str(moved_fid or "").strip()
    want_name = str(expected_name or "").strip()

    for attempt in range(2):
        try:
            listing = ls_dir_fn(target_dir_fid)
        except Exception as exc:
            logger.warning("verify_move_landed ls_dir 异常 dir_fid=%s attempt=%s err=%s", target_dir_fid, attempt + 1, exc)
            return True, ""
        if not isinstance(listing, dict):
            return True, ""
        if listing.get("code") not in (None, 0, "0"):
            logger.warning("verify_move_landed ls_dir 返回非 0 dir_fid=%s code=%s", target_dir_fid, listing.get("code"))
            return True, ""
        entries = ((listing.get("data") or {}).get("list")) if isinstance(listing.get("data"), dict) else None
        if not isinstance(entries, list):
            return True, ""
        for entry in entries:
            if not isinstance(entry, dict) or bool(_entry_is_dir(entry)) != bool(expect_dir):
                continue
            entry_fid = str(entry.get("fid") or entry.get("file_id") or entry.get("id") or "").strip()
            entry_name = _entry_name(entry)
            if (want_fid and entry_fid == want_fid) or (want_name and entry_name == want_name):
                return True, ""
        if attempt == 0 and retry_delay > 0:
            time.sleep(retry_delay)

    kind_label = "目录" if expect_dir else "文件"
    return (
        False,
        f"移动后核验失败：目标目录({target_dir_fid})中未找到{kind_label} {want_name or want_fid}（fid={want_fid}），网盘可能未实际执行移动",
    )


# ---------------------------------------------------------------- 伴随字幕文件联动


def normalize_sidecar_exts(raw: str | None) -> tuple[str, ...]:
    """解析伴随文件扩展名白名单；空值回落默认字幕扩展名。"""
    if not raw or not str(raw).strip():
        return DEFAULT_SIDECAR_EXTS
    exts: list[str] = []
    for piece in str(raw).replace(";", ",").replace(" ", ",").split(","):
        cleaned = piece.strip().lower()
        if not cleaned:
            continue
        if not cleaned.startswith("."):
            cleaned = "." + cleaned
        if cleaned not in exts:
            exts.append(cleaned)
    return tuple(exts) or DEFAULT_SIDECAR_EXTS


def match_sidecar_target_name(
    video_origin_name: str,
    video_target_name: str,
    candidate_name: str,
    *,
    exts: tuple[str, ...] = DEFAULT_SIDECAR_EXTS,
) -> str | None:
    """判断 candidate_name 是否是 video_origin_name 的伴随文件；命中则返回对应的新文件名。

    支持：
    - 同 stem：`Movie.2024.srt` → `Movie (2024).srt`
    - 带语言/版本后缀：`Movie.2024.zh-hans.ass` → `Movie (2024).zh-hans.ass`
    """
    cand = str(candidate_name or "").strip()
    if not cand or cand == video_origin_name:
        return None
    cand_lower = cand.lower()
    if not any(cand_lower.endswith(ext) for ext in exts):
        return None

    origin_stem = os.path.splitext(str(video_origin_name or "").strip())[0]
    target_stem = os.path.splitext(str(video_target_name or "").strip())[0]
    if not origin_stem or not target_stem:
        return None

    cand_stem, cand_ext = os.path.splitext(cand)
    if cand_stem.lower() == origin_stem.lower():
        return f"{target_stem}{cand_ext}"
    if cand_stem.lower().startswith(origin_stem.lower() + "."):
        suffix = cand_stem[len(origin_stem):]  # 保留原始大小写的 .zh-Hans/.chs&eng/.forced/.default 等语言后缀
        return f"{target_stem}{suffix}{cand_ext}"
    for sep in ("_", "-"):
        if cand_stem.lower().startswith(origin_stem.lower() + sep):
            raw_sfx = cand_stem[len(origin_stem) + 1:].strip()
            if raw_sfx and re.match(
                r"^(?:chs|cht|zh|eng|en|jpn|ja|kor|ko|sc|tc|forced|default|sdh|简体|繁体|中英|双语)",
                raw_sfx,
                re.I,
            ):
                return f"{target_stem}.{raw_sfx}{cand_ext}"
    return None


def move_companion_sidecars(
    adapter: Any,
    *,
    source_dir: str,
    video_origin_name: str,
    video_target_name: str,
    rel_dir: str,
    target_root: str,
    conflict_policy: str = "skip",
    no_new_dirs: bool = False,
    dir_cache: dict[str, str] | None = None,
    in_place: bool = False,
    exts: tuple[str, ...] = DEFAULT_SIDECAR_EXTS,
    source_entries_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> list[ApplyOutcome]:
    """在视频文件成功落盘后，自动联动搬移/改名同目录的伴随字幕文件。"""
    src_key = str(source_dir or "").replace("\\", "/").rstrip("/") or "/"
    entries: list[dict[str, Any]] | None = None
    if source_entries_cache is not None and src_key in source_entries_cache:
        entries = source_entries_cache[src_key]
    else:
        src_fid = path_to_fid(adapter, src_key)
        entries = _list_entries(adapter, src_fid) if src_fid else []
        if source_entries_cache is not None:
            source_entries_cache[src_key] = entries

    outcomes: list[ApplyOutcome] = []
    remaining: list[dict[str, Any]] = []
    for entry in entries:
        if _entry_is_dir(entry):
            remaining.append(entry)
            continue
        cand_name = _entry_name(entry)
        cand_fid = entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id")
        new_name = match_sidecar_target_name(video_origin_name, video_target_name, cand_name, exts=exts)
        if not new_name or not cand_fid:
            remaining.append(entry)
            continue
        outcome = execute_item(
            adapter,
            fid=str(cand_fid),
            origin_name=cand_name,
            target_name=new_name,
            rel_dir=rel_dir,
            target_root=target_root,
            conflict_policy=conflict_policy,
            dry_run=False,
            no_new_dirs=no_new_dirs,
            dir_cache=dir_cache,
            in_place=in_place,
        )
        outcomes.append(outcome)
        if outcome.status != "applied":
            remaining.append(entry)

    if source_entries_cache is not None and outcomes:
        source_entries_cache[src_key] = remaining
    return outcomes


def move_companion_sidecars_local(
    *,
    source_dir: str,
    target_dir: str,
    video_origin_name: str,
    video_target_name: str,
    eff_action: str = "move",
    exts: tuple[str, ...] = DEFAULT_SIDECAR_EXTS,
) -> list[ApplyOutcome]:
    """本地文件整理完成后，自动联动搬移/复制/链接同目录的伴随字幕文件。"""
    import shutil
    from pathlib import Path

    src_root = Path(source_dir)
    dst_root = Path(target_dir)
    if not src_root.is_dir():
        return []
    outcomes: list[ApplyOutcome] = []
    try:
        entries = list(src_root.iterdir())
    except OSError as exc:
        logger.warning("本地字幕扫描失败 dir=%s: %s", src_root, exc)
        return []
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            continue
        new_name = match_sidecar_target_name(video_origin_name, video_target_name, entry.name, exts=exts)
        if not new_name:
            continue
        dst_path = dst_root / new_name
        if dst_path == entry:
            continue
        if dst_path.exists():
            outcomes.append(ApplyOutcome(status="skipped", dest_path=str(dst_path), message="目标字幕已存在，跳过"))
            continue
        try:
            dst_root.mkdir(parents=True, exist_ok=True)
            if eff_action == "hardlink":
                os.link(entry, dst_path)
            elif eff_action == "symlink":
                os.symlink(entry, dst_path)
            elif eff_action == "copy":
                shutil.copy2(entry, dst_path)
            else:
                shutil.move(str(entry), str(dst_path))
            outcomes.append(ApplyOutcome(status="applied", dest_path=str(dst_path), message="伴随字幕已联动"))
        except OSError as exc:
            logger.warning("本地伴随字幕处理失败 src=%s dst=%s: %s", entry, dst_path, exc)
            outcomes.append(ApplyOutcome(status="failed", dest_path=str(dst_path), error=str(exc)))
    return outcomes


__all__ = [
    "ApplyOutcome",
    "CONFLICT_POLICIES",
    "DEFAULT_RETRIES",
    "DEFAULT_SIDECAR_EXTS",
    "clean_empty_dirs",
    "ensure_dir_fid",
    "ensure_dir_path",
    "execute_item",
    "list_dir_names",
    "match_sidecar_target_name",
    "move_companion_sidecars",
    "move_companion_sidecars_local",
    "norm_join",
    "normalize_sidecar_exts",
    "path_to_fid",
    "pick_coexist_name",
    "resolve_fid_by_lsdir",
    "resolve_fid_with_fallback",
]
