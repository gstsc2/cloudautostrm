"""Per-destination identities for coexisting Emby versions."""

from __future__ import annotations

import os
import re
from typing import Any

from app.services.media_parser import parse_media_path, VIDEO_EXTS_WITH_CAS
from app.services.media_parser._tech_tags import extract_tech_profile

_BAD_LABEL = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def sanitize_version_label(value: Any) -> str:
    return _BAD_LABEL.sub("", value).strip()[:32].rstrip() if isinstance(value, str) else ""


def drama_destination_options(extra: dict[str, Any]) -> dict[str, Any]:
    template = extra.get("season_folder_template")
    return {
        "allow_multi_version_coexist": extra.get("allow_multi_version_coexist") is True,
        "multi_version_label": sanitize_version_label(extra.get("multi_version_label")),
        "auto_season_subdir": extra.get("auto_season_subdir") is True,
        "season_folder_template": template.strip() if isinstance(template, str) else "",
        **{k: extra[k] for k in ("target_season", "only_after_season") if k in extra},
    }


def apply_multi_version_label(filename: str, label: str, origin_name: str = "") -> str:
    label = sanitize_version_label(label)
    stem, ext = os.path.splitext(filename)
    if not label and origin_name and origin_name != filename and not extract_tech_profile(stem).quality_tier:
        label = extract_tech_profile(origin_name).quality_tier
    suffix = f" - {label}"
    if not label or stem.casefold().endswith(suffix.casefold()):
        return filename
    return f"{stem}{suffix}{ext}"


def version_keys(
    filename: str, season: int | None, label: str = "", ignore_ext: bool = False, origin: str = "",
) -> set[tuple]:
    """A label identifies the episode across encodes. Unlabelled versions need media evidence."""
    stem, ext = os.path.splitext(filename.strip())
    keys = {("name", filename.strip().casefold())}
    if ignore_ext:
        keys.add(("stem", stem.strip().casefold()))
    if ext.lower() not in VIDEO_EXTS_WITH_CAS and ext.lower() != ".strm":
        return keys
    base, sep, tag = stem.rpartition(" - ")
    if label and stem.casefold().endswith(f" - {label}".casefold()):
        base, tag = stem[:-len(label) - 3], label
    elif not sep or not parse_media_path(base + ext, treat_as_path=False).ep_start:
        base, tag = stem, ""
    parsed = parse_media_path(base + ext, treat_as_path=False)
    source = parse_media_path(origin, treat_as_path=False) if origin and origin != filename else parsed
    slot = parsed if parsed.ep_start else source
    if not slot.ep_start:
        # Legacy bare titles have no episode or encode evidence for a second version.
        if (not label and not sep and parsed.normalized_key and parsed.normalized_key == source.normalized_key
                and not any((parsed.quality_score, source.quality_score, slot.year, slot.season, slot.variety_date))):
            # Require the exact spelling too: title normalization alone can collapse distinct releases.
            keys.add(("unversioned", parsed.normalized_key, stem.casefold()))
        return keys
    sn = slot.season if slot.season is not None else (season if season is not None else 1)
    episode = (sn, slot.ep_start, slot.ep_end or slot.ep_start)
    normalized = sanitize_version_label(tag).casefold()
    if normalized:
        keys.add(("label", episode, normalized))
    quality = (parsed.quality_tier or source.quality_tier, parsed.codec or source.codec, parsed.hdr or source.hdr)
    if any(quality):
        keys.add(("encode", episode, quality, normalized))
    return keys
