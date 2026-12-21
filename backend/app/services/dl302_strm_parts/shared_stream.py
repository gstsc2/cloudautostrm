"""Apply the same global source order to a full stream and a partial stream."""

from dataclasses import replace

from app.services.dl302_strm_parts.ownership import Ownership, account_rank, source_rank


def shared_plans(plans, accounts, mode, config):
    """Visit preferred sources across accounts first, without buffering media rows."""
    from app.services import dl302_strm as strm

    order = {a.id: account_rank(a) for a in accounts}
    groups = ([], [])
    for plan in sorted(plans, key=lambda plan: order[plan.account_id]):
        if not plan.sources or (mode == "independent" and not plan.drive_route):
            groups[0].append(plan)
            continue
        sources = ([], [])
        for src in plan.sources:
            sources[source_rank(config, src.allowed_exts == strm._CAS_EXTS)].append(src)
        for bucket, subset in zip(groups, sources):
            if subset:
                bucket.append(replace(plan, sources=subset))
    return groups[0] + groups[1]


def merged_stats(breakdown, empty):
    """Report a single account even if both source classes were scanned."""
    stats = {}
    empty_ids = {id(item) for item in empty}
    all_empty = {item["account_id"] for item in empty}
    for item in breakdown:
        aid = item["account_id"]
        if id(item) not in empty_ids:
            all_empty.discard(aid)
        if aid not in stats:
            stats[aid] = item
            continue
        combined = stats[aid]
        for field in ("cached_items", "generated"):
            combined[field] += item[field]
        if combined["cached_items"]:
            combined["warning"] = None
        elif id(item) not in empty_ids:
            combined["warning"] = item["warning"]
    return list(stats.values()), [v for k, v in stats.items() if k in all_empty]


def partial_owner(db, config, accounts, mode):
    """A changed account alone cannot establish the winner of a shared path."""
    return Ownership(db, dict(config, strm_mode=mode), accounts[0]) if accounts else None
