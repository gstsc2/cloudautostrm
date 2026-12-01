#!/usr/bin/env python3
"""v2.34.0 第四道静态门禁：全仓跨模块 AST 引用与函数调用签名检查。

拦截三类重构回归隐患：
1. `from app.x import sym` 导入的模块或符号不存在（既非定义/重导出，也非子模块）；
2. `mod.func(...)`（经 `from app.x import mod` 或 `import app.x as mod` 导入的模块）调用不存在的函数/属性；
3. `mod.func(kw=...)` 或 `sym(kw=...)` 调用本仓模块顶层函数时，传入了函数签名中不存在的关键字参数或超出形参个数。

用法：
    python scripts/check_cross_module_calls.py [app_dir]
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR / "app"


@dataclass(frozen=True)
class FuncSig:
    pos_max: int | None  # None when *args present
    kw_names: frozenset[str]
    has_var_kw: bool


@dataclass
class ModuleIndex:
    module_name: str
    path: Path
    symbols: set[str]
    has_star_import: bool
    has_dynamic_getattr: bool
    funcs: dict[str, FuncSig]
    reexports: dict[str, tuple[str, str]]  # local_name -> (target_module, orig_name)


def _file_to_module_name(app_dir: Path, py_file: Path) -> str:
    rel = py_file.relative_to(app_dir.parent)
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    return ".".join(parts)


def _extract_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> FuncSig:
    args = node.args
    pos_args = list(args.posonlyargs) + list(args.args)
    kwonly_args = list(args.kwonlyargs)
    kw_names = frozenset(a.arg for a in list(args.args) + kwonly_args)
    pos_max = None if args.vararg is not None else len(pos_args)
    has_var_kw = args.kwarg is not None
    return FuncSig(pos_max=pos_max, kw_names=kw_names, has_var_kw=has_var_kw)


def _resolve_relative_module(cur_mod: str, is_pkg: bool, level: int, module: str | None) -> str:
    if level <= 0:
        return module or ""
    parts = cur_mod.split(".")
    base = parts if is_pkg else parts[:-1]
    up = level - 1
    if up > 0:
        base = base[:-up] if up <= len(base) else []
    if module:
        return ".".join(base + module.split("."))
    return ".".join(base)


def _collect_assigned_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_assigned_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_assigned_names(target.value, out)


def _build_index(app_dir: Path) -> tuple[dict[str, ModuleIndex], dict[str, ast.Module]]:
    indices: dict[str, ModuleIndex] = {}
    trees: dict[str, ast.Module] = {}

    for py_file in sorted(app_dir.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        mod_name = _file_to_module_name(app_dir, py_file)
        is_pkg = py_file.name == "__init__.py"
        try:
            src = py_file.read_text(encoding="utf-8-sig")
            tree = ast.parse(src, filename=str(py_file))
        except SyntaxError:
            continue
        trees[mod_name] = tree

        symbols: set[str] = {"__all__", "__name__", "__file__", "__doc__", "__package__"}
        funcs: dict[str, FuncSig] = {}
        reexports: dict[str, tuple[str, str]] = {}
        has_star = False
        has_getattr = False

        # Scan top-level statements (including inside top-level if/try/with blocks)
        def _scan_stmts(stmts: list[ast.stmt]) -> None:
            nonlocal has_star, has_getattr
            for st in stmts:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.add(st.name)
                    if st.name == "__getattr__":
                        has_getattr = True
                    # Only record direct signature when undecorated or decorated with simple wrappers
                    # that preserve signature; skip @contextmanager/@wraps-unknown decorators safely?
                    # Most FastAPI/service decorators preserve kwargs, while @lru_cache/@functools.wraps do too.
                    funcs[st.name] = _extract_func_sig(st)
                elif isinstance(st, ast.ClassDef):
                    symbols.add(st.name)
                elif isinstance(st, ast.Assign):
                    for t in st.targets:
                        _collect_assigned_names(t, symbols)
                elif isinstance(st, ast.AnnAssign):
                    _collect_assigned_names(st.target, symbols)
                elif isinstance(st, ast.Import):
                    for alias in st.names:
                        local = alias.asname or alias.name.split(".")[0]
                        symbols.add(local)
                elif isinstance(st, ast.ImportFrom):
                    target_mod = _resolve_relative_module(mod_name, is_pkg, st.level, st.module)
                    for alias in st.names:
                        if alias.name == "*":
                            has_star = True
                            continue
                        local = alias.asname or alias.name
                        symbols.add(local)
                        if target_mod.startswith("app.") or target_mod == "app":
                            reexports[local] = (target_mod, alias.name)
                elif isinstance(st, ast.If):
                    _scan_stmts(st.body)
                    _scan_stmts(st.orelse)
                elif isinstance(st, ast.Try):
                    _scan_stmts(st.body)
                    for h in st.handlers:
                        _scan_stmts(h.body)
                    _scan_stmts(st.orelse)
                    _scan_stmts(st.finalbody)
                elif isinstance(st, ast.With):
                    _scan_stmts(st.body)

        _scan_stmts(tree.body)
        indices[mod_name] = ModuleIndex(
            module_name=mod_name,
            path=py_file,
            symbols=symbols,
            has_star_import=has_star,
            has_dynamic_getattr=has_getattr,
            funcs=funcs,
            reexports=reexports,
        )

    return indices, trees


def _module_has_symbol(indices: dict[str, ModuleIndex], mod_name: str, sym: str) -> bool:
    sub_mod = f"{mod_name}.{sym}"
    if sub_mod in indices or any(k.startswith(f"{sub_mod}.") for k in indices):
        return True
    if mod_name.endswith("_pb2"):
        return True  # protobuf dynamically generated descriptors
    idx = indices.get(mod_name)
    if idx is None:
        return True  # external / namespace package outside explicit __init__.py
    if sym in idx.symbols:
        return True
    if idx.has_star_import or idx.has_dynamic_getattr:
        return True
    return False


def _resolve_func_sig(
    indices: dict[str, ModuleIndex],
    mod_name: str,
    sym: str,
    *,
    _depth: int = 0,
) -> FuncSig | None:
    if _depth > 4:
        return None
    idx = indices.get(mod_name)
    if idx is None:
        return None
    if sym in idx.funcs:
        return idx.funcs[sym]
    if sym in idx.reexports:
        t_mod, orig = idx.reexports[sym]
        return _resolve_func_sig(indices, t_mod, orig, _depth=_depth + 1)
    return None


def check_cross_module_calls(app_dir: Path = APP_DIR) -> tuple[dict[str, int], list[str]]:
    indices, trees = _build_index(app_dir)
    issues: list[str] = []
    stats = {"files": len(trees), "imports": 0, "calls": 0}

    namespace_pkgs: set[str] = {"app"}
    for m in indices:
        parts = m.split(".")
        for i in range(1, len(parts)):
            namespace_pkgs.add(".".join(parts[:i]))

    for mod_name, tree in sorted(trees.items()):
        idx = indices[mod_name]
        is_pkg = idx.path.name == "__init__.py"
        rel_path = idx.path.relative_to(app_dir.parent).as_posix()

        # Track module-level and function-local imports conservatively
        def _inspect_scope(
            node: ast.AST,
            mod_aliases: dict[str, str],
            sym_aliases: dict[str, tuple[str, str]],
        ) -> None:
            local_mods = dict(mod_aliases)
            local_syms = dict(sym_aliases)

            stmts = getattr(node, "body", None)
            if not isinstance(stmts, list):
                return

            # First pass: collect imports inside this block (and conditional/try blocks)
            def _collect_imports(block: list[ast.stmt]) -> None:
                for st in block:
                    if isinstance(st, ast.Import):
                        for alias in st.names:
                            if alias.name.startswith("app."):
                                stats["imports"] += 1
                                if alias.name not in indices:
                                    issues.append(f"{rel_path}:{st.lineno} import 不存在的模块: {alias.name}")
                                elif alias.asname:
                                    local_mods[alias.asname] = alias.name
                    elif isinstance(st, ast.ImportFrom):
                        target = _resolve_relative_module(mod_name, is_pkg, st.level, st.module)
                        if not (target == "app" or target.startswith("app.")):
                            continue
                        if target not in indices and target not in namespace_pkgs:
                            stats["imports"] += 1
                            issues.append(f"{rel_path}:{st.lineno} from 导入不存在的模块: {target}")
                            continue
                        for alias in st.names:
                            if alias.name == "*":
                                continue
                            stats["imports"] += 1
                            local = alias.asname or alias.name
                            sub = f"{target}.{alias.name}"
                            if sub in indices or sub in namespace_pkgs:
                                local_mods[local] = sub
                            else:
                                if target in indices and not _module_has_symbol(indices, target, alias.name):
                                    issues.append(
                                        f"{rel_path}:{st.lineno} 模块 {target} 不存在符号 '{alias.name}'"
                                    )
                                elif target not in indices and target in namespace_pkgs:
                                    issues.append(
                                        f"{rel_path}:{st.lineno} 命名空间包 {target} 下不存在子模块 '{alias.name}'"
                                    )
                                else:
                                    local_syms[local] = (target, alias.name)
                    elif isinstance(st, ast.If):
                        _collect_imports(st.body)
                        _collect_imports(st.orelse)
                    elif isinstance(st, ast.Try):
                        _collect_imports(st.body)
                        for h in st.handlers:
                            _collect_imports(h.body)
                        _collect_imports(st.orelse)
                        _collect_imports(st.finalbody)
                    elif isinstance(st, (ast.With, ast.For, ast.AsyncFor, ast.While)):
                        _collect_imports(st.body)

            _collect_imports(stmts)

            # Remove names shadowed by local parameters or assignments inside functions
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                param_names = {
                    a.arg
                    for a in (
                        list(node.args.posonlyargs)
                        + list(node.args.args)
                        + list(node.args.kwonlyargs)
                        + ([node.args.vararg] if node.args.vararg else [])
                        + ([node.args.kwarg] if node.args.kwarg else [])
                    )
                }
                for p in param_names:
                    local_mods.pop(p, None)
                    local_syms.pop(p, None)

            # Second pass: walk expressions in this scope (without descending into nested defs,
            # which are checked recursively with updated local aliases)
            def _walk_expr(cur: ast.AST) -> None:
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    _inspect_scope(cur, local_mods, local_syms)
                    return

                # Pattern 0: bare attribute access `mod_alias.ATTR` (e.g. constants/dicts on imported app module)
                if isinstance(cur, ast.Attribute) and isinstance(cur.value, ast.Name):
                    alias_name = cur.value.id
                    attr = cur.attr
                    if alias_name in local_mods:
                        t_mod = local_mods[alias_name]
                        if not _module_has_symbol(indices, t_mod, attr):
                            issues.append(
                                f"{rel_path}:{cur.lineno} 访问不存在的跨模块属性: {t_mod}.{attr}"
                            )

                if isinstance(cur, ast.Call):
                    target_sig: FuncSig | None = None
                    call_label: str = ""

                    # Pattern A: mod_alias.func(...)
                    if isinstance(cur.func, ast.Attribute) and isinstance(cur.func.value, ast.Name):
                        alias_name = cur.func.value.id
                        attr = cur.func.attr
                        if alias_name in local_mods:
                            t_mod = local_mods[alias_name]
                            stats["calls"] += 1
                            if not _module_has_symbol(indices, t_mod, attr):
                                issues.append(
                                    f"{rel_path}:{cur.lineno} 调用不存在的跨模块属性: {t_mod}.{attr}()"
                                )
                            else:
                                target_sig = _resolve_func_sig(indices, t_mod, attr)
                                call_label = f"{t_mod}.{attr}"

                    # Pattern B: direct imported func(...)
                    elif isinstance(cur.func, ast.Name) and cur.func.id in local_syms:
                        t_mod, orig = local_syms[cur.func.id]
                        stats["calls"] += 1
                        target_sig = _resolve_func_sig(indices, t_mod, orig)
                        call_label = f"{t_mod}.{orig}"

                    if target_sig is not None:
                        # Check positional overflow (only when no *starred args)
                        has_starred = any(isinstance(a, ast.Starred) for a in cur.args)
                        if not has_starred and target_sig.pos_max is not None and len(cur.args) > target_sig.pos_max:
                            issues.append(
                                f"{rel_path}:{cur.lineno} {call_label}() 位置参数过多: "
                                f"传入 {len(cur.args)} 个，最多接受 {target_sig.pos_max} 个"
                            )
                        # Check unknown keyword args (only when target has no **kwargs)
                        if not target_sig.has_var_kw:
                            for kw in cur.keywords:
                                if kw.arg is None:
                                    continue  # **mapping
                                if kw.arg not in target_sig.kw_names:
                                    issues.append(
                                        f"{rel_path}:{cur.lineno} {call_label}() 传入未知关键字参数 '{kw.arg}'"
                                    )

                for child in ast.iter_child_nodes(cur):
                    _walk_expr(child)

            for st in stmts:
                _walk_expr(st)

        _inspect_scope(tree, {}, {})

    return stats, sorted(set(issues))


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    target = Path(args[0]).resolve() if args else APP_DIR
    stats, issues = check_cross_module_calls(target)
    if issues:
        print(f"CROSS_MODULE_CALLS_FAILED ({len(issues)} issues):")
        for item in issues:
            print(f"  - {item}")
        return 1
    print(
        f"CROSS_MODULE_CALLS_OK "
        f"(files={stats['files']}, imports={stats['imports']}, calls={stats['calls']}, issues=0)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
