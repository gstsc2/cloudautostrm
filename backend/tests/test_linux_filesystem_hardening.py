"""Priority 1: 真实 64 位 Linux 文件系统专项测试（补齐 Windows 原生测不到的 4 大盲区）。

强门控约定（反伪绿）：
- 在 Windows 非 POSIX 环境下默认 `SKIPPED`；
- 在 Linux CI 设置 `REQUIRE_LINUX_FS_TESTS=1` 时强制要求 POSIX 平台执行，绝不静默跳过伪绿。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import os
from pathlib import Path
import subprocess

import pytest


if os.name != "posix":
    if os.environ.get("REQUIRE_LINUX_FS_TESTS") == "1":
        pytest.fail("REQUIRE_LINUX_FS_TESTS=1 但当前运行在非 POSIX 平台")
    pytest.skip("仅在 POSIX/Linux 平台执行真实 NAME_MAX=255 与符号链接测试", allow_module_level=True)


REPO_FORK = Path(__file__).resolve().parents[2]


def _make_exact_utf8_strm_name(target_bytes: int, prefix: str = "影视") -> str:
    """构造精确 UTF-8 字节长度且以 `.strm` 结尾的文件名。"""
    suffix = ".strm"
    # 每个中文字符 3 字节，余数用 ASCII 'a' 补齐
    prefix_bytes = prefix.encode("utf-8")
    suffix_bytes = suffix.encode("utf-8")
    rem = target_bytes - len(prefix_bytes) - len(suffix_bytes)
    assert rem > 0
    cjk_count = (rem // 3) - 1
    ascii_pad = rem - (cjk_count * 3)
    name = f"{prefix}{'剧' * cjk_count}{'a' * ascii_pad}{suffix}"
    assert len(name.encode("utf-8")) == target_bytes
    return name


def test_linux_255b_name_max_atomic_write_no_enametoolong(tmp_path: Path):
    """场景 1（P1-R3 / M-15）：精确 240B / 250B UTF-8 文件名原子写盘零 ENAMETOOLONG + 400B 路径截断真实落盘。"""
    from app.services import dl302_strm
    from app.services.dl302_strm_parts import incremental_ops, streaming_writer

    # 1) 240B 与 250B 文件名（旧 {name}.tmp.{pid}.{tid} 必在 Linux NAME_MAX=255 处报 Errno 36 ENAMETOOLONG）
    for target_len, writer_fn, label in [
        (240, streaming_writer._atomic_write_text, "sw240"),
        (250, streaming_writer._atomic_write_text, "sw250"),
        (240, incremental_ops._atomic_write_text, "inc240"),
        (250, incremental_ops._atomic_write_text, "inc250"),
    ]:
        sub = tmp_path / label
        sub.mkdir(parents=True, exist_ok=True)
        fname = _make_exact_utf8_strm_name(target_len, prefix=f"测{label}")
        target = sub / fname
        payload = f"http://127.0.0.1:5115/dl2/115/{label}.mkv\n"
        writer_fn(target, payload)

        assert target.exists() and target.is_file()
        assert target.read_text(encoding="utf-8") == payload
        leftovers = [p.name for p in sub.iterdir() if p.name.startswith(".strmtmp.")]
        assert leftovers == [], f"Unexpected leftover tmp files: {leftovers}"

    # 2) 超长 400B 多语种路径经 _truncate_component_utf8 与 _safe_strm_path_parts 截断后可真实落盘且主干一致
    long_dir_raw = "超长剧集目录_" + ("电影日本語🎬" * 24)
    long_stem_raw = "超长分集名称_" + ("剧集标题テスト" * 22)
    long_strm_raw = f"{long_stem_raw}.strm"
    long_sub_raw = f"{long_stem_raw}.chs.ass"
    assert len(long_dir_raw.encode("utf-8")) > 350
    assert len(long_strm_raw.encode("utf-8")) > 350

    safe_parts = dl302_strm._safe_strm_path_parts([long_dir_raw, long_strm_raw])
    assert len(safe_parts) == 2
    for seg in safe_parts:
        assert len(seg.encode("utf-8")) <= 240

    trunc_strm = dl302_strm._truncate_component_utf8(long_strm_raw)
    trunc_sub = dl302_strm._truncate_component_utf8(long_sub_raw)
    assert len(trunc_strm.encode("utf-8")) <= 240
    assert len(trunc_sub.encode("utf-8")) <= 240
    assert trunc_strm.endswith(".strm")
    assert trunc_sub.endswith(".chs.ass")
    assert trunc_strm[:-5] == trunc_sub[:-8], "Shared stem mismatch after UTF-8 truncation"

    real_file = tmp_path / "trunc_real" / safe_parts[0] / safe_parts[1]
    streaming_writer._atomic_write_text(real_file, "http://127.0.0.1:5115/dl2/115/trunc.mkv\n")
    assert real_file.exists()
    assert real_file.read_text(encoding="utf-8") == "http://127.0.0.1:5115/dl2/115/trunc.mkv\n"


def test_linux_symlink_parent_and_leaf_blocked(tmp_path: Path):
    """场景 2：真实 os.symlink 中间父目录软链与叶节点软链均被 _has_symlink_component 与 iter_safe_strm_files 阻断。"""
    from app.services.dl302_strm_parts.audit import iter_safe_strm_files
    from app.services.dl302_strm_parts.streaming_writer import _has_symlink_component

    strm_root = tmp_path / "strm_root"
    outside = tmp_path / "outside"
    (strm_root / "real_dir").mkdir(parents=True)
    outside.mkdir(parents=True)

    (outside / "secret.strm").write_text("http://example.com/secret.mkv\n", encoding="utf-8")
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    (strm_root / "real_dir" / "normal.strm").write_text("http://example.com/normal.mkv\n", encoding="utf-8")

    # 中间父目录软链与叶节点软链
    os.symlink(outside, strm_root / "linked_dir")
    os.symlink(outside / "secret.strm", strm_root / "real_dir" / "evil.strm")

    assert _has_symlink_component(strm_root, strm_root / "linked_dir" / "a.strm") is True
    assert _has_symlink_component(strm_root, strm_root / "real_dir" / "evil.strm") is True
    assert _has_symlink_component(strm_root, strm_root / "real_dir" / "normal.strm") is False

    discovered = [rel for _, rel in iter_safe_strm_files(strm_root)]
    assert discovered == ["real_dir/normal.strm"]
    assert all("secret.strm" not in r and "evil.strm" not in r and "linked_dir" not in r for r in discovered)


def test_linux_atomic_write_concurrent_failure_no_ebadf_no_tmp_leak(tmp_path: Path):
    """场景 3（P2-0.1）：多线程并发原子写含写阶段异常注入，严禁双关 FD（零 EBADF）且零 `.strmtmp.*` 残留。"""
    from app.services.dl302_strm_parts import incremental_ops, streaming_writer

    writers = (streaming_writer._atomic_write_text, incremental_ops._atomic_write_text)

    def _task(idx: int) -> str:
        writer = writers[(idx // 2) % 2]
        target = tmp_path / f"f_{idx:03d}.strm"
        if idx % 2 == 1:
            # 注入孤立 UTF-16 代理字符，使 fh.write(text) 在 os.fdopen 接管 fd 后抛 UnicodeEncodeError
            try:
                writer(target, "bad_surrogate_\ud800_payload")
            except UnicodeEncodeError:
                return "expected_encode_error"
            except OSError as exc:
                if exc.errno == errno.EBADF:
                    pytest.fail(f"Double-close EBADF detected on concurrent write idx={idx}: {exc}")
                raise
            pytest.fail(f"Expected UnicodeEncodeError for idx={idx}")
        else:
            content = f"http://127.0.0.1:5115/dl2/115/ok_{idx}.mkv\n"
            writer(target, content)
            assert target.read_text(encoding="utf-8") == content
            return "ok"

    with ThreadPoolExecutor(max_workers=16) as pool:
        outcomes = list(pool.map(_task, range(96)))

    assert outcomes.count("ok") == 48
    assert outcomes.count("expected_encode_error") == 48
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".strmtmp.")]
    assert leftovers == [], f"Leaked temporary files after concurrent failures: {leftovers}"


def test_linux_shell_scripts_lf_and_sh_syntax():
    """场景 4：核心 Shell 脚本必须纯 LF、无 UTF-8 BOM 且全部通过真实 `sh -n` 语法检查。"""
    scripts = [
        REPO_FORK / "docker-entrypoint.sh",
        REPO_FORK / "migrate-to-mysql.sh",
        REPO_FORK / "scripts" / "run_tests.sh",
        REPO_FORK / "scripts" / "deploy.sh",
    ]
    for script in scripts:
        assert script.exists(), f"Missing shell script: {script}"
        raw = script.read_bytes()
        assert b"\r\n" not in raw, f"CRLF detected in {script}"
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM detected in {script}"
        proc = subprocess.run(
            ["sh", "-n", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"sh -n failed for {script}:\n{proc.stderr}"
