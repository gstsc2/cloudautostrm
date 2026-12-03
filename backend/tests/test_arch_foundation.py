"""Batch A 架构底座与边界门禁单元测试。

覆盖：
- A1: session_scope(bind=..., writer_module=...) 与 session_from_db(db) 的事务隔离与写锁追踪；
- A2: BaseCloudDriveAdapter._request_with_retry() 的限流/抖动/业务码重试，及 4 个网盘适配器委托校验；
- A3: sync_executor_dl302 与 sync_execution_recovery 零顶层 import grpc，惰性错误检测不加载 grpc；
- A4: scripts/check_architecture_bounds.py 的 4 条架构边界规则正反例校验。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import types
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy import Column, Integer, String, create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.runtime import session_scope
from app.db.session import session_from_db
from app.extensions.adapters.aliyun_adapter import AliyunAdapter
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
from app.extensions.adapters.quark_adapter import QuarkAdapter
from app.extensions.adapters.uc_adapter import UCAdapter
from app.extensions.adapters.xunlei_adapter import XunleiAdapter
from app.services import task_heartbeat
from app.thirdparty import dl302_grpc_client

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts import check_architecture_bounds as arch_bounds  # noqa: E402


# ---------------------------------------------------------------------------
# A1: session_scope & session_from_db
# ---------------------------------------------------------------------------

def _make_memory_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)"))
    return engine


def test_a1_session_scope_bind_isolation_and_rollback():
    engine_a = _make_memory_engine()
    engine_b = _make_memory_engine()

    # 1. 写入 engine_b 不污染 engine_a，且 auto_commit=True 自动提交
    with session_scope(bind=engine_b) as sess:
        sess.execute(text("INSERT INTO kv (k, v) VALUES ('alpha', '1')"))

    with engine_b.connect() as conn:
        assert conn.execute(text("SELECT v FROM kv WHERE k = 'alpha'")).scalar() == "1"
    with engine_a.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM kv")).scalar() == 0

    # 2. 抛出异常时自动回滚，不留脏数据
    with pytest.raises(RuntimeError, match="boom"):
        with session_scope(bind=engine_b) as sess:
            sess.execute(text("INSERT INTO kv (k, v) VALUES ('beta', '2')"))
            raise RuntimeError("boom")

    with engine_b.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM kv WHERE k = 'beta'")).scalar() == 0

    # 3. auto_commit=False 不自动提交
    with session_scope(bind=engine_b, auto_commit=False) as sess:
        sess.execute(text("INSERT INTO kv (k, v) VALUES ('gamma', '3')"))

    with engine_b.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM kv WHERE k = 'gamma'")).scalar() == 0


def test_a1_session_from_db_and_writer_tracking(tmp_path: Path):
    db_file = tmp_path / "isolation.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)"))
    LocalSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    try:
        with LocalSession() as outer_db:
            # 读操作不拿写锁，开启外层事务，再通过 session_from_db 打开同 bind 独立连接提交
            assert outer_db.execute(text("SELECT COUNT(*) FROM kv")).scalar() == 0

            observed_holder = None
            with session_from_db(outer_db, writer_module="arch_test", writer_action="kv_write") as inner:
                observed_holder = task_heartbeat.snapshot_writer_holder()
                inner.execute(text("INSERT INTO kv (k, v) VALUES ('inner_committed', '9')"))

            assert observed_holder is not None
            assert observed_holder["module"] == "arch_test"
            assert observed_holder["action"] == "kv_write"
            # 退出后写锁持有者已清理
            assert task_heartbeat.snapshot_writer_holder() is None

            # 外层事务回滚不影响内层已提交的短会话
            outer_db.rollback()

        with engine.connect() as conn:
            rows = dict(conn.execute(text("SELECT k, v FROM kv")).fetchall())
        assert rows == {"inner_committed": "9"}
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# A2: BaseCloudDriveAdapter._request_with_retry + 4 适配器委托
# ---------------------------------------------------------------------------

class _DummyAdapter(BaseCloudDriveAdapter):
    def __init__(self):
        super().__init__(config={}, no_login=True)
        self.throttle_calls = 0

    def _throttle_request(self) -> None:
        self.throttle_calls += 1

    def init(self) -> bool:
        return True

    def extract_url(self, url: str):
        return None, None

    def get_stoken(self, pwd_id: str, passcode: str = ""):
        return False, ""

    def get_detail(self, pwd_id: str, stoken: str, pdir_fid: str = "0"):
        return False, []

    def get_fids(self, file_paths):
        return []

    def ls_dir(self, pdir_fid: str, **kwargs):
        return False, []

    def mkdir(self, dir_path: str):
        return False, ""

    def save_file(self, **kwargs):
        return False, ""

    def query_task(self, task_id: str):
        return False, {}

    def rename(self, fid: str, new_name: str):
        return False, ""

    def delete(self, fids):
        return False, ""


def _fake_response(status_code: int, payload: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload or {}
    resp.text = json.dumps(payload or {})
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    return resp


def test_a2_request_with_retry_throttle_jitter_and_business_retry():
    adapter = _DummyAdapter()
    seq = [
        _fake_response(429, {"code": "RateLimited"}),
        _fake_response(200, {"code": "TooManyRequests"}),
        _fake_response(200, {"code": "OK", "data": 42}),
    ]
    mock_sess = MagicMock()
    mock_sess.request.side_effect = seq

    sleep_calls: list[float] = []
    with patch("app.extensions.adapters.base_adapter.time.sleep", side_effect=sleep_calls.append):
        with patch("app.extensions.adapters.base_adapter.random.uniform", return_value=1.25):
            resp = adapter._request_with_retry(
                "POST",
                "https://api.example.com/v1/items?secret=1",
                session=mock_sess,
                attempts=4,
                backoff=(0.2, 0.4, 0.8),
                retry_on=(429, 503),
                jitter=(0.6, 1.4),
                throttle=True,
                should_retry_response=lambda r: r.status_code == 200 and r.json().get("code") == "TooManyRequests",
                raise_on_retry_exhausted=False,
            )

    assert resp.status_code == 200
    assert resp.json()["data"] == 42
    assert adapter.throttle_calls == 3
    assert len(sleep_calls) == 2
    assert sleep_calls == [pytest.approx(1.25), pytest.approx(2.5)]


def test_a2_request_with_retry_exhausted_modes_and_network_error():
    adapter = _DummyAdapter()
    mock_sess = MagicMock()
    mock_sess.request.side_effect = [
        _fake_response(503),
        _fake_response(503),
    ]
    with patch("app.extensions.adapters.base_adapter.time.sleep"):
        # raise_on_retry_exhausted=False 返回最后一次响应
        resp = adapter._request_with_retry(
            "GET",
            "https://api.example.com/list",
            session=mock_sess,
            attempts=2,
            backoff=(0.01,),
            retry_on=(503,),
            raise_on_retry_exhausted=False,
        )
        assert resp.status_code == 503

    # raise_on_retry_exhausted=True 调用 resp.raise_for_status() 抛出 HTTPError
    mock_sess.request.side_effect = [_fake_response(503), _fake_response(503)]
    with patch("app.extensions.adapters.base_adapter.time.sleep"):
        with pytest.raises(requests.HTTPError, match="HTTP 503"):
            adapter._request_with_retry(
                "GET",
                "https://api.example.com/list",
                session=mock_sess,
                attempts=2,
                backoff=(0.01,),
                retry_on=(503,),
                raise_on_retry_exhausted=True,
            )

    # RequestException 重试耗尽后原样上抛（不静默吞错）
    mock_sess.request.side_effect = requests.exceptions.ConnectionError("net down")
    with patch("app.extensions.adapters.base_adapter.time.sleep"):
        with pytest.raises(requests.exceptions.ConnectionError, match="net down"):
            adapter._request_with_retry(
                "GET",
                "https://api.example.com/list",
                session=mock_sess,
                attempts=2,
                backoff=(0.01,),
            )


def test_a2_four_adapters_delegate_to_request_with_retry():
    expected_resp = _fake_response(200, {"status": 200, "code": 0, "data": {}})

    # 1. AliyunAdapter
    ali = AliyunAdapter(account_name="ali_test", config={})
    with patch.object(ali, "_request_with_retry", return_value=expected_resp) as spy:
        out = ali._request("POST", "/adrive/v1.0/file/list", body={}, ignore_auth=True)
        assert out is expected_resp
        assert spy.call_count == 1
        assert spy.call_args.kwargs.get("throttle") is True

    # 2. QuarkAdapter
    quark = QuarkAdapter(account_name="quark_test", config={"cookie": "k=v"})
    with patch.object(quark, "_request_with_retry", return_value=expected_resp) as spy:
        out = quark._send_request("GET", "https://drive-pc.quark.cn/1/clouddrive/file/sort")
        assert out is expected_resp
        assert spy.call_count == 1
        assert spy.call_args.kwargs.get("throttle") is True

    # 3. UCAdapter
    uc = UCAdapter(account_name="uc_test", config={"cookie": "k=v"})
    with patch.object(uc, "_request_with_retry", return_value=expected_resp) as spy:
        out = uc._send_request("GET", "https://pc-api.uc.cn/1/clouddrive/file/sort")
        assert out is expected_resp
        assert spy.call_count == 1
        assert spy.call_args.kwargs.get("throttle") is True

    # 4. XunleiAdapter
    xl = XunleiAdapter(account_name="xl_test", config={})
    with patch.object(xl, "_ensure_tokens_valid", return_value=True):
        with patch.object(xl, "_request_with_retry", return_value=expected_resp) as spy:
            out = xl._request("GET", "https://api-pan.xunlei.com/drive/v1/files")
            assert out == expected_resp.json()
            assert spy.call_count == 1
            assert spy.call_args.kwargs.get("throttle") is True


# ---------------------------------------------------------------------------
# A3: 惰性 gRPC 隔离（零顶层 import grpc）
# ---------------------------------------------------------------------------

def test_a3_no_eager_grpc_import_in_fresh_subprocess():
    code = (
        "import sys; "
        "import app.extensions.runtime.sync_executor_dl302 as m1; "
        "import app.services.sync_execution_recovery as m2; "
        "from app.thirdparty import dl302_grpc_client as m3; "
        "assert 'grpc' not in sys.modules, 'grpc should not be imported eagerly'; "
        "assert m3.is_grpc_error(RuntimeError('x')) is False; "
        "assert m3.is_transient_grpc_error(RuntimeError('x')) is False; "
        "assert m1.is_transient_grpc_error(RuntimeError('x')) is False; "
        "assert m2._is_transient_rpc_error(RuntimeError('x')) is False; "
        "assert 'grpc' not in sys.modules, 'helper checks must not import grpc'; "
        "print('LAZY_GRPC_OK')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(BACKEND_DIR)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "LAZY_GRPC_OK" in proc.stdout


def test_a3_lazy_grpc_error_detection_with_fake_grpc_module():
    class _FakeStatusCode:
        UNAVAILABLE = "UNAVAILABLE"
        DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
        RESOURCE_EXHAUSTED = "RESOURCE_EXHAUSTED"
        ABORTED = "ABORTED"
        INVALID_ARGUMENT = "INVALID_ARGUMENT"

    class _FakeRpcError(Exception):
        def __init__(self, code_val: str):
            super().__init__(code_val)
            self._code_val = code_val

        def code(self):
            return self._code_val

    fake_grpc = types.SimpleNamespace(RpcError=_FakeRpcError, StatusCode=_FakeStatusCode)
    with patch.dict(sys.modules, {"grpc": fake_grpc}):
        assert dl302_grpc_client.is_grpc_error(_FakeRpcError(_FakeStatusCode.UNAVAILABLE)) is True
        assert dl302_grpc_client.is_grpc_error(ValueError("not rpc")) is False
        assert dl302_grpc_client.is_transient_grpc_error(_FakeRpcError(_FakeStatusCode.UNAVAILABLE)) is True
        assert dl302_grpc_client.is_transient_grpc_error(_FakeRpcError(_FakeStatusCode.DEADLINE_EXCEEDED)) is True
        assert dl302_grpc_client.is_transient_grpc_error(_FakeRpcError(_FakeStatusCode.INVALID_ARGUMENT)) is False


# ---------------------------------------------------------------------------
# A4: 架构边界棘轮门禁 scripts/check_architecture_bounds.py
# ---------------------------------------------------------------------------

def _write_py(root: Path, rel: str, content: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_a4_architecture_bounds_positive_and_negative(tmp_path: Path):
    app_root = tmp_path / "app"
    baseline_path = tmp_path / "architecture_baseline.json"

    # 1. 干净基线：允许函数内惰性 import grpc 与 thirdparty/dl302_grpc_client.py 顶层 import grpc
    _write_py(app_root, "thirdparty/dl302_grpc_client.py", "import grpc\n")
    _write_py(app_root, "services/clean.py", "def f():\n    import grpc\n    return grpc\n")
    _write_py(app_root, "api/routes/clean.py", "def route():\n    return {'ok': True}\n")

    assert arch_bounds.write_baseline(app_root, baseline_path) == 0
    rc, errs, totals = arch_bounds.check_against_baseline(app_root, baseline_path)
    assert rc == 0
    assert errs == []
    assert totals == {
        "NO_SERVICE_IMPORT_API": 0,
        "NO_ROUTE_RAW_THREAD": 0,
        "NO_ROUTE_RAW_SESSION": 0,
    }

    # 2. 违规：services 导入 app.api.*
    _write_py(app_root, "services/bad_dep.py", "from app.api.routes.tasks import list_tasks\n")
    rc, errs, _ = arch_bounds.check_against_baseline(app_root, baseline_path)
    assert rc == 1
    assert any("NO_SERVICE_IMPORT_API" in e and "services/bad_dep.py" in e for e in errs)

    # 3. 违规：api/routes 裸起线程与裸 SessionLocal
    _write_py(
        app_root,
        "api/routes/bad_route.py",
        (
            "import threading\n"
            "from app.db.session import SessionLocal\n"
            "def handler():\n"
            "    db = SessionLocal()\n"
            "    t = threading.Thread(target=lambda: None)\n"
            "    return db, t\n"
        ),
    )
    rc, errs, _ = arch_bounds.check_against_baseline(app_root, baseline_path)
    assert rc == 1
    assert any("NO_ROUTE_RAW_SESSION" in e and "api/routes/bad_route.py" in e for e in errs)
    assert any("NO_ROUTE_RAW_THREAD" in e and "api/routes/bad_route.py" in e for e in errs)

    # 4. 棘轮基线写回后，存量放行但再次新增立刻报错
    assert arch_bounds.write_baseline(app_root, baseline_path) == 0
    rc, errs, _ = arch_bounds.check_against_baseline(app_root, baseline_path)
    assert rc == 0

    _write_py(
        app_root,
        "api/routes/bad_route.py",
        (
            "import threading\n"
            "from app.db.session import SessionLocal\n"
            "def handler():\n"
            "    db1 = SessionLocal()\n"
            "    db2 = SessionLocal()\n"
            "    t = threading.Thread(target=lambda: None)\n"
            "    return db1, db2, t\n"
        ),
    )
    rc, errs, _ = arch_bounds.check_against_baseline(app_root, baseline_path)
    assert rc == 1
    assert any("NO_ROUTE_RAW_SESSION" in e and "当前 2 > 基线 1" in e for e in errs)

    # 5. 硬红线 NO_EAGER_GRPC_IMPORT 不可写入基线，顶层 if 内也必须抓出
    _write_py(app_root, "extensions/runtime/bad_grpc.py", "if True:\n    import grpc\n")
    assert arch_bounds.write_baseline(app_root, baseline_path) == 1
    rc, errs, _ = arch_bounds.check_against_baseline(app_root, baseline_path)
    assert rc == 1
    assert any("NO_EAGER_GRPC_IMPORT" in e and "extensions/runtime/bad_grpc.py" in e for e in errs)


# ---------------------------------------------------------------------------
# 审计回归：Major-1 / Minor-3 / Info-1
# ---------------------------------------------------------------------------

def test_audit_minor3_fast_fail_on_deterministic_request_error_and_non_idempotent_500():
    adapter = _DummyAdapter()
    mock_sess = MagicMock()
    mock_sess.request.side_effect = requests.exceptions.InvalidURL("bad url")
    with patch("app.extensions.adapters.base_adapter.time.sleep") as mock_sleep:
        with pytest.raises(requests.exceptions.InvalidURL):
            adapter._request_with_retry(
                "GET",
                "http://bad",
                session=mock_sess,
                attempts=3,
                backoff=(0.1, 0.2),
            )
    # 确定性配置错误不得徒劳重试
    assert mock_sess.request.call_count == 1
    assert mock_sleep.call_count == 0

    # UC / Xunlei 非幂等写请求不重试 HTTP 500，GET 允许重试 500
    expected_resp = _fake_response(200, {"status": 200, "code": 0, "data": {}})
    uc = UCAdapter(account_name="uc_m3", config={"cookie": "k=v"})
    with patch.object(uc, "_request_with_retry", return_value=expected_resp) as spy:
        uc._send_request("POST", "https://pc-api.uc.cn/1/clouddrive/file/rename", json={})
        assert 500 not in spy.call_args.kwargs["retry_on"]
        uc._send_request("GET", "https://pc-api.uc.cn/1/clouddrive/file/sort")
        assert 500 in spy.call_args.kwargs["retry_on"]

    xl = XunleiAdapter(account_name="xl_m3", config={})
    with patch.object(xl, "_ensure_tokens_valid", return_value=True):
        with patch.object(xl, "_request_with_retry", return_value=expected_resp) as spy:
            xl._request("POST", "https://api-pan.xunlei.com/drive/v1/files", body={})
            assert 500 not in spy.call_args.kwargs["retry_on"]
            xl._request("GET", "https://api-pan.xunlei.com/drive/v1/files")
            assert 500 in spy.call_args.kwargs["retry_on"]


def test_audit_info1_architecture_bounds_detects_aliased_imports(tmp_path: Path):
    app_root = tmp_path / "app"
    baseline_path = tmp_path / "architecture_baseline.json"
    _write_py(app_root, "api/routes/ok.py", "def ok():\n    return 1\n")
    assert arch_bounds.write_baseline(app_root, baseline_path) == 0

    _write_py(
        app_root,
        "api/routes/aliased.py",
        (
            "import threading as th\n"
            "import concurrent.futures as cf\n"
            "from app.db.session import SessionLocal as SL\n"
            "def bad():\n"
            "    s = SL()\n"
            "    t = th.Thread(target=lambda: None)\n"
            "    pool = cf.ThreadPoolExecutor(max_workers=2)\n"
            "    return s, t, pool\n"
        ),
    )
    rc, errs, totals = arch_bounds.check_against_baseline(app_root, baseline_path)
    assert rc == 1
    assert totals["NO_ROUTE_RAW_SESSION"] == 1
    assert totals["NO_ROUTE_RAW_THREAD"] == 2
    assert any("NO_ROUTE_RAW_SESSION" in e for e in errs)
    assert any("NO_ROUTE_RAW_THREAD" in e for e in errs)


def test_audit_major1_workflow_step_commit_inside_heavy_write_slot(tmp_path: Path):
    """验证 workflows/engine.py 的 step_db.commit() 在 heavy_write_slot 写锁内部执行。"""
    import ast
    engine_path = BACKEND_DIR / "app" / "services" / "workflows" / "engine.py"
    tree = ast.parse(engine_path.read_text(encoding="utf-8"))
    found_nested = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_run_step_worker":
            for inner in ast.walk(node):
                if isinstance(inner, ast.With):
                    outer_src = ast.unparse(inner.items[0].context_expr)
                    if "heavy_write_slot" in outer_src:
                        for child in inner.body:
                            if isinstance(child, ast.With) and "session_scope" in ast.unparse(child.items[0].context_expr):
                                found_nested = True
    assert found_nested, "workflows/engine.py _run_step_worker 必须在 heavy_write_slot 内包裹 session_scope"
