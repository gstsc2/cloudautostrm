"""Batch A4: 后端分层与架构边界静态棘轮门禁。

4 条强制规则：
1. NO_SERVICE_IMPORT_API（棘轮基线，Batch C 目标清零至 0）：
   app/services/** 与 app/extensions/** 严禁新增 import app.api.*（含函数内导入）。
2. NO_ROUTE_RAW_THREAD（棘轮基线）：
   app/api/routes/** 严禁新增 threading.Thread(...) 或 ThreadPoolExecutor(...)。
3. NO_ROUTE_RAW_SESSION（棘轮基线）：
   app/api/routes/** 严禁新增裸 SessionLocal(...)。
4. NO_EAGER_GRPC_IMPORT（硬红线，上限 0）：
   除 app/thirdparty/dl302_grpc_client.py 与 app/thirdparty/dl302_rpc/** 外，
   严禁在模块顶层（含顶层 if/try）import grpc。

用法：
- python scripts/check_architecture_bounds.py                  # 按默认基线校验
- python scripts/check_architecture_bounds.py --update-baseline # 生成/向下锁死棘轮基线
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import sys
from collections import defaultdict
from typing import Iterable


DEFAULT_APP_ROOT = pathlib.Path(__file__).resolve().parent.parent / "app"
DEFAULT_BASELINE_PATH = pathlib.Path(__file__).resolve().parent / "architecture_baseline.json"

HARD_ZERO_RULES = ("NO_EAGER_GRPC_IMPORT", "NO_CORE_IMPORT_SERVICE", "NO_SHELL_IMPORT_CORE")
RATCHET_RULES = ("NO_SERVICE_IMPORT_API", "NO_ROUTE_RAW_THREAD", "NO_ROUTE_RAW_SESSION")

CORE_PROTECTED_MODULES = frozenset(
    {
        "dl2_redirect",
        "dl2_redirect_parts",
        "dl2_reverse_proxy",
        "dl2_stream_proxy",
        "playback_accel",
        "webdav_service",
        "dl2_playback_probe",
        "native_cas",
        "cas_rapid_upload",
    }
)

_CORE_IMPORT_ALLOWED_FILES = frozenset(
    {
        # 核心路由
        "api/routes/dl2.py",
        "api/routes/dl2_edge.py",
        "api/routes/dl2_probe.py",
        "api/routes/webdav.py",
        "api/routes/core_internal.py",
        # 核心服务自身
        "services/dl2_redirect.py",
        "services/dl2_reverse_proxy.py",
        "services/dl2_stream_proxy.py",
        "services/playback_accel.py",
        "services/webdav_service.py",
        "services/dl2_playback_probe.py",
        "services/native_cas.py",
        "services/cas_rapid_upload.py",
        "services/edge_gateway.py",
        # 显式桥接与启动装配
        "services/core_client.py",
        "services/playback_sync.py",
        "main.py",
    }
)


def _is_grpc_allowed_path(rel_posix: str) -> bool:
    return rel_posix == "thirdparty/dl302_grpc_client.py" or rel_posix.startswith("thirdparty/dl302_rpc/")


def _is_shell_import_core_allowed(rel_posix: str) -> bool:
    return rel_posix in _CORE_IMPORT_ALLOWED_FILES or rel_posix.startswith("services/dl2_redirect_parts/")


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


def scan_architecture_bounds(root: pathlib.Path) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    root_resolved = root.resolve()
    files: Iterable[pathlib.Path] = [root_resolved] if root_resolved.is_file() else sorted(root_resolved.rglob("*.py"))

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

        # Rule 1: NO_SERVICE_IMPORT_API (services/** & extensions/**)
        if rel.startswith(("services/", "extensions/")):
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)) and _imports_target(node, "app.api"):
                    findings.append(
                        {
                            "rule": "NO_SERVICE_IMPORT_API",
                            "file": rel,
                            "line": int(getattr(node, "lineno", 1)),
                            "detail": ast.unparse(node) if hasattr(ast, "unparse") else "import app.api",
                        }
                    )

        # Rule 2 & 3: NO_ROUTE_RAW_THREAD & NO_ROUTE_RAW_SESSION (api/routes/**)
        if rel.startswith("api/routes/"):
            # 记录从 threading/concurrent.futures/app.db.session 导入的模块与局部别名
            thread_names: set[str] = {"ThreadPoolExecutor"}
            threading_mod_aliases: set[str] = {"threading"}
            futures_mod_aliases: set[str] = {"futures"}
            session_local_names: set[str] = {"SessionLocal"}
            for node in ast.walk(tree):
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

            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name, parent = _call_name(node)
                if name == "SessionLocal" or (parent is None and name in session_local_names):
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
                    findings.append(
                        {
                            "rule": "NO_ROUTE_RAW_THREAD",
                            "file": rel,
                            "line": int(getattr(node, "lineno", 1)),
                            "detail": f"{parent + '.' if parent else ''}{name}(...)",
                        }
                    )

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
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)) and _imports_target(node, "app.services"):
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
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)) and _imports_protected_core(node, rel_posix=rel):
                    findings.append(
                        {
                            "rule": "NO_SHELL_IMPORT_CORE",
                            "file": rel,
                            "line": int(getattr(node, "lineno", 1)),
                            "detail": ast.unparse(node) if hasattr(ast, "unparse") else "import protected core module",
                        }
                    )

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
        f"(eager_grpc=0, core_import_service=0, shell_import_core=0, "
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
