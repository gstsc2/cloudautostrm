"""T1: 查询参数健壮性 9+ 例回归测试（防越界、SQL 注入字面量、非法排序字段与极端分页返回 500）。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.router import api_router
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.core.security import create_access_token, hash_password
from app.db.base import Base
from app.db.session import get_db
import app.models  # noqa: F401
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User


@pytest.fixture(scope="module")
def robust_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with Session() as db:
        admin_role = Role(name="admin", description="admin")
        all_codes: list[str] = []
        for code, desc in PERMISSIONS_SEED:
            p = Permission(code=code, name=desc, description=desc)
            db.add(p)
            admin_role.permissions.append(p)
            all_codes.append(code)
        db.add(admin_role)
        user = User(
            username="robust_admin",
            email="robust_admin@example.test",
            hashed_password=hash_password("StrongPass123!"),
            is_active=True,
        )
        user.roles.append(admin_role)
        db.add(user)
        db.commit()
        token = create_access_token(subject=str(user.id), permissions=all_codes)

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, http_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        with Session() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as client:
        yield client, {"Authorization": f"Bearer {token}"}
    engine.dispose()


ROBUSTNESS_CASES: list[tuple[str, dict[str, object], set[int]]] = [
    ("/api/operation-logs", {"page_size": -1}, {400, 422}),
    ("/api/operation-logs", {"page": 0}, {400, 422}),
    ("/api/operation-logs", {"page_size": 99999}, {400, 422}),
    ("/api/operation-logs", {"status": "' OR 1=1 --"}, {200, 400, 422}),
    ("/api/operation-logs", {"q": "'; DROP TABLE operation_logs; --"}, {200, 400, 422}),
    ("/api/operation-logs", {"hours": -10}, {400, 422}),
    ("/api/operation-logs", {"sort": "password"}, {200, 400, 422}),
    ("/api/tasks", {"sort": "password", "q": "' OR '1'='1"}, {200, 400, 422}),
    ("/api/audit-logs", {"limit": -5}, {200, 400, 422}),
    ("/api/operation-logs/999999999", {}, {404}),
]


@pytest.mark.parametrize(
    ("path", "params", "allowed_statuses"),
    ROBUSTNESS_CASES,
    ids=[f"robust_{i + 1:02d}" for i in range(len(ROBUSTNESS_CASES))],
)
def test_query_robustness_never_500(robust_client, path: str, params: dict[str, object], allowed_statuses: set[int]):
    client, headers = robust_client
    resp = client.get(path, params=params, headers=headers)
    assert resp.status_code != 500, f"GET {path} params={params} returned 500: {resp.text[:300]}"
    assert resp.status_code in allowed_statuses, (
        f"GET {path} params={params} got {resp.status_code}, allowed={allowed_statuses}"
    )
