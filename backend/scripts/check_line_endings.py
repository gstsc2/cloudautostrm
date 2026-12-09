#!/usr/bin/env python3
"""纯标准库文本换行符与 Shell 脚本卫生检查门禁（Windows 本地与 Linux CI 通用）。

规则：
1. 扫描指定根目录（默认仓库根 `fork-full/`）下全部源码、配置与脚本文件；
2. 严禁包含 `\\r\\n`（CRLF）或孤立 `\\r`（CR）；
3. `.sh` 脚本同时严禁 UTF-8 BOM（防止 Linux shebang `#!/usr/bin/env sh` 执行失败）且必须可按 UTF-8 解码。

用法：
    python backend/scripts/check_line_endings.py
    python backend/scripts/check_line_endings.py path/to/dir_or_file ...
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

TARGET_SUFFIXES: frozenset[str] = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".vue",
        ".css",
        ".mjs",
        ".js",
        ".json",
        ".yml",
        ".yaml",
        ".sh",
    }
)

TARGET_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "Dockerfile",
        "Dockerfile.oss",
        "default",
        "default.oss",
        ".gitignore",
        ".dockerignore",
    }
)

SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "__pycache__",
        ".pytest_cache",
        "backups",
        "cache",
        "cas_store",
        "agent_uploads",
        "stream_head_cache",
        "Users",
        "old_project",
    }
)


def _should_check_file(path: Path) -> bool:
    return path.name in TARGET_EXACT_NAMES or path.suffix.lower() in TARGET_SUFFIXES


def _is_skipped_dir(path: Path) -> bool:
    if path.name in SKIP_DIR_NAMES:
        return True
    parts = path.parts
    if len(parts) >= 2 and parts[-2] == "backend" and parts[-1] == "data":
        return True
    return False


def _iter_target_files(roots: list[Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for raw_root in roots:
        root = raw_root.resolve()
        if not root.exists():
            continue
        if root.is_file():
            if root not in seen:
                seen.add(root)
                found.append(root)
            continue
        stack = [root]
        while stack:
            cur = stack.pop()
            try:
                entries = sorted(cur.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if _is_skipped_dir(entry):
                        continue
                    stack.append(entry)
                elif entry.is_file() and _should_check_file(entry):
                    resolved = entry.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        found.append(resolved)
    found.sort()
    return found


def check_paths(roots: list[Path]) -> tuple[int, list[str]]:
    files = _iter_target_files(roots)
    base_dir = roots[0].resolve() if len(roots) == 1 and roots[0].resolve().is_dir() else Path.cwd().resolve()
    violations: list[str] = []

    for fpath in files:
        try:
            raw = fpath.read_bytes()
        except OSError as exc:
            violations.append(f"READ_ERROR {fpath}: {exc}")
            continue
        try:
            rel = fpath.relative_to(base_dir).as_posix()
        except ValueError:
            rel = fpath.as_posix()

        crlf_count = raw.count(b"\r\n")
        cr_only_count = raw.count(b"\r") - crlf_count
        if crlf_count > 0 or cr_only_count > 0:
            violations.append(f"CRLF {rel} (crlf={crlf_count}, cr_only={cr_only_count})")

        if fpath.suffix.lower() == ".sh":
            if raw.startswith(b"\xef\xbb\xbf"):
                violations.append(f"SH_UTF8_BOM {rel}")
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                violations.append(f"SH_NON_UTF8 {rel}: {exc}")

    return len(files), violations


def main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Verify LF line endings and shell script encoding hygiene")
    parser.add_argument(
        "paths",
        nargs="*",
        help=f"Files or directories to scan (default: {default_root})",
    )
    args = parser.parse_args(argv)
    roots = [Path(p) for p in args.paths] if args.paths else [default_root]
    missing = [str(p) for p in roots if not p.exists()]
    if missing:
        for item in missing:
            print(f"MISSING_PATH {item}", file=sys.stderr)
        return 1

    checked, violations = check_paths(roots)
    if violations:
        for item in violations:
            print(item, file=sys.stderr)
        print(
            f"LINE_ENDINGS_FAILED (checked={checked} files, violations={len(violations)})",
            file=sys.stderr,
        )
        return 1

    print(f"LINE_ENDINGS_OK (checked={checked} files, violations=0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
