"""Separate explicit periods, calendar tokens and collection progress hints."""
from __future__ import annotations

from dataclasses import dataclass
import re

from app.services.media_parser import parse_cn_number
from app.services.media_parser._video_markers import RE_FULL_DATE, RE_VARIETY_PERIOD

from .calendar import valid_date

_RANGE = re.compile(r"(?:更新至|更新到|更至|全)\s*第?\s*(?:EP?)?(\d{1,8})\s*[期集话]?", re.I)
_DATE = re.compile(r"(?<!\d)((?:19|20)\d{6})(?!\d)")
_SHORT = re.compile(r"(?<![a-zA-Z0-9第])(\d{1,2})[.月-](\d{2})日?(?![0-9a-zA-Z期集])"
                    r"|(?<![a-zA-Z0-9第])(\d{4})(?![0-9a-zA-Z期集])")


@dataclass(frozen=True, slots=True)
class Period:
    number: int | None = None
    raw: str = ""
    day: int | None = None
    range_hint: int | None = None
    problem: str = ""


def extract_period(name: str, *, allow_short: bool) -> Period:
    if hint := _RANGE.search(name):
        return Period(range_hint=int(hint[1]))
    periods = {m[0]: parse_cn_number(m[1]) for m in RE_VARIETY_PERIOD.finditer(name)}
    raw, number = next(iter(periods.items()), ("", None))
    days = {int(m[1]) for m in _DATE.finditer(name)}
    days.update(int(m[1]) * 10000 + int(m[2]) * 100 + int(m[3])
                for m in RE_FULL_DATE.finditer(name))
    if len(set(periods.values())) > 1 or len(days) > 1:
        return Period(problem="period_conflict")
    if days:
        day = days.pop()
        if not valid_date(day):
            return Period(number, raw, problem="invalid_date")
        return Period(number, raw or str(day), day)
    if allow_short and number is None:
        for match in _SHORT.finditer(name):
            value = int(match[3]) if match[3] else int(match[1]) * 100 + int(match[2])
            if valid_date(value):
                return Period(raw=match[0], day=value)
    return Period(number, raw)
