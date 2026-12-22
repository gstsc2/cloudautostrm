"""Shared preview decisions and immutable identities. No database or adapter access."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any, Literal

from app.schemas.task_browse import SharePreviewBatchItemOut
from app.services.drama_share_expiry import classify_share_failure
from app.services.resource_share_identity import normalize_share_identity

PREVIEW_SCHEMA_VERSION = "b7.1"
RECOGNITION_VERSION = "primary-slots.1"

ZERO_VIDEO_MESSAGE = "该分享链接内未检测到任何视频文件，已拦截避免创建空追剧任务"
ZERO_VIDEO_EXEC_MESSAGE = "该分享链接内未检测到任何视频文件"


def is_confirmed_zero_video_preview(preview: Any) -> bool:
    """Strictly distinguish a completed 0-video share scan from transient/incomplete/auth errors."""
    if preview is None:
        return False
    return bool(
        getattr(preview, "ok", False)
        and getattr(preview, "preview_complete", False)
        and getattr(preview, "preview_state", None) == "content_defect"
        and getattr(preview, "failure_kind", None) == "no_main_video"
        and (getattr(preview, "video_count", None) or 0) == 0
    )


def is_preview_usable_for_binding(preview: Any) -> bool:
    """Eligibility only. Consumers must still verify identity, role and write permissions."""
    return bool(
        getattr(preview, "ok", False)
        and getattr(preview, "preview_complete", False)
        and getattr(preview, "preview_state", None) == "complete"
        and (getattr(preview, "video_count", None) or 0) > 0
    )


def preview_link_status(preview: Any) -> Literal["ok", "invalid", "unknown"]:
    if is_preview_usable_for_binding(preview):
        return "ok"
    if (getattr(preview, "preview_state", None) == "confirmed_invalid"
            and preview.preview_complete and not preview.ok):
        return "invalid"
    return "unknown"


def scan_outcome(count: int, reasons: list[str], slots: set[tuple[int, int]]) -> dict[str, Any]:
    complete = not reasons
    return dict(
        preview_complete=complete,
        preview_state="incomplete" if reasons else "complete" if count else "content_defect",
        failure_kind=reasons[0] if reasons else None if count else "no_main_video",
        incomplete_reasons=reasons,
        latest_episode_pair=max(slots, default=None) if complete else None,
    )


def failed_preview(url: str, drive_type: str | None, message: str, *,
                   confirmed: bool = False, kind: str | None = None) -> SharePreviewBatchItemOut:
    failure = classify_share_failure(message)
    invalid = confirmed and failure.is_confirmed_share_invalid
    category = kind or failure.category
    if not invalid and category == "share_invalid":
        category = "unknown_transient"
        message = "分享预览不完整，请稍后重试"
    return SharePreviewBatchItemOut(
        shareurl=url, drive_type=drive_type, ok=False, message=message,
        preview_complete=invalid, preview_state="confirmed_invalid" if invalid else "unavailable",
        failure_kind=category, incomplete_reasons=[] if invalid else [category],
    )


def preview_from_probe(url: str, drive_type: str, probe: tuple) -> SharePreviewBatchItemOut:
    ok, error, account, parent, latest, stats = probe
    if not ok:
        return failed_preview(url, drive_type, error or "没有可用账号",
                              confirmed=stats.get("preview_complete") is True, kind=stats.get("failure_kind"))
    fields = dict(stats)
    fields.update(fields.pop("share_metadata", None) or {})
    complete = fields.get("preview_complete") is True
    reasons = list(fields.get("incomplete_reasons") or [])
    if not complete and not reasons:
        reasons.append("incomplete")
    fields.update(scan_outcome(int(fields.get("video_count") or 0), reasons, set(fields.get("episode_pairs", ()))))
    message = fields.pop("message", None)
    if (
        fields.get("preview_complete") is True
        and fields.get("preview_state") == "content_defect"
        and fields.get("failure_kind") == "no_main_video"
        and int(fields.get("video_count") or 0) == 0
        and not str(message or "").strip()
    ):
        message = ZERO_VIDEO_MESSAGE
    return SharePreviewBatchItemOut(
        shareurl=url, drive_type=drive_type, ok=True, message=message, suggested_account_name=account,
        pdir_fid=parent, resolved_pdir_fid=parent, latest_video=latest, **fields,
    )


def digest(value: Any) -> str:
    return sha256(json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class AccountScope:
    effective_account_scope: str
    credential_epoch: tuple[int, ...]
    role_config_digest: str


@dataclass(frozen=True, slots=True)
class PreviewKey:
    drive_type: str
    share_identity: str
    sub_dir: str
    pwd_digest: str
    requested_account_scope: str | None
    accounts: AccountScope
    schema_version: str
    recognition_version: str

    @property
    def request_key(self) -> str:
        return "preview:" + sha256(repr(self).encode()).hexdigest()


def preview_cache_key(shareurl: str, account_name: str | None = None, *, drive_type: str | None = None,
                      scope: AccountScope | None = None) -> PreviewKey:
    # Include the original URL in the digest for adapter-specific parameters that the
    # normalizer may not understand. Never send a passcode or raw URL to single-flight.
    identity = normalize_share_identity(shareurl)
    drive, code, subdir, pwd = identity or ("", "", "", "")
    requested = str(account_name or "").strip() or None
    return PreviewKey(
        drive_type or drive, digest((code, shareurl)), subdir, digest(pwd), requested,
        scope or AccountScope(digest(requested), (), digest(None)),
        PREVIEW_SCHEMA_VERSION, RECOGNITION_VERSION,
    )


@dataclass(frozen=True, slots=True)
class PreviewCandidate:
    request_id: str
    deadline: float | None
    key: PreviewKey
    item: SharePreviewBatchItemOut

    def __getitem__(self, index):
        # Older direct probe callers unpack (item, cache_changed, invalid_changed).
        # A probe has no commit privileges.
        return (self.item, False, False)[index]
