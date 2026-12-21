"""Conservative role and version evidence, shared by regular and variety files."""
from __future__ import annotations

import re
from typing import Literal

from app.services.media_parser.video_channel import (
    _EN_VARIANT_CANON, _RE_EN_VARIANT_AFTER_SE, _RE_EXTRA_CN, _RE_EXTRA_EN_BRACKET,
    _RE_EXTRA_EN_TRAILING_SOFT, _RE_SPECIAL_TAG_NUM,
)
from app.services.monitor_organize.episode_seq import (
    DEFAULT_VARIETY_EXTRA_KEYWORDS, SHARED_VARIETY_VERSION_TAGS,
)

ContentRole = Literal["main", "extra", "special", "trailer", "sample", "preview", "unknown"]
_PART = re.compile(r"(?:^|(?<=[期集话版\d])|[\s._:：(\[【-])([上中下])"
                   r"(?=篇|半|部|集|期|4[Kk]|[\s._:：)\]】(-]|$)")
_TAGS = sorted(set(SHARED_VARIETY_VERSION_TAGS + DEFAULT_VARIETY_EXTRA_KEYWORDS), key=lambda t: (-len(t), t))
_EDITION = re.compile("|".join(map(re.escape, _TAGS)))
_SAMPLE = re.compile(r"样片|(?<![a-z])sample(?![a-z])", re.I)
_TRAILER = re.compile(r"预告|片花|(?<![a-z])(?:trailer|teaser|pv)(?![a-z])", re.I)
_PREVIEW = re.compile(r"试看|预览|(?<![a-z])(?:preview|promo|cm)(?![a-z])", re.I)
_SPECIAL = re.compile(r"先导片?|特别篇|特典|(?<![a-z])(?:ova|oad|sp)(?![a-z])", re.I)
_EXTRA = re.compile(r"幕后(?:制作|花絮|采访)|直拍|精编|花字版|(?<=\d)[. _-](?:plus|extras?|bonus)(?![a-z])", re.I)


def variants(name: str, folders: tuple[str, ...]) -> tuple[ContentRole, str, str]:
    parts = {m[1] for m in _PART.finditer(name)}
    editions = {m[0] for m in _EDITION.finditer(name)}
    if tag := _RE_EN_VARIANT_AFTER_SE.search(name):
        editions.add(_EN_VARIANT_CANON[tag[1].lower().replace("-", "")])
    if len(parts) > 1 or len(editions) > 1:
        return "unknown", "", ""
    part = next(iter(parts), "")
    edition = next(iter(editions), "")
    text = ".".join((name, *folders))
    for pattern, label in ((_SAMPLE, "sample"), (_TRAILER, "trailer"), (_PREVIEW, "preview"),
                           (_SPECIAL, "special"), (_EXTRA, "extra")):
        if pattern.search(text):
            return label, part, edition
    if _RE_SPECIAL_TAG_NUM.search(text) and "番外" not in text:
        return "special", part, edition
    if (any(word in text for word in DEFAULT_VARIETY_EXTRA_KEYWORDS)
            or any(p.search(text) for p in (_RE_EXTRA_CN, _RE_EXTRA_EN_BRACKET, _RE_EXTRA_EN_TRAILING_SOFT))
            or edition in ("Extra", "Plus", "Pure", "Vlog", "Warm-Up", "Gathering")):
        return "extra", part, edition
    return "main", part, edition
