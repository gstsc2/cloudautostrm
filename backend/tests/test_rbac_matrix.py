"""T1: RBAC 权限矩阵 12 例回归测试（匿名 401 / 只读角色 200+403 / 操作员 200+403 / 管理员 200）。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.router import api_router
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.core.permissions import TASK_READ, TASK_WRITE, USER_READ, USER_WRITE
from app.core.security import create_access_token, hash_password
from app.db.base import Base
from app.db.session import get_db
import app.models  # noqa: F401
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User


@pytest.fixture(scope="module")
def rbac_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with Session() as db:
        for code, desc in PERMISSIONS_SEED:
            db.add(Permission(code=code, name=desc, description=desc))
        db.flush()
        perms = {p.code: p for p in db.query(Permission).all()}

        def _make_user(username: str, role_name: str, perm_codes: list[str]) -> str:
            role = db.query(Role).filter(Role.name == role_name).first()
            if role is None:
                role = Role(name=role_name, description=role_name)
                for code in perm_codes:
                    p = perms.get(code)
                    if p is not None:
                        role.permissions.append(p)
                db.add(role)
                db.flush()
            user = User(
                username=username,
                email=f"{username}@example.test",
                hashed_password=hash_password("StrongPass123!"),
                is_active=True,
            )
            user.roles.append(role)
            db.add(user)
            db.commit()
            return create_access_token(subject=str(user.id), permissions=list(perm_codes))

        tokens = {
            "anon": None,
            "viewer": _make_user("rbac_viewer", "rbac_viewer_role", [TASK_READ]),
            "operator": _make_user("rbac_operator", "rbac_operator_role", [TASK_READ, TASK_WRITE]),
            "admin": _make_user("rbac_admin", "admin", [TASK_READ, TASK_WRITE, USER_READ, USER_WRITE]),
        }

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(Exception, http_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        with Session() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as client:
        yield client, tokens
    engine.dispose()


# 12 例动作矩阵：(role_key, method, path, json_body, expected_status)
RBAC_CASES: list[tuple[str, str, str, dict | None, int]] = [
    ("anon", "GET", "/api/tasks", None, 401),
    ("anon", "GET", "/api/operation-logs", None, 401),
    ("anon", "POST", "/api/operation-logs/ack", {}, 401),
    ("anon", "GET", "/api/users", None, 401),
    ("viewer", "GET", "/api/tasks", None, 200),
    ("viewer", "GET", "/api/operation-logs", None, 200),
    ("viewer", "POST", "/api/operation-logs/ack", {}, 403),
    ("viewer", "DELETE", "/api/operation-logs/purge", None, 403),
    ("viewer", "GET", "/api/users", None, 403),
    ("operator", "POST", "/api/operation-logs/ack", {}, 200),
    ("operator", "GET", "/api/users", None, 403),
    ("admin", "GET", "/api/users", None, 200),
]


assert len(RBAC_CASES) == 12


@pytest.mark.parametrize(
    ("role_key", "method", "path", "body", "expected_status"),
    RBAC_CASES,
    ids=[f"rbac_{i + 1:02d}_{r}_{m}" for i, (r, m, _p, _b, _s) in enumerate(RBAC_CASES)],
)
def test_rbac_matrix_12_cases(rbac_env, role_key: str, method: str, path: str, body: dict | None, expected_status: int):
    client, tokens = rbac_env
    headers = {}
    tok = tokens[role_key]
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    resp = client.request(method, path, json=body, headers=headers)
    assert resp.status_code == expected_status, (
        f"role={role_key} {method} {path} got {resp.status_code} ({resp.text[:200]}), expected {expected_status}"
    )
