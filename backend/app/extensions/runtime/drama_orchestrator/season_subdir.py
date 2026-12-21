"""Safe season-folder recognition and rendering shared by planning and snapshots."""

from __future__ import annotations

import re
from typing import Any, Iterable

from app.services.media_parser.normalizers import parse_cn_number
from app.services.monitor_organize.naming import DEFAULT_SEASON_FOLDER_TEMPLATE

_NUMBER = r"[零〇一二三四五六七八九十百两\d]{1,4}"
_SEASON = re.compile(rf"(?:Season[ ._-]*|S)(\d{{1,4}})(?!\d)|第\s*({_NUMBER})\s*季", re.I)
_EXPLICIT_SE = re.compile(r"S(\d{1,4})[ ._-]*E\d", re.I)
_EXPLICIT = re.compile(
    rf"(?:Season[ ._-]*|(?<![a-z])S)(\d{{1,4}})(?!\d)|第\s*({_NUMBER})\s*季", re.I
)
_FIELD = re.compile(r"\{season(?::(0?[1-9])?d)?\}")
_ILLEGAL = re.compile(r'[\\/:*?"<>|\x00-\x1f]|\.\.+')


def _template_parts(template: str) -> tuple[str, str, int]:
    # Only permit a bounded numeric placeholder. Never evaluate arbitrary format fields.
    text = str(template or "").strip()
    match = _FIELD.search(text)
    if not match or len(text) > 200 or text.count("{") != 1 or text.count("}") != 1:
        text = DEFAULT_SEASON_FOLDER_TEMPLATE
        match = _FIELD.search(text)
    prefix = _ILLEGAL.sub("", text[:match.start()]).lstrip(" .")
    suffix = _ILLEGAL.sub("", text[match.end():]).rstrip(" .")
    return prefix, suffix, int(match.group(1) or 0)


def season_dir_number(path: str | None, template: str = "") -> int | None:
    name = str(path or "").replace("\\", "/").strip().rstrip("/").rsplit("/", 1)[-1].strip()
    if name.casefold() == "specials":
        return 0
    match = _SEASON.fullmatch(name)
    if match:
        return parse_cn_number(match[1] or match[2])
    if template:
        prefix, suffix, _ = _template_parts(template)
        match = re.fullmatch(re.escape(prefix) + r"(\d{1,4})" + re.escape(suffix), name, re.I)
        if match:
            return int(match[1])
    return None


def explicit_season(*filenames: str) -> int | None:
    for name in filenames:
        if match := _EXPLICIT_SE.search(name or ""):
            return int(match[1])
    for name in filenames:
        match = _EXPLICIT.search(name or "")
        if match:
            return parse_cn_number(match[1] or match[2])
    return None


def resolve_season_number(
    target: str, origin: str, seasons: list[Any] | None = None, *,
    share_title: str = "", parent_dir: str = "", savepath: str = "",
    target_season: Any = None, only_after_season: Any = None,
) -> int:
    number = explicit_season(target, origin)
    if number is None:
        number = explicit_season(share_title, parent_dir, savepath)
    if number is not None:
        return number
    for hint in (target_season, only_after_season):
        value = str(hint).strip()
        if re.fullmatch(r"\d{1,4}", value) and int(value) > 0:
            return int(value)
    regular = set()
    for row in seasons or ():
        value = str(row.get("season_number") if isinstance(row, dict) else "").strip()
        if re.fullmatch(r"\d{1,4}", value) and int(value) > 0:
            regular.add(int(value))
    return next(iter(regular)) if len(regular) == 1 else 1


def season_quality_key(filename: str, season: int | None) -> str | None:
    if season is None or explicit_season(filename) is not None:
        return None
    from app.services.drama_quality_policy import derive_episode_key

    key = derive_episode_key(filename, media_type="tv")
    return re.sub(r"^S\d+(?=E\d)", f"S{season:02d}", key)


def auto_season_enabled(data: dict[str, Any]) -> bool:
    return data.get("auto_season_subdir") is True and str(data.get("tmdb_media_type") or "").strip().lower() != "movie"


def existing_season_name(number: int, preferred: str, existing_dirs: Iterable[str], template: str) -> str:
    alias = None
    for name in existing_dirs:
        if name == preferred:
            return name
        if not alias and not _ILLEGAL.search(name) and season_dir_number(name, template) == number:
            alias = name
    return alias or preferred


def resolve_season_subdir(
    task_data: dict[str, Any], target: str, origin: str, *,
    dest_relative_path: str = "", existing_dirs: Iterable[str] = (),
    share_title: str = "", parent_dir: str = "",
) -> str:
    if not auto_season_enabled(task_data):
        return ""
    template = task_data.get("season_folder_template") or ""
    if any(season_dir_number(path, template) is not None for path in (task_data.get("savepath"), dest_relative_path)):
        return ""
    extra = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
    number = resolve_season_number(
        target, origin, task_data.get("tmdb_tv_seasons") or task_data.get("tmdb_tv_seasons_full"),
        share_title=share_title or task_data.get("_share_title") or task_data.get("share_title") or "",
        parent_dir=parent_dir or dest_relative_path or task_data.get("parent_dir") or "",
        savepath=task_data.get("savepath") or "",
        target_season=extra.get("target_season", task_data.get("target_season")),
        only_after_season=extra.get("only_after_season", task_data.get("only_after_season")),
    )
    prefix, suffix, width = _template_parts(template)
    rendered = f"{prefix}{number:0{width}d}{suffix}"
    return existing_season_name(number, rendered, existing_dirs, template)
