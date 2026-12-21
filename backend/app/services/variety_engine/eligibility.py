"""Eligibility is independent of naming mode, directory labels and variant words."""
from __future__ import annotations

import re

_SHOW = re.compile(r"^(?:国内|国产)?综艺(?:$|[\s._:：-]|第)")


def eligibility(name: str, *, media_type: str, profile: str, bound_profile: str,
                period: int | None, work_key: str, encoded_date: bool, day: int | None) -> tuple[bool, bool]:
    """Return (eligible, conflicting identity). A generic TMDB tv type includes shows."""
    profiles = {p for p in (profile, bound_profile) if p and p != "unknown"}
    if media_type in ("movie", "anime"):
        profiles.add(media_type)
    explicit = "variety" in profiles
    if profiles - {"variety"}:
        return False, len(profiles) > 1 or (media_type == "tv" and "movie" in profiles)
    # A title such as 综艺.第3期 supplies its own work context. The encoded
    # date + 第N期 combination is also distinct from a normal SxxExx.
    paired = period is not None and bool(work_key or encoded_date)
    labelled = bool(_SHOW.match(name)) and (period is not None or day is not None or "先导" in name)
    return explicit or paired or labelled, False
