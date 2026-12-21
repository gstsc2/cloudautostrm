"""Music-only STRM projection. No video pipeline, probes, warming or library-wide refresh."""
from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from sqlalchemy.exc import SQLAlchemyError

from app.core.net_safety import safe_http_request_bounded, scrub_sensitive_text
from app.db.session import session_scope
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled
from app.services.dl302_strm import _ANCHOR_SKIP_DRIVE_TYPES
from app.services.dl302_strm_parts.ownership import render
from app.services.drive_provider_service import provider_download_by_fid
from app.services.lsdir_engine.cliff_guard import CLIFF_DROP_MIN_EXISTING_ITEMS

from .config_store import targets_query, validate_config, video_settings
from .scanner import relative_file, scan_source
from .storage import Manifest, atomic_write, checked, digest, owned

COVERS = {"cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "album.jpg", "artwork.jpg"}


def download_companion(account_id, row, cap, check):
    info = provider_download_by_fid(account_id, row["fid"], file_size=int(row.get("size") or 0),
                                    pickcode=row.get("pick_code") or "", priority="background")
    return fetch_bytes(info, cap, check)


def fetch_bytes(info, cap, check, *, request=safe_http_request_bounded):
    response, body = request(None, "GET", info["url"], headers=info.get("headers") or {},
                             timeout=(5, 20), check_active=check, max_bytes=cap,
                             allow_private_networks=False, allow_loopback=False, resolve_dns=True)
    if response.status_code != 200 or not body or len(body) > cap:
        raise ValueError("未能下载完整的歌词或封面。")
    return body


def _track_bytes(settings, account, row):
    prefix = settings["strm_prefix_url"]
    cfg = {**settings, "dl2_strm_drives": [account.drive_type], "strm_embed_fid_anchor": True}
    link = render(cfg, "independent", account, row["full_path"], row["fid"], row.get("pick_code"),
                  row.get("size"), False)
    if not link.startswith(prefix.rstrip("/") + "/dl2/") or not parse_qs(urlsplit(link).query).get("sig"):
        raise ValueError("当前网盘无法生成签名播放地址。")
    return link.encode()


def _plan(cfg, source, rows):
    plans, occupied = [], set()
    for row in rows:
        path = relative_file(source, row)
        ext = path.suffix.lower()
        if ext in cfg["audio_extensions"]:
            path, kind = path.with_suffix(".strm"), "strm"
        elif cfg["sync_lyrics"] and ext == ".lrc":
            kind = "lyrics"
        elif cfg["sync_covers"] and path.name.lower() in COVERS:
            kind = "covers"
        else:
            continue
        key = str(path).casefold()
        if key in occupied:
            raise ValueError("同一目录有重名歌曲或附件，请先区分文件名。")
        occupied.add(key)
        plans.append((str(path), kind, row))
    return plans


def _refresh(cfg, dirty, check):
    from app.services.coordinate_broker import target_extra
    from app.services.media_post.refresh import _emby_notify_paths

    query = targets_query().where(ExternalMediaTarget.enabled.is_(True))
    if cfg["media_server_target_id"] is not None:
        query = query.where(ExternalMediaTarget.id == cfg["media_server_target_id"])
    with session_scope(auto_commit=False) as db:
        targets = list(db.scalars(query))
        db.expunge_all()
    paths = sorted(dirty)
    ok = bool(targets)
    for target in targets:
        for start in range(0, len(paths), 50):
            check()
            # Only Media/Updated. The generic video flow can fall back to a full scan.
            sent, _ = _emby_notify_paths(
                target.url, target.token, paths[start:start + 50], None,
                strm_root_dir=cfg["output_dir"], strm_path_map=target_extra(target).get("strm_path_map"),
                target=target,
            )
            ok &= sent
    return ok


@dataclass(frozen=True)
class _CleanupPlan:
    account: DriveAccount
    entries: dict
    subdir: str
    cloud: set[str]
    retained: set[str]
    tracks: set[str]


class MusicSync:
    def __init__(self, config, *, dry_run=False, cancel_event=None, progress=None):
        with session_scope(auto_commit=False) as db:
            self.settings = video_settings(db)
        self.cfg = validate_config(config, video_root=self.settings["strm_root_dir"])
        self.root = Path(self.cfg["output_dir"])
        self.prefix = self.settings.get("strm_prefix_url") or ""
        self.dry = dry_run
        self.cancel_event, self.progress = cancel_event, progress
        self.manifest = Manifest()
        self.baseline_changed = False
        self.dirty = set()
        self.stats = dict(strm=0, lyrics=0, covers=0, skipped=0, deleted=0, errors=0, samples=[])
        self.message = ""

    def check(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise CancelledError

    def fail(self, message):
        self.stats["errors"] += 1
        self.message = scrub_sensitive_text(message)

    def _write(self, account, entries, rel, kind, row, download):
        path = checked(self.root, self.root / rel)
        prior = entries.get(rel)
        if path.exists() and not owned(self.root, path, prior, self.prefix, replacing=True):
            self.stats["skipped"] += 1
            return
        cap = self.cfg["max_companion_size_mb"] << 20
        info = {"fid": row["fid"], "size": row.get("size"), "mtime": str(row.get("updated_at_remote") or ""),
                "cloud": row["full_path"], "kind": kind}
        body = None
        if kind == "strm":
            if self.prefix:
                body = _track_bytes(self.settings, account, row)
            elif not self.dry:
                raise ValueError("请先配置播放地址。")
            if path.exists() and body and digest(body) == prior["sha256"]:
                self.stats["skipped"] += 1
                return
        else:
            if (row.get("size") or 0) > cap or (path.exists() and all(prior.get(k) == v for k, v in info.items())):
                self.stats["skipped"] += 1
                return
            if not self.dry:
                body = download(account.id, row, cap, self.check)
                if not body or len(body) > cap or (info["size"] and len(body) != info["size"]):
                    raise ValueError("歌词或封面大小不符。")
        if self.dry:
            if len(self.stats["samples"]) < 50:
                self.stats["samples"].append(scrub_sensitive_text(rel, max_len=512))
        else:
            self.check()
            atomic_write(self.root, path, body, previous=prior, prefix=self.prefix)
            entries[rel] = {**info, "sha256": digest(body), "bytes": len(body)}
            self.dirty.add(path.parent.as_posix())
        self.stats[kind] += 1

    def _save_baseline(self, entries, tracks):
        # File keys always include the source subdirectory and a slash.
        record = {"paths": sorted(tracks)}
        if not self.dry and entries.get("accepted_baseline_paths") != record:
            entries["accepted_baseline_paths"] = record
            self.baseline_changed = True

    def _plan_cleanup(self, source, account, entries, rows, plans, complete):
        if not self.cfg["delete_removed"]:
            return
        managed = {entry["cloud"] for entry in entries.values() if entry.get("kind") == "strm"}
        baseline = entries.get("accepted_baseline_paths")
        if baseline is None:
            # Freeze legacy ownership before any additions, even on incomplete listings.
            previous = managed
            if previous:
                self._save_baseline(entries, previous)
        else:
            paths = baseline["paths"]
            if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
                raise ValueError("音乐同步基准记录损坏，已停止清理。")
            previous = set(paths)
        if not complete:
            self.fail("有目录返回空结果，本次未清理本地文件。")
            return
        cloud = {row["full_path"] for row in rows}
        tracks = {row["full_path"] for _, kind, row in plans if kind == "strm"}
        # Cleanup may have been disabled while the library grew. Check both sets
        # independently so additions from rejected scans cannot mask a drop either.
        if any(len(paths) >= max(CLIFF_DROP_MIN_EXISTING_ITEMS, len(paths & tracks) * 10)
               for paths in (previous, managed)):
            self.fail("网盘中的歌曲数量突然减少，本次未清理本地文件。")
            return
        return _CleanupPlan(account, entries, source["subdir_name"], cloud, {rel.casefold() for rel, _, _ in plans}, tracks)

    def _prune(self, plan: _CleanupPlan):
        for rel, entry in list(plan.entries.items()):
            self.check()
            if (rel.casefold() in plan.retained or entry.get("cloud") in plan.cloud
                    or not rel.startswith(plan.subdir + "/")):
                continue
            path = checked(self.root, self.root / rel)
            if not path.exists():
                if not self.dry:
                    del plan.entries[rel]
                continue
            if not owned(self.root, path, entry, self.prefix):
                self.stats["skipped"] += 1
                continue
            if not self.dry:
                self.check()
                assert_external_writes_enabled("音乐清理")
                checked(self.root, path).unlink()
                del plan.entries[rel]
                self.dirty.add(path.parent.as_posix())
            self.stats["deleted"] += 1

    def _prune_all(self, pending: list[_CleanupPlan]):
        # Recheck every account after the last listing, before the first unlink.
        with session_scope(auto_commit=False) as db:
            for plan in pending:
                account = plan.account
                current = db.get(DriveAccount, account.id)
                if (not current or not current.enabled or current.credential_epoch != account.credential_epoch
                        or current.drive_type != account.drive_type or current.name != account.name):
                    self.fail("扫描期间账号发生变更，已保留本地文件。")
                    return
        for plan in pending:
            self._prune(plan)
        for plan in pending:
            self._save_baseline(plan.entries, plan.tracks)

    def source(self, source, scan, download) -> _CleanupPlan | None:
        with session_scope(auto_commit=False) as db:
            account = db.get(DriveAccount, source["account_id"])
            if not account or not account.enabled:
                self.fail("网盘账号不可用，已保留本地文件。")
                return
            db.expunge(account)
        if account.drive_type in _ANCHOR_SKIP_DRIVE_TYPES:
            self.fail("此网盘暂不支持签名播放，请更换音乐来源。")
            return
        rows, complete = scan(source, live=self.cfg["delete_removed"], check=self.check)
        plans = _plan(self.cfg, source, rows)
        if not any(kind == "strm" for _, kind, _ in plans):
            self.fail("未找到音频文件，已保留本地文件。请检查网盘目录和音频格式。")
            return
        entries = self.manifest.entries(self.root, source, create=not self.dry)
        cleanup = self._plan_cleanup(source, account, entries, rows, plans, complete)
        for index, (rel, kind, row) in enumerate(plans):
            self.check()
            if self.progress and index % 20 == 0:
                self.progress(index, len(plans))
            try:
                self._write(account, entries, rel, kind, row, download)
            except (CancelledError, SQLAlchemyError):
                raise
            except Exception:
                self.fail("部分播放文件未能保存，请检查播放地址和目录权限。" if kind == "strm"
                          else "部分歌词或封面未能保存，请检查网盘连接和文件大小。")
        return cleanup

    def run(self, *, scan=scan_source, download=download_companion):
        if not self.dry:
            assert_external_writes_enabled("音乐同步")
        enabled = [source for source in self.cfg["sources"] if source["enabled"]]
        try:
            if not self.prefix and not self.dry:
                self.fail("请先在播放设置中填写 STRM 播放地址。")
            elif not enabled:
                self.fail("请先添加并启用音乐来源。")
            else:
                pending = []
                for source in enabled:
                    self.check()
                    try:
                        cleanup = self.source(source, scan, download)
                        if cleanup:
                            pending.append(cleanup)
                    except CancelledError:
                        raise
                    except SQLAlchemyError:
                        self.fail("暂时无法读取本地记录，请稍后重试。")
                    except Exception:
                        self.fail("未能完整读取音乐目录，请检查网盘连接、目录名称和重名文件。")
                if len(pending) == len(enabled) and not self.stats["errors"]:
                    self.check()
                    self._prune_all(pending)
        except CancelledError:
            self.message = "已停止同步。"
        except SQLAlchemyError:
            self.fail("暂时无法读取本地记录，请稍后重试。")
        except Exception:
            self.fail("未能完成音乐清理，请检查本地目录权限。")
        finally:
            if (self.dirty or self.baseline_changed) and not self.dry:
                self.manifest.save()
        if self.dirty and self.cfg["refresh_media_server"] and not self.dry:
            try:
                if not _refresh(self.cfg, self.dirty, self.check):
                    self.fail("音乐目录已更新，媒体服务器未能完成局部刷新。")
            except CancelledError:
                self.message = "已停止同步。"
            except Exception:
                self.fail("音乐目录已更新，请检查媒体服务器连接。")
        if not self.prefix and self.dry and not self.message:
            self.message = "预演完成，未写入文件。同步前请先在播放设置中填写 STRM 播放地址。"
        message = self.message or ("预演完成，未写入文件。" if self.dry else "音乐同步完成。")
        return {**self.stats, "ok": not self.stats["errors"], "message": scrub_sensitive_text(message)}
