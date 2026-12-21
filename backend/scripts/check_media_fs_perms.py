#!/usr/bin/env python3
"""Reject unguarded media writes. Only annotate individual private state / scratch writes."""
from __future__ import annotations

import argparse
import ast
from pathlib import Path
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[1]
APP_SERVICES = BACKEND_ROOT / "app" / "services"

def _collect_target_files(services_dir: Path) -> list[Path]:
    targets = sorted(services_dir.rglob("*.py"))
    for rel in ("extensions/runtime/sync_executor.py", "thirdparty/openlist_client.py"):
        path = services_dir.parent / rel
        if path.is_file():
            targets.append(path)
    return targets


def _is_write(call: ast.Call, name: str, parents: dict) -> bool:
    if name == "os.open":
        flags = next((kw.value for kw in call.keywords if kw.arg == "flags"), None)
        if flags is None and len(call.args) > 1:
            flags = call.args[1]
        if isinstance(flags, ast.Name):
            scope = parents[call]
            while not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
                scope = parents[scope]
            values = [n.value for n in ast.walk(scope) if isinstance(n, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == flags.id for t in n.targets)]
            if len(values) == 1:
                flags = values[0]
        text = ast.unparse(flags) if flags else ""
        return text != "0" and ("O_RDONLY" not in text or any(
            flag in text for flag in ("O_CREAT", "O_APPEND", "O_TRUNC", "O_RDWR", "O_WRONLY")))
    index = 1 if name in {"open", "io.open", "os.fdopen", "builtins.open"} else 0
    mode = next((kw.value for kw in call.keywords if kw.arg == "mode"), None)
    if mode is None and len(call.args) > index:
        mode = call.args[index]
    return bool(mode and (not isinstance(mode, ast.Constant) or any(c in str(mode.value) for c in "wax+")))


def _guarded(node, parents):
    """Match the handle or the path, never an unrelated chmod in the same module."""
    owner = parents.get(node)
    if isinstance(owner, ast.Assign):
        target = owner.targets[0]
        names = {ast.unparse(target)}
        if isinstance(target, ast.Tuple):
            names.update(ast.unparse(t) for t in target.elts)
    elif isinstance(owner, ast.withitem) and owner.optional_vars:
        names = {ast.unparse(owner.optional_vars) + ".fileno()"}
    elif isinstance(node.func, ast.Attribute):
        names = {ast.unparse(node.func.value)}
    else:
        return False
    while owner and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
        owner = parents.get(owner)
    return any(isinstance(c, ast.Call) and c.args and 0 < c.lineno - node.lineno <= 4
               and ast.unparse(c.func).split(".")[-1] == "ensure_world_readable_file"
               and ast.unparse(c.args[0]) in names for c in ast.walk(owner))


def scan_file_for_raw_media_fs_writes(file_path: Path) -> list[tuple[int, str, str]]:
    source = file_path.read_text(encoding="utf-8-sig")
    lines = source.splitlines()
    tree = ast.parse(source, filename=str(file_path))
    parents = {child: p for p in ast.walk(tree) for child in ast.iter_child_nodes(p)}
    findings = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, (ast.Name, ast.Attribute)):
            continue
        attr = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
        if attr not in {"mkdir", "makedirs", "write_text", "write_bytes", "open", "mkstemp", "NamedTemporaryFile"}:
            continue
        name = ast.unparse(node.func)
        if name in {"adapter.mkdir", "dst_adapter.mkdir", "zf.open"}:  # remote API or zip member
            continue
        line = lines[node.lineno - 1].strip()
        if "# media-fs-perm: allowed-private-data" in line:
            continue
        if line.endswith("# media-fs-perm: allowed") and not file_path.is_relative_to(BACKEND_ROOT / "app"):
            continue
        if attr == "open" and not _is_write(node, name, parents):
            continue
        if attr not in {"mkdir", "makedirs"} and _guarded(node, parents):
            continue
        findings.append((node.lineno, name, line))
    return sorted(findings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check media/STRM modules for raw filesystem writes bypassing path_utils.")
    parser.add_argument(
        "--max-legacy",
        type=int,
        default=0,
        help="Optional ratchet cap for legacy findings (0 = strict zero-tolerance).",
    )
    parser.add_argument(
        "--services-dir",
        type=Path,
        default=APP_SERVICES,
        help="Override services directory (for unit tests).",
    )
    args = parser.parse_args(argv)

    targets = _collect_target_files(args.services_dir)
    all_findings: list[tuple[str, int, str, str]] = []
    for fpath in targets:
        rel = fpath.relative_to(args.services_dir.parent).as_posix()
        for lineno, call_name, snippet in scan_file_for_raw_media_fs_writes(fpath):
            all_findings.append((rel, lineno, call_name, snippet))

    total = len(all_findings)
    cap = args.max_legacy
    if total > cap:
        print(f"MEDIA_FS_PERMS_FAIL: {total} raw media write(s) exceed cap {cap}:")
        for rel, lineno, call_name, snippet in all_findings:
            print(f"  {rel}:{lineno} [{call_name}] {snippet}")
        return 1

    print(f"MEDIA_FS_PERMS_OK ({total}/{cap} across {len(targets)} media modules)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
