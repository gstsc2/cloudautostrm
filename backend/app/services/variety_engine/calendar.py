"""A caller-supplied, work and order scoped calendar. Dates never imply ordinals."""
from __future__ import annotations

from dataclasses import dataclass
from calendar import monthrange


def valid_date(token: int) -> bool:
    year, mmdd = divmod(token, 10000)
    month, day = divmod(mmdd, 100)
    return ((not year or 1900 <= year <= 2099) and 1 <= month <= 12 and
            1 <= day <= monthrange(year or 2000, month)[1])


def _ordinal(value) -> int:
    if type(value) is int or (type(value) is str and value.isdecimal()):
        return int(value)
    raise ValueError("Invalid calendar number")


@dataclass(frozen=True, slots=True)
class Airing:
    season: int
    episode: int
    air_date: int | None = None  # YYYYMMDD

    def __post_init__(self):
        if (type(self.season) is not int or self.season < 0 or
                type(self.episode) is not int or self.episode <= 0 or
                (self.air_date is not None and type(self.air_date) is not int)):
            raise ValueError("Invalid airing coordinate")


@dataclass(frozen=True, slots=True)
class Calendar:
    """Already verified binding, scoped to the supplied work and episode order."""

    work_key: str
    episodes: tuple[Airing, ...] = ()
    content_profile: str = ""
    order_mode: str = "aired"
    episode_group_id: str = ""
    season_counts: tuple[tuple[int, int], ...] = ()

    def __post_init__(self):
        # Validate once, when the owner builds the snapshot. Producers may
        # then share it across samples without copying or scanning episodes.
        if any(type(value) is not str for value in (
            self.work_key, self.content_profile, self.order_mode, self.episode_group_id
        )):
            raise TypeError("Calendar binding must be plain text")
        if type(self.episodes) is not tuple or any(type(row) is not Airing for row in self.episodes):
            raise TypeError("Expected an immutable tuple of airings")
        if type(self.season_counts) is not tuple or any(
            type(pair) is not tuple or len(pair) != 2 or any(type(v) is not int or v < 0 for v in pair)
            for pair in self.season_counts
        ):
            raise TypeError("Expected immutable season counts")

    @classmethod
    def from_details(cls, work_key: str, details: dict, **binding) -> Calendar:
        """Copy the relevant fields of a preloaded TMDB seasons_full snapshot."""
        rows = []
        counts = {}
        for season in (*(details.get("seasons") or ()), *(details.get("seasons_full") or ())):
            sn = _ordinal(season["season_number"])
            if season.get("episode_count") is not None:
                counts[sn] = _ordinal(season["episode_count"])
            for ep in season.get("episodes") or ():
                if _ordinal(ep.get("season_number", sn)) != sn:
                    raise ValueError("inconsistent season")
                raw = str(ep.get("air_date") or "").replace("-", "")
                day = int(raw) if len(raw) == 8 and raw.isdecimal() else None
                number = _ordinal(ep["episode_number"])
                if number > 0:
                    rows.append(Airing(sn, number, day))
        return cls(work_key, tuple(rows), season_counts=tuple(counts.items()), **binding)

    def matches(self, work_key: str, mode: str, group: str) -> bool:
        return bool(work_key and (work_key, mode, group) ==
                    (self.work_key, self.order_mode, self.episode_group_id))

    def on_date(self, season: int, token: int) -> frozenset[int]:
        if not valid_date(token):
            return frozenset()
        return frozenset(
            row.episode for row in self.episodes
            if row.season == season and row.episode > 0 and row.air_date and
            row.air_date >= 10000000 and valid_date(row.air_date) and
            (row.air_date if token >= 10000 else row.air_date % 10000) == token
        )

    def contains(self, season: int, episode: int) -> bool:
        return any(row.season == season and row.episode == episode for row in self.episodes)
