"""Read a destination once per plan, scoped to the directory that will receive each file."""

from __future__ import annotations

import logging
from typing import Any, Callable

from .common import get_fid, get_name, is_dir
from .multi_version import apply_multi_version_label, version_keys
from .season_subdir import (
    auto_season_enabled, existing_season_name, explicit_season, resolve_season_subdir,
    season_dir_number, season_quality_key,
)


logger = logging.getLogger(__name__)


class Destination:
    def __init__(self, relative: str, fid: str | None, items: list[dict], season: int | None, label: str, ignore_ext: bool = False):
        self.relative = relative
        self.fid = fid
        self.items = list(items)
        self.names = [get_name(row) for row in items if not is_dir(row) and get_name(row)]
        self.dirs = {get_name(row): get_fid(row) for row in items if is_dir(row) and get_name(row) and get_fid(row)}
        self.season = season
        self.label = label
        self.ignore_ext = ignore_ext
        self._versions: set[tuple] | None = None
        self._episode_pairs = None

    def episode_pairs(self):
        if self._episode_pairs is None:
            from app.services.media_parser import extract_existing_dest_episodes

            self._episode_pairs = extract_existing_dest_episodes(self.names)
        return self._episode_pairs

    def contains_version(self, origin: str, target: str) -> bool:
        if self._versions is None:
            self._versions = set()
            for name in self.names:
                self._versions.update(version_keys(name, self.season, self.label, self.ignore_ext))
        # Drives save the original name before renaming. Never adopt a pre-existing fid.
        if ("name", origin.strip().casefold()) in self._versions:
            return True
        return not self._versions.isdisjoint(version_keys(target, self.season, self.label, self.ignore_ext, origin))

    def reserve_version(self, target: str, origin: str = "") -> None:
        if self._versions is not None:
            self._versions.update(version_keys(target, self.season, self.label, self.ignore_ext, origin))

    def quality_key(self, filename: str) -> str | None:
        return season_quality_key(filename, self.season)

    def record_saved(self, name: str, fid: str) -> None:
        self._episode_pairs = None
        self.names.append(name)
        self.items.append({"file_name": name, "fid": fid})
        self.reserve_version(name)


class DramaDestinations:
    def __init__(self, data: dict[str, Any], root_items: list[dict], list_dir: Callable[[str], dict]):
        self.data = data
        self.list_dir = list_dir
        self.coexist = data.get("allow_multi_version_coexist") is True
        self.label = data.get("multi_version_label", "") if self.coexist else ""
        self.auto = auto_season_enabled(data)
        self.ignore_ext = bool(data.get("ignore_extension"))
        self.template = data.get("season_folder_template", "") if self.auto else ""
        self.root = Destination("", None, root_items, season_dir_number(data.get("savepath"), self.template), self.label, self.ignore_ext)
        self.folders = {"": self.root}
        self.planned_seasons: dict[int, str] = {}
        self._pending_version: tuple[str, str] | None = None
        self.derived_label_used = False

    def folder(self, relative: str) -> Destination:
        if relative not in self.folders:
            parent, _, name = relative.rpartition("/")
            fid = self.folder(parent).dirs.get(name)
            listing = self.list_dir(fid) if fid else {}
            items = ((listing or {}).get("data") or {}).get("list") or []
            self.folders[relative] = Destination(relative, fid, items, season_dir_number(name, self.template), self.label, self.ignore_ext)
        return self.folders[relative]

    def resolve(self, target: str, origin: str, relative: str = "") -> Destination:
        # Preview and both transfer planners call target_name(target) immediately after resolve.
        self._pending_version = (target, origin) if self.coexist and not self.label else None
        if not self.auto:
            return self.folder(relative)
        if self.root.season is not None:
            return self.root
        # Preserve structural seasons unless the file itself identifies a different season.
        # This keeps every season directly discoverable from the task savepath.
        for segment in reversed(relative.replace("\\", "/").split("/")):
            number = season_dir_number(segment, self.template)
            if number is not None and explicit_season(target, origin) in (None, number):
                name = existing_season_name(number, segment, self.root.dirs, self.template)
                return self.folder(self.planned_seasons.setdefault(number, name))
        name = resolve_season_subdir(self.data, target, origin, parent_dir=relative, existing_dirs=self.root.dirs)
        number = season_dir_number(name, self.template)
        if number is not None:
            name = self.planned_seasons.setdefault(number, name)
        return self.folder(name)

    def target_name(self, name: str, origin_name: str = "") -> str:
        if not self.coexist:
            return name
        pending, self._pending_version = self._pending_version, None
        if not origin_name and pending and pending[0] == name:
            origin_name = pending[1]
        target = apply_multi_version_label(name, self.label, origin_name)
        if not self.label and target != name:
            self.derived_label_used = True
        return target


def destination_upgrade_metas(
    origin_name: str, target_name: str, *, dest_items: list, dest_dir: str, parent_dir: str, full_path: str,
    task_title: str, media_type: str, allow_hdr: bool, account_name: str, account_id: int | None, drive_type: str,
) -> list[Any]:
    """Use a live directory hit when the library cache has not caught up with the last save."""
    from app.services.drama_episode_slot import find_dest_slot_collision
    from app.services.drama_quality_policy import parse_media_quality
    from app.services.library_episode_dedup import ExistingEpisodeMeta

    hit, slot = find_dest_slot_collision(
        origin_name, target_name or origin_name, dest_file_list=dest_items, parent_dir=parent_dir,
        full_path=full_path, task_tmdb_title=task_title, media_type=media_type, allow_hdr_variants_coexist=allow_hdr,
    )
    if not hit or not get_name(hit) or not get_fid(hit):
        return []
    name = get_name(hit)
    raw_size = hit.get("size")
    try:
        size = int(raw_size) if raw_size is not None and not isinstance(raw_size, bool) else None
    except (TypeError, ValueError) as exc:
        logger.debug("Invalid destination file size %r: %s", raw_size, exc)
        size = None
    quality = parse_media_quality(name, file_size=size)
    return [ExistingEpisodeMeta(
        ep_key=slot.ep_key or "", file_name=name, size=size, resolution_rank=int(quality.rank),
        hdr_tag=str(quality.hdr_tag or ""), full_path=f"{dest_dir.rstrip('/')}/{name}", fid=get_fid(hit),
        account_id=account_id, account_name=account_name, drive_type=drive_type,
        quality_label=str(quality.label or "unknown"),
    )]
