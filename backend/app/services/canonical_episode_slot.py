"""Frozen v1 logical slot and physical replica identities (docs/wave2b-episode-slot-v1.md)."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import re


def _encode(*items) -> str:
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def _hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _text(value, default=""):
    return str(value or "").strip().casefold() or default


def work_key(task) -> str:
    if not getattr(task, "tmdb_id", None):
        if not getattr(task, "task_uid", None):
            raise ValueError("Missing task identity")
        return f"task:{task.task_uid}"
    return "tmdb:" + _encode(
        _text(getattr(task, "tmdb_media_type", None), "tv"), int(task.tmdb_id),
        _text(getattr(task, "episode_order_mode", None), "aired"),
        str(getattr(task, "tmdb_episode_group_id", "") or "").strip(),
    )


def anchored(account_id, fid) -> bool:
    token = str(fid or "").strip()
    return bool(account_id and account_id > 0 and 0 < len(token) <= 128
                and token.casefold() not in {"0", ".", "..", "null", "none", "root"}
                and not re.search(r"[/\\]|%2[fF]|%5[cC]|^(?:path:|file:|unanchored:)", token, re.I))


def replica_hash(account_id, fid, full_path="", source_ref=None) -> str:
    token = str(fid or "").strip()
    if anchored(account_id, token):
        return _hash(_encode(account_id, token))
    return _hash("unanchored:" + _encode(account_id, token, full_path or "", source_ref))


@dataclass(frozen=True, slots=True)
class CanonicalEpisodeSlot:
    work_key: str
    media_type: str
    season: int
    ordinal_kind: str
    ordinal_start: int | str
    ordinal_end: int | str
    part: str = ""
    edition: str = ""
    content_variant: str = "main"
    hdr_bucket: str = "sdr"

    @classmethod
    def from_entry(cls, task, row):
        from app.services.drama_progress_index import canonical_content_variant

        period = row.get("period_raw")
        start = period or row["episode"]
        end = period or row.get("episode_end") or start
        return cls(work_key(task), _text(getattr(task, "tmdb_media_type", None), "tv"),
                   row["season"], "period" if period else "ep", start, end,
                   _text(row.get("part")), _text(row.get("edition")),
                   canonical_content_variant(row.get("content_variant") or row.get("version")).casefold(),
                   _text(row.get("hdr_bucket"), "sdr"))

    def storage_fields(self, source_kind):
        """Bound only the SQL projection. The hash always uses the complete canonical values."""
        from app.models.drama_episode_slot_v2 import DramaEpisodeProgressIndexV2

        columns = DramaEpisodeProgressIndexV2.__table__.c
        values = dict(work_key=self.work_key, edition=self.edition, part=self.part,
                      content_variant=self.content_variant, hdr_bucket=self.hdr_bucket,
                      period_raw=self.ordinal_start if self.ordinal_kind == "period" else None,
                      source_kind=str(source_kind or "").strip() or "transfer")
        return {k: v[:columns[k].type.length] if v is not None else None for k, v in values.items()}

    @property
    def slot_hash(self) -> str:
        return _hash(_encode(1, self.work_key, self.media_type, self.season, self.ordinal_kind,
                             self.ordinal_start, self.ordinal_end, self.part, self.edition,
                             self.content_variant, self.hdr_bucket))


def episode_numbers(row):
    if not row.episode:
        return range(0)
    end = row.episode_end or row.episode
    return range(row.episode, end + 1) if 0 <= end - row.episode <= 200 else range(0)


def whole_row(row):
    from app.services.task_savepath_snapshot import is_whole_episode

    path = getattr(row, "full_path", None) or ""
    from app.services.drama_variety import excluded
    return (not getattr(row, "part", None) and not excluded("", path.split("/")[:-1]) and
            all(is_whole_episode(name) for name in (path.rsplit("/", 1)[-1], getattr(row, "edition", "")) if name))


def verified_pairs(rows):
    return {(r.season, ep) for r in rows if r.verification_state == "verified"
            and whole_row(r) and r.season > 0 and r.content_variant == "main" and anchored(r.account_id, r.fid)
            for ep in episode_numbers(r)}


def slot_counts(rows):
    return {
        "physical_files": len({r.replica_hash for r in rows if anchored(r.account_id, r.fid)}),
        "logical_versions": len({r.slot_hash for r in rows}),
        "verified_coverage": len(verified_pairs(rows)),
    }
