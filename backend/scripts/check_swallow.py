"""BUG-008: 静默吞异常（silent `except`）基线门禁扫描脚本。

- `python scripts/check_swallow.py --update-baseline`：生成当前代码库的静默 except 基线快照 `scripts/swallow_baseline.json`。
- `python scripts/check_swallow.py --baseline`：仅对基线之外**新增**的静默 except 报错并 exit 1（不触碰历史遗留项）。
- `python scripts/check_swallow.py`：仅统计输出（exit 0，保持向后兼容）。
"""

from __future__ import annotations

import argparse
import ast
import json
import pathlib
import sys
from typing import Iterable


DEFAULT_BASELINE_PATH = pathlib.Path(__file__).resolve().parent / "swallow_baseline.json"
DEFAULT_APP_ROOT = pathlib.Path(__file__).resolve().parent.parent / "app"


def _is_trivial_return_value(val: ast.expr | None) -> bool:
    if val is None:
        return True
    if isinstance(val, ast.Constant) and val.value in (None, False, "", 0):
        return True
    if isinstance(val, (ast.List, ast.Dict, ast.Tuple, ast.Set)) and not getattr(val, "elts", None) and not getattr(val, "keys", None):
        return True
    return False


def _classify_silent_handler(node: ast.ExceptHandler) -> str | None:
    body = node.body
    if len(body) != 1:
        return None
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return "pass"
    if isinstance(stmt, ast.Continue):
        return "continue"
    if isinstance(stmt, ast.Break):
        return "break"
    if isinstance(stmt, ast.Return) and _is_trivial_return_value(stmt.value):
        return "return_trivial"
    return None


def scan_silent_excepts(root: pathlib.Path) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    root_resolved = root.resolve()
    files: Iterable[pathlib.Path] = [root_resolved] if root_resolved.is_file() else sorted(root_resolved.rglob("*.py"))
    for path in files:
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except Exception:
            continue
        rel = path.name if root_resolved.is_file() else path.relative_to(root_resolved).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            kind = _classify_silent_handler(node)
            if kind is None:
                continue
            findings.append(
                {
                    "key": f"{rel}:{node.lineno}",
                    "file": rel,
                    "line": int(node.lineno),
                    "kind": kind,
                }
            )
    findings.sort(key=lambda item: (str(item["file"]), int(item["line"])))
    return findings


def write_baseline(root: pathlib.Path, baseline_path: pathlib.Path) -> int:
    findings = scan_silent_excepts(root)
    payload = {
        "schema": 1,
        "count": len(findings),
        "entries": [str(item["key"]) for item in findings],
    }
    baseline_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"SWALLOW_BASELINE_UPDATED path={baseline_path} count={len(findings)}")
    return 0


def check_against_baseline(root: pathlib.Path, baseline_path: pathlib.Path) -> tuple[int, list[dict[str, object]], int]:
    if not baseline_path.exists():
        print(f"SWALLOW_BASELINE_MISSING: {baseline_path}", file=sys.stderr)
        return 1, [], 0
    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    baseline_set = set(str(x) for x in (raw.get("entries") or []))
    findings = scan_silent_excepts(root)
    new_items = [item for item in findings if str(item["key"]) not in baseline_set]
    if new_items:
        print(
            f"SWALLOW_BASELINE_VIOLATION: 发现 {len(new_items)} 处新增静默 except（基线 {len(baseline_set)} 条）:",
            file=sys.stderr,
        )
        for item in new_items[:50]:
            print(f"  - {item['key']} ({item['kind']})", file=sys.stderr)
        return 1, new_items, len(baseline_set)
    print(f"SWALLOW_BASELINE_OK (baseline={len(baseline_set)}, current={len(findings)}, new=0)")
    return 0, [], len(baseline_set)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BUG-008 silent except baseline checker")
    parser.add_argument("root", nargs="?", default=str(DEFAULT_APP_ROOT), help="Directory or file to scan")
    parser.add_argument(
        "--baseline",
        nargs="?",
        const=str(DEFAULT_BASELINE_PATH),
        default=None,
        help="Check for newly introduced silent excepts against baseline JSON",
    )
    parser.add_argument(
        "--update-baseline",
        nargs="?",
        const=str(DEFAULT_BASELINE_PATH),
        default=None,
        help="Regenerate baseline JSON snapshot from current source",
    )
    args = parser.parse_args(argv)
    root = pathlib.Path(args.root).resolve()

    if args.update_baseline is not None:
        return write_baseline(root, pathlib.Path(args.update_baseline).resolve())
    if args.baseline is not None:
        code, _new, _base = check_against_baseline(root, pathlib.Path(args.baseline).resolve())
        return code

    findings = scan_silent_excepts(root)
    by_file: dict[str, int] = {}
    for item in findings:
        f = str(item["file"])
        by_file[f] = by_file.get(f, 0) + 1
    top = sorted(by_file.items(), key=lambda x: -x[1])[:20]
    print(f"total_silent_excepts={len(findings)} across_files={len(by_file)}")
    for fname, cnt in top:
        print(f"  {cnt:4d}  {fname}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
