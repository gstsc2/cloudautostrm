"""Read-only recognition. Inputs must already be detached from business objects."""
from __future__ import annotations

from dataclasses import replace

from app.services.variety_engine.eligibility import eligibility
from app.services.variety_engine.numbering import assign, display
from app.services.variety_engine.periods import extract_period
from app.services.variety_engine.variants import variants

from .contracts import DisplayNumber, RecognitionContext, RecognitionRequest, RecognitionResult, SlotIdentity
from .evidence import resolve
from .normalize import extract, normalize, seasons


def _parse(req: RecognitionRequest, ctx: RecognitionContext) -> RecognitionResult:
    name = normalize(req.origin_name)
    folders = tuple(normalize(folder) for folder in (req.parent_dir, req.grandparent_dir) if folder)
    numbered = (ctx.content_profile in ("tv", "anime") and ctx.bound_season is not None
                or any(len(seasons(folder)) == 1 for folder in folders))
    markers = extract(name, numbered_files=numbered)
    problems = []
    calendar = ctx.tmdb_snapshot
    if calendar and not calendar.matches(ctx.work_key, ctx.order_mode, ctx.episode_group_id):
        problems.append("calendar_scope_conflict")
        calendar = None
    bound = calendar.content_profile if calendar else ""
    period = extract_period(name, allow_short=False)
    active, conflict = eligibility(name, media_type=ctx.media_type, profile=ctx.content_profile,
                                   bound_profile=bound, period=period.number, work_key=ctx.work_key,
                                   encoded_date=markers.encoded_date is not None, day=period.day)
    if conflict:
        problems.append("profile_conflict")
    if active and not period.day and not period.problem and not period.range_hint and period.number is None:
        period = extract_period(name, allow_short=True)
    try:
        role, part, edition = variants(name, folders)
    except Exception:
        # Variant failures must never default to main or expose the filename.
        role, part, edition = "unknown", "", ""
        problems.append("variant_failure")
    if role == "unknown":
        problems.append("ambiguous_variant")
    if active:
        profile = "variety"
    elif "movie" in (ctx.media_type, ctx.content_profile, bound):
        profile = "movie"
    elif "anime" in (ctx.media_type, ctx.content_profile, bound):
        profile = "anime"
    elif (ctx.media_type == "tv" or ctx.content_profile == "tv" or bound == "tv" or markers.token
          or markers.season is not None or role == "special" or ctx.locked_episode is not None):
        profile = "tv"
    elif markers.has_year and not period.day and not period.problem and not period.range_hint:
        profile = "movie"
    else:
        profile = "unknown"
    if not active and period.number is not None:
        problems.append("unconfirmed_period")
    if role == "main" and (period.number == 0 or markers.season == 0 or markers.problem == "fractional_episode"):
        role = "special"
    coord = resolve(req, ctx, markers, period, folders, profile, role, calendar)
    problems.extend(coord.problems)
    if role == "main" and coord.season == 0:
        role = "special"
    if role == "main" and coord.start is None and profile != "movie" and not (
        active and (period.number is not None or coord.day)
    ):
        role = "unknown"
    if req.source_kind not in ("filename", "snapshot", "history", "manifest"):
        problems.append("non_file_evidence")
    if req.episode_seq is not None and req.episode_seq <= 0:
        problems.append("invalid_sequence")
    media_type = "tv" if profile in ("tv", "variety", "anime") else profile
    slot = SlotIdentity(media_type, coord.season, coord.start, coord.end, period.number if active else None,
                        coord.day, part, edition, markers.hdr, coord.level, bool(problems), period.range_hint)
    codes = (coord.source, *coord.codes, *problems)
    result = RecognitionResult(
        content_role=role, slot_identity=slot, display_number=DisplayNumber(),
        work_key=ctx.work_key or (f"task:{ctx.task_uid}" if ctx.task_uid else ""),
        content_profile=profile, content_variant=role if role == "main" else edition or role,
        raw_token=markers.token, period_raw=period.raw, mapping_source=coord.source,
        confidence=0.0 if problems else 1.0, evidence_codes=codes,
        reject_reason=problems[0] if problems else None, offset_applied=coord.applied,
        rules_version=ctx.rules_version,
    )
    return replace(result, display_number=display(req, ctx, result))


def recognize(request: RecognitionRequest, context: RecognitionContext) -> RecognitionResult:
    """Recognize one file. Allocate new sequential numbers only with a batch history."""
    return _parse(request, context)


def recognize_batch(requests: tuple[RecognitionRequest, ...],
                    context: RecognitionContext) -> tuple[RecognitionResult, ...]:
    """Pass one work's existing history and new files together, in any order."""
    return assign(requests, context, [_parse(req, context) for req in requests])
