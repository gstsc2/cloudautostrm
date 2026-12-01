#!/usr/bin/env python3
"""R2-141: 静态门禁 — 校验全仓业务错误码均已登记在 app/core/error_catalog.py 的 CATALOG 中。

用法：
    cd backend && python scripts/check_error_catalog.py
    python scripts/check_error_catalog.py app
"""

from __future__ import annotations

import ast
from pathlib import Path
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.error_catalog import CATALOG  # noqa: E402

ERROR_HELPER_FUNCS = frozenset({"bad_request", "unauthorized", "forbidden", "not_found", "conflict", "ApiError"})


def _extract_str_literal(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        val = node.value.strip()
        return val if val else None
    return None


def _call_func_name(call: ast.Call) -> str:
    fn = call.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return ""


def scan_error_codes(app_dir: Path) -> dict[str, list[str]]:
    """扫描 app/**/*.py 中所有错误构造调用的字面量错误码，返回 {UPPER_CODE: [rel_path:line, ...]}。"""
    used: dict[str, list[str]] = {}
    for py_file in sorted(app_dir.rglob("*.py")):
        try:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file))
        except (OSError, SyntaxError):
            continue
        rel = py_file.relative_to(app_dir.parent).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fname = _call_func_name(node)
            if fname not in ERROR_HELPER_FUNCS:
                continue
            raw_code: str | None = None
            for kw in node.keywords:
                if kw.arg == "code":
                    raw_code = _extract_str_literal(kw.value)
                    break
            if raw_code is None and node.args:
                raw_code = _extract_str_literal(node.args[0])
            if not raw_code:
                continue
            norm = raw_code.upper()
            used.setdefault(norm, []).append(f"{rel}:{node.lineno}")
    return used


def check_catalog(app_dir: Path) -> tuple[dict[str, list[str]], set[str], list[tuple[str, list[str]]]]:
    used = scan_error_codes(app_dir)
    catalog_keys = {str(k).strip().upper() for k in CATALOG.keys()}
    missing = [(code, locs) for code, locs in sorted(used.items()) if code not in catalog_keys]
    return used, catalog_keys, missing


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    target = Path(args[0]) if args else (BACKEND_DIR / "app")
    if not target.is_absolute():
        target = (Path.cwd() / target).resolve()
    if not target.exists():
        print(f"ERROR_CATALOG_FAILED: path not found: {target}", file=sys.stderr)
        return 2

    used, catalog_keys, missing = check_catalog(target)
    if missing:
        print(
            f"ERROR_CATALOG_VIOLATION: 发现 {len(missing)} 个未登记错误码"
            f" (used={len(used)}, catalog={len(catalog_keys)}):",
            file=sys.stderr,
        )
        for code, locs in missing:
            print(f"  - {code}  ({', '.join(locs[:5])})", file=sys.stderr)
        return 1

    print(f"ERROR_CATALOG_OK (used={len(used)}, catalog={len(catalog_keys)}, missing=0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
