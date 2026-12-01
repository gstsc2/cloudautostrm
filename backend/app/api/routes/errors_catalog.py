"""T14: 错误目录公开只读接口 `GET /api/errors/catalog`。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.core.error_catalog import export_catalog

router = APIRouter()


@router.get("/catalog")
def get_error_catalog() -> dict[str, Any]:
    """返回全站错误码人话文案、建议动作与可重试标记，供前端错误提示组件加载。"""
    return export_catalog()
