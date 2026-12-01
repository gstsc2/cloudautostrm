"""T5: 一键全量自检服务包（只读体检 + 4 组检查 + 180s 总超时 + Markdown 报告）。"""

from app.services.selfcheck.runner import (
    get_selfcheck_job,
    list_selfcheck_jobs,
    render_selfcheck_markdown,
    start_selfcheck_job,
)

__all__ = [
    "get_selfcheck_job",
    "list_selfcheck_jobs",
    "render_selfcheck_markdown",
    "start_selfcheck_job",
]
