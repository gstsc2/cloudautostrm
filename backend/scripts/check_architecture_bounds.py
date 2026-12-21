"""Batch A4: 后端分层与架构边界静态棘轮门禁。

主要规则：
1. NO_SERVICE_IMPORT_API（棘轮基线，Batch C 目标清零至 0）：
   app/services/** 与 app/extensions/** 严禁新增 import app.api.*（含函数内导入）。
2. NO_ROUTE_RAW_THREAD（棘轮基线）：
   app/api/routes/** 严禁新增 threading.Thread(...) 或 ThreadPoolExecutor(...)。
3. NO_ROUTE_RAW_SESSION（棘轮基线）：
   app/api/routes/** 严禁新增裸 SessionLocal(...)。
4. NO_EAGER_GRPC_IMPORT（硬红线，上限 0）：
   全仓 app/** 严禁在模块顶层（含顶层 if/try）import grpc。
5. GATE-1：禁止第三方模拟数据、Task 未映射写入、业务裸线程与新增直接构造 Task。

用法：
- python scripts/check_architecture_bounds.py                  # 按默认基线校验
- python scripts/check_architecture_bounds.py --update-baseline # 生成/向下锁死棘轮基线
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import re
import sys
from time import perf_counter
from collections import defaultdict
from typing import Iterable


DEFAULT_APP_ROOT = pathlib.Path(__file__).resolve().parent.parent / "app"
DEFAULT_BASELINE_PATH = pathlib.Path(__file__).resolve().parent / "architecture_baseline.json"

HARD_ZERO_RULES = (
    "NO_EAGER_GRPC_IMPORT",
    "NO_CORE_IMPORT_SERVICE",
    "NO_SHELL_IMPORT_CORE",
    "NO_CYTHON_UNSAFE_ASYNC_HANDLER",
    "NO_THIRDPARTY_MOCK_DATA",
    "NO_TASK_DYNAMIC_ATTRIBUTE",
    "NO_RAW_THREAD",
    "NO_DIRECT_TASK",
)
RATCHET_RULES = ("NO_SERVICE_IMPORT_API", "NO_ROUTE_RAW_THREAD", "NO_ROUTE_RAW_SESSION")
DEFAULT_CORE_MANIFEST_PATH = pathlib.Path(__file__).resolve().parents[2] / "core" / "core_manifest.json"

# Existing non-factory constructors: offline submission and transient run-once payload.
TASK_CONSTRUCTOR_BASELINE = {
    ("services/drama_magnet_fallback.py", "try_submit_drama_magnet_fallback"): 1,
    ("services/task_stream_runner.py", "_materialize_payload_task"): 1,
}
MANAGED_DAEMONS = {
    "services/telegram_user_monitor.py": "tg-user-monitor",
    "services/lsdir_engine/life_115_daemon.py": "cloud115-life-realtime",
    "services/playback_replica/lifecycle.py": "playback-replica-maint",
}
_TASK_MODEL = re.compile(r"\bTask\b")
_TASK_WRITE = re.compile(r"\btask\.\w+\s*=(?!=)")
_TASK_HINTS = ("create_task(", "get_task(", "ensure_drama_task_for_media(")
_RUNTIME_TASK_FIELDS = {
    "extensions/runtime/task_executor_parts/drama_links_runner.py": {
        "_runtime_invalid_links", "_runtime_link_total", "_runtime_link_ok_count",
    },
    "extensions/runtime/task_executor_parts/task_body_runner.py": {
        "_runtime_tree", "_runtime_task_data", "_runtime_adapter", "_runtime_has_new_files",
    },
}

CORE_PROTECTED_MODULES = frozenset(
    {
        "dl2_redirect",
        "dl2_redirect_parts",
        "dl2_playback_probe",
        "native_cas",
        "cas_rapid_upload",
        "edge_gateway",
        "playback_replica",
        "pro_engine",
        "uds_control_service",
    }
)

_CORE_IMPORT_ALLOWED_FILES = frozenset(
    {
        # 核心路由（<50L 纯 Python 薄转发壳）
        "api/routes/dl2.py",
        "api/routes/dl2_edge.py",
        "api/routes/dl2_probe.py",
        "api/routes/uds_control.py",
        # 核心服务自身
        "services/dl2_redirect.py",
        "services/dl2_playback_probe.py",
        "services/native_cas.py",
        "services/cas_rapid_upload.py",
        "services/edge_gateway.py",
        "services/edge_gateway_handlers.py",
        "services/uds_control_service.py",
        # 显式桥接与启动装配
        "services/core_client.py",
        "services/pro_engine_bridge.py",
        "services/playback_sync.py",
        "main.py",
    }
)


def _is_grpc_allowed_path(rel_posix: str) -> bool:
    _ = rel_posix
    return False


def _is_shell_import_core_allowed(rel_posix: str) -> bool:
    return (
        rel_posix in _CORE_IMPORT_ALLOWED_FILES
        or rel_posix.startswith("services/dl2_redirect_parts/")
        or rel_posix.startswith("services/native_cas/")
        or rel_posix.startswith("services/edge_gateway/")
        or rel_posix.startswith("services/playback_replica/")
        or rel_posix.startswith("services/pro_engine/")
    )


def _imports_protected_core(node: ast.AST, *, rel_posix: str) -> bool:
    if isinstance(node, ast.Import):
        for alias in node.names:
            name = str(alias.name or "")
            if name.startswith("app.services."):
                seg = name.split(".", 3)[2]
                if seg in CORE_PROTECTED_MODULES:
                    return True
    elif isinstance(node, ast.ImportFrom):
        mod = str(node.module or "")
        level = int(getattr(node, "level", 0) or 0)
        if level == 0:
            if mod == "app.services":
                for alias in node.names:
                    if str(alias.name or "") in CORE_PROTECTED_MODULES:
                        return True
            elif mod.startswith("app.services."):
                seg = mod.split(".", 3)[2]
                if seg in CORE_PROTECTED_MODULES:
                    return True
        elif rel_posix.startswith("services/"):
            # 防范 services/** 内通过相对导入绕过 NO_SHELL_IMPORT_CORE
            parts = rel_posix.split("/")
            # e.g. services/foo.py (depth 1 -> level 1 is services/), services/sub/bar.py (level 2 is services/)
            dir_depth = len(parts) - 1  # number of directory components including 'services'
            if level == dir_depth:
                if not mod:
                    for alias in node.names:
                        if str(alias.name or "") in CORE_PROTECTED_MODULES:
                            return True
                elif mod.split(".", 1)[0] in CORE_PROTECTED_MODULES:
                    return True
    return False


def _iter_module_level_stmts(stmts: list[ast.stmt]) -> Iterable[ast.stmt]:
    """遍历模块顶层语句（穿透顶层 if/try/with，不进入函数与类定义体内）。"""
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, ast.If):
            yield from _iter_module_level_stmts(stmt.body)
            yield from _iter_module_level_stmts(stmt.orelse)
        elif isinstance(stmt, ast.Try):
            yield from _iter_module_level_stmts(stmt.body)
            for handler in stmt.handlers:
                yield from _iter_module_level_stmts(handler.body)
            yield from _iter_module_level_stmts(stmt.orelse)
            yield from _iter_module_level_stmts(stmt.finalbody)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            yield from _iter_module_level_stmts(stmt.body)


def _imports_target(node: ast.AST, prefix: str) -> bool:
    if isinstance(node, ast.Import):
        for alias in node.names:
            name = str(alias.name or "")
            if name == prefix or name.startswith(prefix + "."):
                return True
    elif isinstance(node, ast.ImportFrom):
        mod = str(node.module or "")
        if mod == prefix or mod.startswith(prefix + "."):
            return True
    return False


def _call_name(node: ast.Call) -> tuple[str | None, str | None]:
    """返回 (attr_or_name, parent_name) 以便精确匹配 Thread / ThreadPoolExecutor / SessionLocal。"""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id, None
    if isinstance(func, ast.Attribute):
        parent = func.value.id if isinstance(func.value, ast.Name) else None
        return func.attr, parent
    return None, None


def _task_fields(root: pathlib.Path) -> set[str]:
    """Read the ORM declarations without importing the app or initializing settings."""
    path = root / "models/task.py"
    if not path.is_file():
        path = DEFAULT_APP_ROOT / "models/task.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    model = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Task")
    fields = set()
    for stmt in model.body:
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or not isinstance(stmt.value, ast.Call):
            continue
        if _call_name(stmt.value)[0] in {"mapped_column", "Column", "relationship"}:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            fields.update(t.id for t in targets if isinstance(t, ast.Name))
    return fields


def _may_use_task(source: str) -> bool:
    return (
        ("Task" in source and _TASK_MODEL.search(source) is not None)
        or any(hint in source for hint in _TASK_HINTS)
        or ("task." in source and _TASK_WRITE.search(source) is not None)
    )


def _needs_task_check(nodes: list[ast.AST], imports: list[ast.AST], fields: set[str]) -> bool:
    """Only resolve variable scopes in files with a constructor or a possible unmapped write."""
    names = {"Task"}
    for node in imports:
        if isinstance(node, ast.ImportFrom):
            names.update(a.asname for a in node.names if a.name == "Task" and a.asname)
    for node in nodes:
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr not in fields:
            if not isinstance(node.value, ast.Name) or node.value.id != "self":
                return True
        if isinstance(node, ast.Call):
            name, parent = _call_name(node)
            if name in names and parent != "asyncio":
                return True
            if name == "setattr" and len(node.args) >= 3 and isinstance(node.args[1], ast.Constant):
                return True
    return False


class _TaskGate(ast.NodeVisitor):
    def __init__(self, rel: str, fields: set[str], findings: list[dict[str, object]]):
        self.rel, self.fields, self.findings = rel, fields, findings
        self.models = {"Task"}
        self.instances: set[str] = {"task"}
        self.function = ""
        self.remaining = TASK_CONSTRUCTOR_BASELINE.copy()

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module in {"app.models.task", "app.models", "models.task", "task"}:
            self.models.update(a.asname or a.name for a in node.names if a.name == "Task")

    def _typed(self, hint: ast.expr | None) -> bool:
        if hint is None:
            return False
        if isinstance(hint, ast.Constant):
            return hint.value in self.models
        return any(
            (isinstance(n, ast.Name) and n.id in self.models) or (isinstance(n, ast.Attribute) and n.attr == "Task")
            for n in ast.walk(hint)
        )

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        outer = self.function, self.instances
        self.function, self.instances = node.name, self.instances.copy()
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if self._typed(arg.annotation) or (arg.arg == "task" and arg.annotation is None):
                self.instances.add(arg.arg)
            else:
                self.instances.discard(arg.arg)
        self.generic_visit(node)
        self.function, self.instances = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def _is_task(self, value: ast.expr | None) -> bool:
        if isinstance(value, ast.Name):
            return value.id in self.instances
        if not isinstance(value, ast.Call):
            return False
        name, parent = _call_name(value)
        if parent == "asyncio":
            return False
        if name in self.models or name in {"create_task", "get_task"}:
            return True
        if name == "get" and value.args and self._typed(value.args[0]):
            return True
        if name in {"first", "one", "one_or_none", "scalar_one_or_none", "scalar", "scalars"}:
            return any(isinstance(n, ast.Call) and _call_name(n)[0] in {"select", "query"}
                       and n.args and self._typed(n.args[0]) for n in ast.walk(value))
        return False

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Name):
                if self._is_task(node.value):
                    self.instances.add(target.id)
                else:
                    self.instances.discard(target.id)
            if isinstance(target, (ast.Tuple, ast.List)) and target.elts and isinstance(target.elts[0], ast.Name):
                if isinstance(node.value, ast.Call) and _call_name(node.value)[0] == "ensure_drama_task_for_media":
                    self.instances.add(target.elts[0].id)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            if self._typed(node.annotation) or self._is_task(node.value):
                self.instances.add(node.target.id)
            else:
                self.instances.discard(node.target.id)
        self.generic_visit(node)

    def _check_write(self, node: ast.expr, owner: ast.expr, field: str) -> None:
        if field not in self.fields and self._is_task(owner):
            self.findings.append({"rule": "NO_TASK_DYNAMIC_ATTRIBUTE", "file": self.rel,
                                  "line": node.lineno, "detail": f"unmapped Task.{field}"})

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Store):
            self._check_write(node, node.value, node.attr)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name, parent = _call_name(node)
        if name in self.models and parent != "asyncio" and self.rel != "services/tasks.py":
            key = (self.rel, self.function)
            if self.remaining.get(key, 0):
                self.remaining[key] -= 1
            else:
                self.findings.append({"rule": "NO_DIRECT_TASK", "file": self.rel,
                                      "line": node.lineno, "detail": "use services.tasks.create_task"})
        if name == "setattr" and len(node.args) >= 3 and isinstance(node.args[1], ast.Constant):
            field = node.args[1].value
            if isinstance(field, str) and field not in _RUNTIME_TASK_FIELDS.get(self.rel, ()):
                self._check_write(node, node.args[0], field)
        self.generic_visit(node)


def _managed_daemon(rel: str, node: ast.Call) -> bool:
    if rel not in MANAGED_DAEMONS:
        return False
    options = {kw.arg: kw.value.value for kw in node.keywords if isinstance(kw.value, ast.Constant)}
    return options.get("daemon") is True and options.get("name") == MANAGED_DAEMONS[rel]


def _mock_data_keys(tree: ast.AST) -> Iterable[ast.AST]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            yield from (key for key in node.keys if isinstance(key, ast.Constant) and key.value == "is_mock_data")
        elif isinstance(node, ast.keyword) and node.arg == "is_mock_data":
            yield node
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            if isinstance(node.slice, ast.Constant) and node.slice.value == "is_mock_data":
                yield node


def load_cython_compiled_app_relpaths(manifest_path: pathlib.Path | None = None) -> set[str]:
    """读取 core/core_manifest.json 中 18 个后端编译模块（相对 app/ 的 POSIX 路径）。"""
    path = manifest_path or DEFAULT_CORE_MANIFEST_PATH
    if not path.exists():
        return set()
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for key in ("compile_service_modules", "compile_route_modules"):
        for item in raw.get(key) or []:
            text = str(item or "").replace("\\", "/").strip()
            if text.startswith("app/"):
                out.add(text[4:])
            elif text:
                out.add(text)
    return out


def scan_cython_unsafe_async_handlers(tree: ast.AST, rel: str) -> list[dict[str, object]]:
    """v2.61.3 (PB-17): 拦截 Cython .so 编译模块内把本地 async def 裸传给 Depends / Route / WebSocketRoute。"""
    findings: list[dict[str, object]] = []
    local_async_fns: set[str] = {
        node.name for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name
    }
    if not local_async_fns:
        return findings

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name, _parent = _call_name(node)
        if name == "Depends":
            target_arg: ast.AST | None = node.args[0] if node.args else None
            if target_arg is None:
                for kw in node.keywords:
                    if kw.arg == "dependency":
                        target_arg = kw.value
                        break
            if isinstance(target_arg, ast.Name) and target_arg.id in local_async_fns:
                findings.append(
                    {
                        "rule": "NO_CYTHON_UNSAFE_ASYNC_HANDLER",
                        "file": rel,
                        "line": int(getattr(node, "lineno", 1)),
                        "detail": f"Depends({target_arg.id}) passes local async def in Cython-compiled module",
                    }
                )
        elif name in ("Route", "WebSocketRoute"):
            endpoint_arg: ast.AST | None = node.args[1] if len(node.args) >= 2 else None
            if endpoint_arg is None:
                for kw in node.keywords:
                    if kw.arg == "endpoint":
                        endpoint_arg = kw.value
                        break
            if isinstance(endpoint_arg, ast.Name) and endpoint_arg.id in local_async_fns:
                findings.append(
                    {
                        "rule": "NO_CYTHON_UNSAFE_ASYNC_HANDLER",
                        "file": rel,
                        "line": int(getattr(node, "lineno", 1)),
                        "detail": f"{name}(..., {endpoint_arg.id}) passes bare local async def in Cython-compiled module",
                    }
                )
    return findings


def _check_threads_and_sessions(
    rel: str, imports: list[ast.AST], nodes: list[ast.AST], findings: list[dict[str, object]],
) -> None:
    is_route = rel.startswith("api/routes/")
    # 记录从 threading/concurrent.futures/app.db.session 导入的模块与局部别名
    thread_names: set[str] = {"Thread", "ThreadPoolExecutor"}
    threading_mod_aliases: set[str] = {"threading"}
    futures_mod_aliases: set[str] = {"futures"}
    session_local_names: set[str] = {"SessionLocal"}
    for node in imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = str(alias.name or "")
                if mod == "threading":
                    threading_mod_aliases.add(alias.asname or "threading")
                elif mod == "concurrent.futures":
                    if alias.asname:
                        futures_mod_aliases.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            mod = str(node.module or "")
            if mod == "threading":
                for alias in node.names:
                    if alias.name == "Thread":
                        thread_names.add(alias.asname or alias.name)
            elif mod == "concurrent.futures":
                for alias in node.names:
                    if alias.name == "ThreadPoolExecutor":
                        thread_names.add(alias.asname or alias.name)
            elif mod == "concurrent":
                for alias in node.names:
                    if alias.name == "futures":
                        futures_mod_aliases.add(alias.asname or alias.name)
            elif mod in {"app.db.session", "app.db.runtime"}:
                for alias in node.names:
                    if alias.name == "SessionLocal":
                        session_local_names.add(alias.asname or alias.name)

    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        name, parent = _call_name(node)
        if is_route and (name == "SessionLocal" or (parent is None and name in session_local_names)):
            findings.append(
                {
                    "rule": "NO_ROUTE_RAW_SESSION",
                    "file": rel,
                    "line": int(getattr(node, "lineno", 1)),
                    "detail": f"{parent + '.' if parent else ''}{name}(...)",
                }
            )
        elif (
            (name == "Thread" and (parent in threading_mod_aliases or (parent is None and "Thread" in thread_names)))
            or (name == "ThreadPoolExecutor" and (parent is None or parent in futures_mod_aliases))
            or (parent is None and name in thread_names)
        ):
            if _managed_daemon(rel, node):
                continue
            findings.append(
                {
                    "rule": "NO_ROUTE_RAW_THREAD" if is_route else "NO_RAW_THREAD",
                    "file": rel,
                    "line": int(getattr(node, "lineno", 1)),
                    "detail": f"{parent + '.' if parent else ''}{name}(...)",
                }
            )


def scan_architecture_bounds(
    root: pathlib.Path,
    *,
    compiled_relpaths: set[str] | None = None,
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    root_resolved = root.resolve()
    files: Iterable[pathlib.Path] = [root_resolved] if root_resolved.is_file() else sorted(root_resolved.rglob("*.py"))
    eff_compiled = compiled_relpaths if compiled_relpaths is not None else load_cython_compiled_app_relpaths()
    start = perf_counter()
    task_fields = _task_fields(root_resolved)
    gate_time = perf_counter() - start

    for path in files:
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except Exception as exc:
            findings.append(
                {
                    "rule": "PARSE_ERROR",
                    "file": path.name if root_resolved.is_file() else path.relative_to(root_resolved).as_posix(),
                    "line": 1,
                    "detail": str(exc),
                }
            )
            continue

        rel = path.name if root_resolved.is_file() else path.relative_to(root_resolved).as_posix()

        start = perf_counter()
        if rel.startswith("thirdparty/") and "is_mock_data" in source:
            for key in _mock_data_keys(tree):
                findings.append({"rule": "NO_THIRDPARTY_MOCK_DATA", "file": rel,
                                 "line": key.lineno, "detail": "is_mock_data"})
        scan_tasks = _may_use_task(source)
        gate_time += perf_counter() - start

        # Reuse the layer checks' traversal for constructor and assignment candidates.
        import_types = (ast.Import, ast.ImportFrom)
        is_route = rel.startswith("api/routes/")
        check_threads = is_route or rel == "services/task_stream_runner.py" or rel in MANAGED_DAEMONS
        if scan_tasks or check_threads:
            interesting = {ast.Import, ast.ImportFrom, ast.Call, ast.Attribute}
            nodes = [node for node in ast.walk(tree) if type(node) in interesting]
            start = perf_counter()
            imports = [n for n in nodes if isinstance(n, import_types)]
            if scan_tasks and _needs_task_check(nodes, imports, task_fields):
                _TaskGate(rel, task_fields, findings).visit(tree)
            if scan_tasks:
                gate_time += perf_counter() - start
        else:
            imports = [node for node in ast.walk(tree) if isinstance(node, import_types)]
        # Rule 1: NO_SERVICE_IMPORT_API (services/** & extensions/**)
        if rel.startswith(("services/", "extensions/")):
            for node in imports:
                if _imports_target(node, "app.api"):
                    findings.append(
                        {
                            "rule": "NO_SERVICE_IMPORT_API",
                            "file": rel,
                            "line": int(getattr(node, "lineno", 1)),
                            "detail": ast.unparse(node) if hasattr(ast, "unparse") else "import app.api",
                        }
                    )

        # Rule 2 & 3: NO_ROUTE_RAW_THREAD & NO_ROUTE_RAW_SESSION (api/routes/**)
        if check_threads:
            start = perf_counter()
            _check_threads_and_sessions(rel, imports, nodes, findings)
            if not is_route:
                gate_time += perf_counter() - start

        # Rule 4: NO_EAGER_GRPC_IMPORT (module top-level anywhere except allowlist)
        if not _is_grpc_allowed_path(rel):
            for stmt in _iter_module_level_stmts(list(tree.body)):
                if isinstance(stmt, (ast.Import, ast.ImportFrom)) and _imports_target(stmt, "grpc"):
                    findings.append(
                        {
                            "rule": "NO_EAGER_GRPC_IMPORT",
                            "file": rel,
                            "line": int(getattr(stmt, "lineno", 1)),
                            "detail": ast.unparse(stmt) if hasattr(ast, "unparse") else "import grpc",
                        }
                    )

        # Rule 5: NO_CORE_IMPORT_SERVICE (core/**, hard zero)
        if rel.startswith("core/"):
            for node in imports:
                if _imports_target(node, "app.services"):
                    findings.append(
                        {
                            "rule": "NO_CORE_IMPORT_SERVICE",
                            "file": rel,
                            "line": int(getattr(node, "lineno", 1)),
                            "detail": ast.unparse(node) if hasattr(ast, "unparse") else "import app.services",
                        }
                    )

        # Rule 6: NO_SHELL_IMPORT_CORE (v2.61.0 Batch A3, hard zero outside core/bridge allowlist)
        if not _is_shell_import_core_allowed(rel):
            for node in imports:
                if _imports_protected_core(node, rel_posix=rel):
                    findings.append(
                        {
                            "rule": "NO_SHELL_IMPORT_CORE",
                            "file": rel,
                            "line": int(getattr(node, "lineno", 1)),
                            "detail": ast.unparse(node) if hasattr(ast, "unparse") else "import protected core module",
                        }
                    )

        # Rule 7: NO_CYTHON_UNSAFE_ASYNC_HANDLER (v2.61.3 PB-17, hard zero in Cython-compiled modules)
        if rel in eff_compiled:
            findings.extend(scan_cython_unsafe_async_handlers(tree, rel))

    if __name__ == "__main__":
        print(f"GATE-1 checks excluding shared AST parsing and traversal: {gate_time:.3f}s")
    findings.sort(key=lambda item: (str(item["rule"]), str(item["file"]), int(item["line"])))
    return findings


def _summarize_ratchet_counts(findings: list[dict[str, object]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {rule: {} for rule in RATCHET_RULES}
    tmp: dict[str, dict[str, int]] = {rule: defaultdict(int) for rule in RATCHET_RULES}
    for item in findings:
        rule = str(item["rule"])
        if rule in tmp:
            tmp[rule][str(item["file"])] += 1
    for rule in RATCHET_RULES:
        out[rule] = {k: tmp[rule][k] for k in sorted(tmp[rule])}
    return out


def check_against_baseline(
    root: pathlib.Path,
    baseline_path: pathlib.Path,
) -> tuple[int, list[str], dict[str, int]]:
    findings = scan_architecture_bounds(root)
    errors: list[str] = []

    # 1. Hard-zero rules & parse errors cannot be baselined
    for item in findings:
        rule = str(item["rule"])
        if rule in HARD_ZERO_RULES or rule == "PARSE_ERROR":
            errors.append(f"[{rule}] {item['file']}:{item['line']} ({item['detail']})")

    # 2. Ratchet rules compared per-file against baseline
    if not baseline_path.exists():
        errors.append(f"[ARCH_BASELINE_MISSING] {baseline_path}")
        return 1, errors, {}

    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    base_rules: dict[str, dict[str, int]] = raw.get("rules") or {}
    cur_counts = _summarize_ratchet_counts(findings)
    totals: dict[str, int] = {}

    for rule in RATCHET_RULES:
        base_map = {str(k): int(v) for k, v in (base_rules.get(rule) or {}).items()}
        cur_map = cur_counts.get(rule) or {}
        totals[rule] = sum(cur_map.values())
        for rel_file, count in sorted(cur_map.items()):
            allowed = base_map.get(rel_file, 0)
            if count > allowed:
                lines = [
                    str(it["line"])
                    for it in findings
                    if str(it["rule"]) == rule and str(it["file"]) == rel_file
                ]
                errors.append(
                    f"[{rule}] {rel_file} 新增违规：当前 {count} > 基线 {allowed}（行号：{', '.join(lines)}）"
                )

    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        return 1, errors, totals

    print(
        "ARCHITECTURE_BOUNDS_OK "
        "(GATE-1: thirdparty_mock=0, task_dynamic_attribute=0, raw_thread=0, new_direct_task=0) "
        f"(eager_grpc=0, core_import_service=0, shell_import_core=0, cython_unsafe_async=0, "
        f"service_import_api={totals.get('NO_SERVICE_IMPORT_API', 0)}, "
        f"route_raw_thread={totals.get('NO_ROUTE_RAW_THREAD', 0)}, "
        f"route_raw_session={totals.get('NO_ROUTE_RAW_SESSION', 0)})"
    )
    return 0, [], totals


def write_baseline(root: pathlib.Path, baseline_path: pathlib.Path) -> int:
    findings = scan_architecture_bounds(root)
    hard_violations = [
        item for item in findings if str(item["rule"]) in HARD_ZERO_RULES or str(item["rule"]) == "PARSE_ERROR"
    ]
    if hard_violations:
        for item in hard_violations:
            print(f"[{item['rule']}] {item['file']}:{item['line']} ({item['detail']})", file=sys.stderr)
        print("无法更新基线：存在硬红线违规（必须先清零）。", file=sys.stderr)
        return 1

    rules_summary = _summarize_ratchet_counts(findings)
    payload = {
        "schema": 1,
        "rules": rules_summary,
        "totals": {rule: sum(rules_summary[rule].values()) for rule in RATCHET_RULES},
    }
    baseline_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"ARCHITECTURE_BASELINE_UPDATED path={baseline_path} totals={payload['totals']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Batch A4 backend architecture bounds ratchet gate")
    parser.add_argument("root", nargs="?", default=str(DEFAULT_APP_ROOT), help="Directory or file to scan")
    parser.add_argument(
        "--baseline",
        default=str(DEFAULT_BASELINE_PATH),
        help="Path to architecture_baseline.json",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="Regenerate architecture_baseline.json (hard-zero rules must still be 0)",
    )
    args = parser.parse_args(argv)

    root = pathlib.Path(args.root)
    baseline_path = pathlib.Path(args.baseline)
    if args.update_baseline:
        return write_baseline(root, baseline_path)
    code, _errors, _totals = check_against_baseline(root, baseline_path)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
