"""R2-67 防回归静态检查：扫描条件分支内局部 import 遮蔽模块级符号导致 UnboundLocalError（等价于 ruff F823）。"""

from __future__ import annotations

import ast
import builtins
from pathlib import Path
import symtable
import sys


def _collect_module_imports(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.asname or alias.name)
    return names


def _walk_own_scope(fn: ast.AST):
    """遍历当前函数体内的节点，不深入嵌套函数或类定义。"""
    stack = list(getattr(fn, "body", []))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for child in ast.iter_child_nodes(node):
            stack.append(child)


def find_conditional_shadow_imports(root: Path) -> list[str]:
    """找出在条件/异常分支内重复 import 模块级符号，且同函数体外侧存在该符号引用的潜在 UnboundLocalError。"""
    findings: list[str] = []
    for path in sorted(root.rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        mod_imports = _collect_module_imports(tree)
        if not mod_imports:
            continue
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            top_level_imports: set[str] = set()
            nested_imports: dict[str, int] = {}
            load_lines: dict[str, list[int]] = {}
            for stmt in fn.body:
                if isinstance(stmt, ast.Import):
                    for a in stmt.names:
                        top_level_imports.add(a.asname or a.name.split(".")[0])
                elif isinstance(stmt, ast.ImportFrom):
                    for a in stmt.names:
                        top_level_imports.add(a.asname or a.name)
            for node in _walk_own_scope(fn):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        nm = a.asname or a.name.split(".")[0]
                        if nm in mod_imports and nm not in top_level_imports:
                            nested_imports.setdefault(nm, node.lineno)
                elif isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        nm = a.asname or a.name
                        if nm in mod_imports and nm not in top_level_imports:
                            nested_imports.setdefault(nm, node.lineno)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    load_lines.setdefault(node.id, []).append(node.lineno)
            for nm, imp_line in sorted(nested_imports.items()):
                lines = load_lines.get(nm) or []
                # 只要存在在条件局部 import 之前或之后可能绕过该分支的引用，一律视为高危 F823
                if any(ln < imp_line for ln in lines) or len(lines) >= 2:
                    findings.append(f"{path}:{imp_line} in {fn.name}() conditionally shadows module import '{nm}' (loads at {lines})")
    return findings


_DATETIME_ATTR_NAMES: frozenset[str] = frozenset(
    {
        "created_at",
        "updated_at",
        "started_at",
        "finished_at",
        "last_checked_at",
        "last_run_at",
        "last_used_at",
        "expires_at",
        "last_full_at",
        "last_incremental_at",
    }
)


def _is_bare_datetime_expr(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        if expr.func.attr in ("now", "utcnow") and isinstance(expr.func.value, ast.Name) and expr.func.value.id == "datetime":
            return True
    if isinstance(expr, ast.Attribute) and expr.attr in _DATETIME_ATTR_NAMES:
        return True
    return False


def find_bare_datetime_stringify(root: Path) -> list[str]:
    """T15: 扫描路由与服务层中将 datetime 对象直接 `str(dt)` 输出的危险写法（应使用 ISO UTC / `Z` 序列化）。"""
    findings: list[str] = []
    api_dir = (root / "api").resolve()
    if not api_dir.exists():
        return findings
    for path in sorted(api_dir.rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "str"
                and len(node.args) == 1
                and _is_bare_datetime_expr(node.args[0])
            ):
                findings.append(f"{path}:{node.lineno} bare str(datetime) call; use .isoformat() / UTCJSONResponse")
    return findings


_BUILTINS_AND_SYNTHETIC: frozenset[str] = frozenset(dir(builtins)) | frozenset(
    {
        "__annotations__",
        "__builtins__",
        "__cached__",
        "__class__",
        "__classdict__",
        "__conditional_annotations__",
        "__doc__",
        "__file__",
        "__firstlineno__",
        "__loader__",
        "__name__",
        "__package__",
        "__path__",
        "__spec__",
        "__static_attributes__",
    }
)


def _has_star_import(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
            return True
    return False


def _collect_module_defined_names(table: symtable.SymbolTable) -> set[str]:
    defined: set[str] = set()
    for sym in table.get_symbols():
        if sym.is_assigned() or sym.is_imported() or sym.is_parameter() or sym.is_namespace():
            defined.add(sym.get_name())
    return defined


def find_undefined_names(root: Path) -> list[str]:
    """F821 防回归静态检查：基于标准库 symtable 扫描全仓未定义全局/自由变量引用（防 NameError）。"""
    findings: list[str] = []
    for path in sorted(root.rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(src, filename=str(path))
            top_table = symtable.symtable(src, str(path), "exec")
        except SyntaxError as exc:
            findings.append(f"{path}:{exc.lineno or 0} syntax error: {exc.msg}")
            continue
        if _has_star_import(tree):
            continue
        module_defined = _collect_module_defined_names(top_table) | _BUILTINS_AND_SYNTHETIC

        seen_findings: set[str] = set()

        def _walk_table(tbl: symtable.SymbolTable, scope_chain: str) -> None:
            for sym in tbl.get_symbols():
                name = sym.get_name()
                if name in module_defined:
                    continue
                # sym.is_referenced() + sym.is_global() 且既未在当前模块赋值/导入也不是内建符号 -> 真实 F821
                if sym.is_referenced() and sym.is_global() and not sym.is_assigned() and not sym.is_imported():
                    msg = f"{path} in {scope_chain} references undefined name '{name}'"
                    if msg not in seen_findings:
                        seen_findings.add(msg)
                        findings.append(msg)
            for child in tbl.get_children():
                child_scope = f"{scope_chain}.{child.get_name()}" if scope_chain != "<module>" else child.get_name()
                _walk_table(child, child_scope)

        _walk_table(top_table, "<module>")

        # Python 3.13 的 symtable 会把函数体内局部 AnnAssign 注解纳入引用检查，
        # 而旧版 Python (<3.13) 不会；这里显式补齐 AST 级局部注解检查，抹平本地与容器门禁差异。
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            local_defined = set(module_defined)
            for n in ast.walk(fn):
                if isinstance(n, ast.Import):
                    for a in n.names:
                        local_defined.add(a.asname or a.name.split(".")[0])
                elif isinstance(n, ast.ImportFrom):
                    for a in n.names:
                        local_defined.add(a.asname or a.name)
                elif isinstance(n, ast.arg):
                    local_defined.add(n.arg)
                elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    local_defined.add(n.id)
                elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    local_defined.add(n.name)
                elif isinstance(n, ast.ExceptHandler) and n.name:
                    local_defined.add(n.name)
            for n in _walk_own_scope(fn):
                if isinstance(n, ast.AnnAssign) and n.annotation is not None:
                    for sub in ast.walk(n.annotation):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in local_defined:
                            msg = f"{path} in {fn.name} references undefined name '{sub.id}'"
                            if msg not in seen_findings:
                                seen_findings.add(msg)
                                findings.append(msg)
    return findings


def main() -> int:
    raw_args = sys.argv[1:]
    f823_only = "--f823-only" in raw_args
    pos_args = [a for a in raw_args if not a.startswith("--")]
    target = Path(pos_args[0]) if pos_args else Path(__file__).resolve().parents[1] / "app"
    issues = find_conditional_shadow_imports(target)
    if issues:
        for item in issues:
            print(f"[F823-SHADOW] {item}", file=sys.stderr)
        return 1
    f821_issues = find_undefined_names(target)
    if f821_issues:
        for item in f821_issues:
            print(f"[F821-UNDEFINED] {item}", file=sys.stderr)
        return 1
    dt_issues = find_bare_datetime_stringify(target)
    if dt_issues:
        for item in dt_issues:
            print(f"[T15-BARE-DATETIME] {item}", file=sys.stderr)
        return 1
    print(f"F823_F821_STATIC_CHECK_OK ({target})")
    if f823_only:
        return 0

    # BUG-008: 同步执行静默 except 增量基线门禁（若基线存在且扫描目标为默认 app 目录）
    scripts_dir = Path(__file__).resolve().parent
    baseline_path = scripts_dir / "swallow_baseline.json"
    default_app = (scripts_dir.parent / "app").resolve()
    target_resolved = target.resolve()
    if baseline_path.exists() and target_resolved == default_app:
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import check_swallow

        swallow_code, _new_items, _base_cnt = check_swallow.check_against_baseline(target_resolved, baseline_path)
        if swallow_code != 0:
            return swallow_code

        arch_baseline = scripts_dir / "architecture_baseline.json"
        if arch_baseline.exists():
            import check_architecture_bounds

            arch_code, _arch_errors, _arch_totals = check_architecture_bounds.check_against_baseline(
                target_resolved, arch_baseline
            )
            if arch_code != 0:
                return arch_code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
