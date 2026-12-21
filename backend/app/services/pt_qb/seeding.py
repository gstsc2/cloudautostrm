"""Read-only download tree, same-volume ingest and shared retire decisions."""
import errno
import logging
import math
import os
import re
from collections import Counter
from pathlib import Path, PurePosixPath

from app.core.errors import bad_request
from app.core.net_safety import validate_local_organize_path
from app.core.path_utils import ensure_world_readable_dir, ensure_world_readable_file
from app.services.media_parser import parse_media_path
from app.services.monitor_organize.applier import move_companion_sidecars_local
from app.services.monitor_organize.naming import build_name_plan
from app.services.monitor_organize.scanner import (
    DEFAULT_VIDEO_EXTS,
    OFFLINE_BT_IGNORE_DIRS,
    is_video_name,
    walk_local_videos,
)
from .qb_client import tags
from .security import scrub_pt_sensitive_text, upstream

_CROSS_DEVICE = "源下载路径与媒体库目标不在同一挂载卷，无法创建零空间硬链接（为保护做种源文件，已禁止移动或复制）"
_SAMPLE_VIDEO_STEM_RE = re.compile(
    r"(?:^|[._\-\s\[(\u3010])(?:sample|trailer|teaser|preview|bonus|promo)(?:$|[._\-\s\])\u3011\d])",
    re.IGNORECASE,
)
_AD_SAMPLE_KEYWORDS: tuple[str, ...] = ("样片", "广告", "宣传片", "片花")
_RETIRE_SIDECARS = frozenset({
    ".nfo", ".txt", ".jpg", ".jpeg", ".png", ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".url", ".html",
})
_MAX_RETIRE_SIDECAR_BYTES = 20 * 1024 * 1024  # 与附属文件镜像的默认上限一致


def _checked(path):
    if not path.is_absolute() or ".." in path.parts or path.parent == path:
        raise ValueError
    validate_local_organize_path(str(path))
    if path.resolve() != path or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError
    return path


def _source(qb, task):
    raw = task.get("content_path")
    if not isinstance(raw, str) or not raw:
        raise ValueError
    path = Path(raw)
    if qb.qb_path_prefix:
        remote = PurePosixPath(raw.replace("\\", "/"))
        relative = remote.relative_to(PurePosixPath(qb.qb_path_prefix.replace("\\", "/")))
        if not relative.parts:
            raise ValueError
        path = Path(qb.local_path_prefix).joinpath(*relative.parts)
    return _checked(path)


def _video(path):
    return is_video_name(path.name, DEFAULT_VIDEO_EXTS) or path.suffix.lower() in (".iso", ".m2ts", ".vob")


def _raise_scan_error(error):
    raise error


def _is_sample_video_name(name: str) -> bool:
    stem = Path(str(name or "")).stem.strip()
    if not stem:
        return False
    low = stem.lower()
    if low == "sample" or _SAMPLE_VIDEO_STEM_RE.search(stem):
        return True
    return any(tok in low for tok in _AD_SAMPLE_KEYWORDS)


def _is_ignored_video_path(root: Path, path: Path) -> bool:
    if _is_sample_video_name(path.name):
        return True
    try:
        rel_parents = path.relative_to(root).parts[:-1]
    except ValueError:
        rel_parents = ()
    return any(str(part or "").strip().lower() in OFFLINE_BT_IGNORE_DIRS for part in rel_parents)


def _inventory(root, *, for_ingest):
    """入库仅选正片，删源则枚举所有目录项以计数种内硬链接。"""
    if root.is_file():
        if for_ingest and not _video(root):
            raise ValueError
        return [root]
    if not root.is_dir():
        raise ValueError
    files_found = []
    for folder, dirs, files in os.walk(root, onerror=_raise_scan_error):
        kept_dirs = []
        for name in dirs:
            dpath = Path(folder) / name
            if dpath.is_symlink() or (os.name == "nt" and dpath.resolve() != dpath):
                raise ValueError
            if for_ingest and str(name or "").strip().lower() in OFFLINE_BT_IGNORE_DIRS:
                continue
            kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in files:
            file = Path(folder) / name
            if file.is_symlink() or (os.name == "nt" and file.resolve() != file):
                raise ValueError
            if not for_ingest or (_video(file) and not _is_ignored_video_path(root, file)):
                files_found.append(file)
        if len(files_found) > 10000:
            raise ValueError
    if not files_found:
        raise ValueError
    return files_found


def _retire_stats(root, *, submitted):
    if submitted:
        # 只有确认整个根已被 qB 移除才能按零计数。is_dir/is_file 可能吞掉权限错误。
        try:
            root.stat()
        except FileNotFoundError:
            logging.getLogger(__name__).debug("PT 退种复核：已提交任务根路径已移除")
            return [], True
    stats = []
    complete = True
    for path in _inventory(root, for_ingest=False):
        try:
            stats.append((path, path.stat()))
        except (OSError, ValueError, RuntimeError) as exc:
            # 仅已提交给 qB 的条目允许逐项消失。继续统计异常前后的所有可读别名。
            if not (submitted and isinstance(exc, FileNotFoundError)):
                complete = False
            logging.getLogger(__name__).debug("PT 硬链接校验：单项未能读取 (%s)", type(exc).__name__)
    return stats, complete


class _RetirePlan(list):
    """仅在本轮保留共享记录。qB 已删掉另一任务后，非视频别名可能只剩一条链接。"""

    def __init__(self):
        super().__init__()
        self.shared_inodes: set[tuple[int, int]] = set()


def _verified_batch(qb, tasks, *, submitted=(), shared_inodes=None):
    shared = shared_inodes if shared_inodes is not None else set()
    internal = Counter()
    protected = {}
    # qB 接收请求后可能还没完成 unlink，先前已提交但仍存在的条目仍属批内。
    for index, task in enumerate((*submitted, *tasks)):
        pending_unlink = index < len(submitted)
        try:
            stats, complete = _retire_stats(_source(qb, task), submitted=pending_unlink)
        except (OSError, ValueError, RuntimeError) as exc:
            logging.getLogger(__name__).debug("PT 硬链接校验未通过 (%s)", type(exc).__name__)
            return set()
        if not complete:
            # 未知 inode 可能就是当前文件的最后一个别名，不能将其当作批外副本。
            return set()
        entries = []
        has_video = False
        for path, stat in stats:
            if not stat.st_ino or stat.st_nlink < 1:
                return set()
            inode = stat.st_dev, stat.st_ino
            internal[inode] += 1
            suffix = path.suffix.lower()
            video = suffix in (*DEFAULT_VIDEO_EXTS, ".iso", ".m2ts", ".vob")
            has_video = has_video or video
            # 上轮退种可能已移除该 inode 的视频文件名。未知后缀即使只剩一条链接也必须核验。
            sidecar = suffix in _RETIRE_SIDECARS and stat.st_size <= _MAX_RETIRE_SIDECAR_BYTES
            if video or not sidecar or stat.st_nlink > 1 or internal[inode] > 1:
                shared.add(inode)
            entries.append((inode, stat.st_nlink))
        if has_video and not pending_unlink:
            protected[id(task)] = entries
    # 只豁免从未共享的独立附属文件。每次都按仍存在的批内目录项扣减。
    return {key for key, entries in protected.items() if all(
        links > internal[inode] for inode, links in entries if inode in shared
    )}


def verified(qb, task):
    return id(task) in _verified_batch(qb, [task])


def _plan_dest(src, target, task):
    media = parse_media_path(src.name, src.parent.name, fallback_title=task["name"])
    series = media.ep_start is not None
    plan = build_name_plan(media_type="tv" if series else "movie", title=media.clean_title or src.stem,
                           year=media.year, season=media.season, episode=media.ep_start, episode_end=media.ep_end,
                           ext=src.suffix, category="剧集" if series else "电影", tmdb_id=media.embedded_tmdb_id)
    dest = _checked(target.joinpath(*plan.dir_parts, plan.file_name))
    if not dest.is_relative_to(target) or dest == src:
        raise ValueError
    ancestor = next(p for p in dest.parents if p.exists())
    if src.stat().st_dev != ancestor.stat().st_dev:
        raise OSError(errno.EXDEV, _CROSS_DEVICE)
    if dest.exists() and not dest.samefile(src):
        raise ValueError
    return dest


def _link(src, dest, target, task, created_files):
    ensure_world_readable_dir(dest.parent, stop_at=target)
    existed = dest.exists()
    if not existed:
        os.link(src, dest)
        created_files.append(dest)
    if not dest.samefile(src):
        raise ValueError
    ensure_world_readable_file(dest, stop_at=target)
    outcomes = move_companion_sidecars_local(source_dir=str(src.parent), target_dir=str(dest.parent),
                                              video_origin_name=src.name, video_target_name=dest.name,
                                              eff_action="hardlink")
    for item in outcomes:
        if item.status == "done" and item.target_path:
            created_files.append(Path(item.target_path))
    if any(item.status == "failed" for item in outcomes):
        raise ValueError
    return dest


def hardlink(cfg, task, category=""):
    if not completed(task):
        raise bad_request("VALIDATION_ERROR", "仅可整理已完成的下载")
    if not category:
        category = next((r.media_type for r in cfg.category_routes if r.qb_category
                         and r.qb_category == task.get("category")), "default")
    directory = cfg.route(category).organize_target_dir
    if not directory:
        raise bad_request("VALIDATION_ERROR", "请先配置分类入库目录")
    created_files: list[Path] = []
    try:
        root, target = _source(cfg.qb, task), _checked(Path(directory))
        if target.is_relative_to(root) or root.is_relative_to(target):
            raise ValueError
        videos = _inventory(root, for_ingest=True)
        if root.is_dir():
            scanned, _, errors = walk_local_videos(str(root))
            filtered_scanned = {Path(s.fid) for s in scanned if not _is_ignored_video_path(root, Path(s.fid))}
            if errors or filtered_scanned != set(videos):
                raise ValueError
        # 先做全量目标路径与冲突预检，避免多集包中途冲突遗留半成品硬链接
        planned: list[tuple[Path, Path]] = []
        seen_dests: set[Path] = set()
        for src in videos:
            dest = _plan_dest(src, target, task)
            if dest in seen_dests:
                raise ValueError
            seen_dests.add(dest)
            planned.append((src, dest))
        destinations = [_link(src, dest, target, task, created_files) for src, dest in planned]
    except (ValueError, OSError, RuntimeError) as exc:
        for created in reversed(created_files):
            try:
                if created.exists():
                    created.unlink()
            except OSError as rm_exc:
                logging.getLogger(__name__).debug("PT 硬链接回滚清理失败 (%s)", type(rm_exc).__name__)
        if isinstance(exc, OSError) and exc.errno == errno.EXDEV:
            raise bad_request("PT_QB_CROSS_DEVICE_HARDLINK", _CROSS_DEVICE) from None
        raise bad_request("VALIDATION_ERROR", "硬链接失败，请检查路径、权限、目标冲突或目录中的视频") from None
    if cfg.seeding_policy.trigger_emby_refresh_after_link:
        from app.services.dl302_strm_parts.media_refresh import schedule_async_dirty_dir_media_refresh

        schedule_async_dirty_dir_media_refresh(root_dir=str(target), trigger="pt_qb",
                                               changed_dirs={str(p.parent.relative_to(target)) for p in destinations})
    return str(destinations[0])


def metric(task, key):
    try:
        value = float(task.get(key, 0))
        if not math.isfinite(value):
            raise upstream()
        return value
    except (TypeError, ValueError, OverflowError):
        raise upstream() from None


def completed(task):
    return metric(task, "progress") == 1 and task.get("state") not in ("error", "missingFiles", "checkingDL")


def _hr(task, state):
    return "cas_hr" in tags(task) or state["torrent_watch"].get(task["hash"], {}).get("is_hr", False)


def evaluate_retire_candidates(cfg, tasks, state):
    p = cfg.seeding_policy
    rows = _RetirePlan()
    for task in tasks:
        hours, ratio = metric(task, "seeding_time") / 3600, metric(task, "ratio")
        reason = ""
        if p.retire_only_managed and cfg.qb.managed_tag not in tags(task):
            reason = "非托管任务"
        elif not completed(task):
            reason = "下载未完成或状态异常"
        elif _hr(task, state):
            if p.hr_retire_mode == "never" or hours < p.hr_min_seed_hours:
                reason = "H&R 保护中"
        elif hours < p.min_seed_hours or (ratio < p.target_ratio and hours < 24 * p.max_seed_days):
            reason = "尚未达到保种要求"
        rows.append(dict(infohash=task["hash"], name=scrub_pt_sensitive_text(task["name"]),
                         will_retire=not reason, reason=reason or "已达到保种要求", seeding_hours=hours,
                         ratio=ratio, hardlink_verified=False, will_delete_files=False))
    _check_retire_links(cfg, tasks, rows)
    return rows


def _check_retire_links(cfg, tasks, rows):
    candidates = [task for task, row in zip(tasks, rows) if row["will_retire"]]
    verified_ids = _verified_batch(cfg.qb, candidates, shared_inodes=rows.shared_inodes)
    for task, row in zip(tasks, rows):
        if row["will_retire"]:
            linked = id(task) in verified_ids
            row.update(hardlink_verified=linked, will_delete_files=linked and cfg.seeding_policy.retire_delete_source_files)
            if cfg.seeding_policy.retire_delete_source_files and not linked:
                row.update(will_retire=False, reason="未确认全部内容文件及共享文件有本轮退种以外的硬链接，保留任务与源文件")


def retire_plan(cfg, tasks, state, *, dry_run):
    # 计划仅供筛选和预览，不能作为稍后执行物理删除的凭据。
    return evaluate_retire_candidates(cfg, tasks, state)


def retire_one(cfg, client, tasks, rows, index):
    row = rows[index]
    if not row["will_retire"]:
        return False
    if row["will_delete_files"]:
        # 先盘点其余待删种子（含非视频别名），最后 stat 当前种子，缩短核验与请求的间隔。
        remaining = [task for task, plan in zip(tasks[index + 1:], rows[index + 1:])
                     if plan["will_delete_files"]]
        submitted = [task for task, plan in zip(tasks[:index], rows[:index]) if plan["will_delete_files"]]
        current = tasks[index]
        remaining.append(current)
        if id(current) not in _verified_batch(cfg.qb, remaining, submitted=submitted, shared_inodes=rows.shared_inodes):
            row.update(will_retire=False, hardlink_verified=False, will_delete_files=False,
                       reason="删源前复核失败，未确认全部内容文件及共享文件仍有批外硬链接，已保留任务和源文件")
            logging.getLogger(__name__).warning("跳过退种 %s：%s", row["infohash"], row["reason"])
            return False
    client.action(row["infohash"], "delete", delete_files=row["will_delete_files"])
    return True


def retire(cfg, client, tasks, state, *, dry_run=True):
    rows = retire_plan(cfg, tasks, state, dry_run=dry_run)
    if not dry_run:
        for index in range(len(rows)):
            retire_one(cfg, client, tasks, rows, index)
    return {"items": rows, "dry_run": dry_run}


def manual_action(cfg, client, state, infohash, action, delete_files=False, force_hr_confirm=False):
    if action == "delete" and delete_files:
        task = client.task(infohash)
        if (_hr(task, state) and metric(task, "seeding_time") < cfg.seeding_policy.hr_min_seed_hours * 3600
                and not force_hr_confirm):
            raise bad_request("VALIDATION_ERROR", "H&R 保种时间不足，请再次确认")
        if not completed(task) or not verified(cfg.qb, task):
            raise bad_request("VALIDATION_ERROR", "未确认全部内容文件及共享文件的硬链接，拒绝删除源文件")
    client.action(infohash, action, delete_files=delete_files)
    return {"ok": True}
