"""Scrub the entire probe notification, including user-supplied account labels."""
from app.core.net_safety import scrub_sensitive_text


def build_probe_notice(account, aid, before, enabled):
    status = getattr(account, "runtime_status", None)
    active = bool(getattr(account, "enabled", True))
    if not ((enabled and not active) or (before == "active" and status in {"inactive", "error", "frozen"})):
        return ""
    lines = [
        "网盘账号状态异常",
        "触发: 自动探测",
        f"账号: {getattr(account, 'name', '')} (id={aid})",
        f"类型: {getattr(account, 'drive_type', '')}",
        f"状态: {before or '-'} -> {status or '-'}",
        f"启用: {enabled} -> {active}",
    ]
    if getattr(account, "last_error", ""):
        lines.append(f"错误: {account.last_error}")
    return scrub_sensitive_text("\n".join(lines))
