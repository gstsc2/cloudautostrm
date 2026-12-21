"""Map one changed cloud file to its output and arbitrate shared STRM paths."""

from dataclasses import dataclass
from pathlib import PurePosixPath
import re

from sqlalchemy import func, select

from app.models.drive_account import DriveAccount

from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.services.dl302_settings import extract_strm_preserve_scan_root
from app.services.lsdir_engine.cache_versions import real_path
from app.services.dl302_strm_parts.streaming_writer import scope_scan_output
from app.services.library_episode_dedup_targets import load_sync_fake_exts, strip_sync_fake_ext


@dataclass(frozen=True)
class Projection:
    rel: str
    url: str
    aid: int
    path: str
    rank: tuple
    fid: str


def source_rank(config, cas):
    return int(cas != (config.get("strm_source_priority") == "cas_first"))


def account_rank(account):
    priority = getattr(account, "priority", None)
    return (100 if priority is None else int(priority), int(account.id))


def render(config, mode, account, path, fid, pick_code, size, cas):
    from app.services import dl302_strm as strm

    prefix, token = config["strm_prefix_url"], str(config.get("dl2_url_token") or "").strip() or None
    if mode == "auto":
        url = strm.render_auto_strm_url(prefix, path)
    else:
        url = strm.render_account_strm_url(prefix, account.drive_type, account.name, path,
                                           dl2_drives=config.get("dl2_strm_drives"))
    url = strm._append_dl2_url_token(url, token)
    if mode == "independent" and not cas and config.get("strm_embed_fid_anchor", True):
        url = strm._append_strm_anchor_params(url, drive_type=account.drive_type, fid=fid or None,
            pick_code=pick_code or None, account_id=int(getattr(account, "account_id", None) or account.id),
            file_size=int(size or 0), url_token=token)
    return url


class Ownership:
    def __init__(self, db, config, account):
        from app.services import dl302_strm as strm

        self.db, self.config = db, config
        self.mode = strm._normalize_strm_mode(config.get("strm_mode"))
        self.shared = self.mode == "auto" or config.get("strm_layout") == "flat"
        accounts = [account]
        self.protection_only = set()
        if self.shared:
            from app.services.drive_account_roles import get_account_role, is_non_ingest_role

            enabled = db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True),
                                 func.lower(func.trim(DriveAccount.drive_type)).in_(strm._strm_active_drive_types(db))))
            accounts = [a for a in enabled if not is_non_ingest_role(get_account_role(a))]
            # Only full-rebuild sources may take over. All other enabled replicas veto unlink.
            self.protection_only = {a.id for a in accounts if a.runtime_status != "active"
                                    or not strm.account_supports_strm_302(a)[0]}
        self.sources = {}
        self.accounts = {}
        for acc in accounts:
            if self.mode != "auto" and not strm._drive_route_for(acc.drive_type, dl2_drives=config.get("dl2_strm_drives")):
                continue
            if sources := strm.list_account_strm_sources(config, acc, include_staging=False):
                self.accounts[acc.id] = acc
                self.sources[acc.id] = sources
        self.rules = load_sync_fake_exts(db, list(self.accounts))

    def project(self, acc, path, *, fid="", pick_code="", file_size=0, deleting=False):
        from app.services import dl302_strm as strm

        if not path or ".." in PurePosixPath(path.replace("\\", "/")).parts:
            return None
        full = strm._normalize_relative_media_path(path)
        if strm.is_staging_path(full) or strm._is_internal_legacy_casx_path(full) or full.startswith("/_回收/"):
            return None
        sources = self.sources.get(acc.id, ())
        cfg = strm._load_account_config(acc)
        for key in ("default_transfer_dir", "transfer_dir", "offline_dir"):
            base = strm._normalize_posix_dir(cfg.get(key))
            if base != "/" and full.startswith(base + "/") and all(src.scan_base_path != base for src in sources):
                return None
        real = strip_sync_fake_ext(full, self.rules.get(acc.id, ()), strm._VIDEO_EXTS)
        for idx, src in enumerate(sources):
            if not strm._is_allowed_media_file_path(real, src.allowed_exts):
                continue
            rel = strm._to_relative_media_path(full, src.scan_base_path)
            output = strm._normalize_strm_output_relative_path(rel)
            if not rel or not output:
                continue
            cas = full.lower().endswith(".cas")
            if cas and not deleting and not strm._is_cas_file_playable_locally(full, rel, self.config.get("cas_root_dir") or ""):
                continue
            key = scope_scan_output(strm.extract_dl302_strm_output_subdir(acc), src.scan_base_path,
                                    strm._media_path_to_strm_relative_path(output), extract_strm_preserve_scan_root(acc))
            if not self.shared:
                name = strm._sanitize_path_segment(str(acc.name or "").strip() or f"account-{acc.id}")
                key = strm._join_relative_output(name, key)
            safe = "/".join(strm._safe_strm_path_parts(PurePosixPath(key.lstrip("/")).parts))
            url = render(self.config, self.mode, acc, full if src.use_full_path_for_url else rel,
                         fid, pick_code, file_size, cas)
            rank = (source_rank(self.config, cas), *account_rank(acc), idx, full)
            return Projection(safe, url, acc.id, full, rank, fid)
        return None

    def _replicas(self, acc, rel, reader):
        """Seek the original stem range, then reproject to verify suffix, casing and digest."""
        from app.services import dl302_strm as strm

        if not rel.endswith(".strm"):
            return
        prefixes = set()
        for src in self.sources[acc.id]:
            scope = scope_scan_output(strm.extract_dl302_strm_output_subdir(acc), src.scan_base_path,
                                      "_", extract_strm_preserve_scan_root(acc))
            prefix = "/".join(strm._safe_strm_path_parts(PurePosixPath(scope.lstrip("/")).parts))[:-1]
            if not rel.startswith(prefix):
                continue
            stem = rel[len(prefix):-5]
            # A lossy component cannot be reversed. Seek only up to its retained prefix.
            digest = re.search(r"_[\da-f]{8}(?=\.|/|$)", stem)
            if digest:
                stem = stem[:digest.start()]
                if stem.rsplit("/", 1)[-1] == "strm":
                    stem = stem[:-4]
            else:
                stem += "."
            prefixes.add(src.scan_base_path.rstrip("/") + "/" + stem)
        for prefix in sorted(prefixes):
            if reader.get_bind().dialect.name == "sqlite":
                match = (Cache.full_path >= prefix) & (Cache.full_path < prefix + "\U0010ffff")
            else:
                from app.services.drive_account_lsdir_cache import _escape_like
                match = real_path().like(_escape_like(prefix) + "%", escape="\\")
            query = select(real_path().label("full_path"), Cache.fid, Cache.pick_code, Cache.size, Cache.is_dir).where(
                Cache.account_id == acc.id, match)
            yield from reader.execute(query)

    def winner(self, rel, incoming=None, *, excluded=None, skip_account=None, protection_only=False, reader=None):
        if not self.shared:
            return incoming
        best = None if incoming and incoming.aid in self.protection_only else incoming
        for acc in sorted(self.accounts.values(), key=account_rank):
            if acc.id == skip_account or (acc.id in self.protection_only) != protection_only:
                continue
            if best and best.rank[0] == 0 and account_rank(acc) > best.rank[1:3]:
                break
            for path, fid, pc, size, is_dir in self._replicas(acc, rel, reader or self.db):
                if is_dir or (acc.id, path, fid) == excluded or (incoming and (acc.id, path) == (incoming.aid, incoming.path)):
                    continue
                item = self.project(acc, path, fid=fid, pick_code=pc, file_size=size, deleting=protection_only)
                if item and item.rel == rel and (not best or item.rank < best.rank):
                    best = item
        return best
