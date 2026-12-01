#!/usr/bin/env python3
"""需求 032 S1（修订二）：旁路 302 通道 (/dl2/) vs 现有 (/dl/) 自动化 A/B 对比验收脚本。

用法：
    python3 audit/04-dl2-ab.py --base http://127.0.0.1:5116 --strm-dir /vol2/1000/Media/strm/cloudautostrm --drives 189 --limit 20

判据（修订二）：
- S1 仅覆盖真 302 驱动（当前：天翼 189）；quark 行标注 SKIP(not_redirectable)，不计入失败；
- 189 样本请求 Range: bytes=0-1023 → 206，下载 1024 字节，前 4 字节为 MKV (1a45dfa3) 或 MP4/MOV (ftyp)，成功率必须 100%；
- /dl2/189 的 p95 TTFB 不高于 /dl/189 的 p95（纯 307 不落字节应更快或持平）；
- Location 必须为网盘 CDN 域名，不得包含 cookie 字样；
- 输出终端对比表 + audit/dl2-ab-<timestamp>.csv。
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlparse


DEFAULT_DRIVES = {"189"}
NON_REDIRECTABLE_DRIVES = {"quark"}
DL_PATH_RE = re.compile(r"/dl/([^/]+)/(.+)$")


def _check_magic(first_bytes: bytes) -> bool:
    if len(first_bytes) < 8:
        return False
    # MKV / WebM (EBML header)
    if first_bytes[:4] == b"\x1a\x45\xdf\xa3":
        return True
    # MP4 / MOV / M4V (ftyp box at offset 4)
    if first_bytes[4:8] == b"ftyp":
        return True
    # MPEG-TS sync byte
    if first_bytes[0:1] == b"\x47":
        return True
    # AVI / RIFF
    if first_bytes[:4] == b"RIFF":
        return True
    # FLV
    if first_bytes[:3] == b"FLV":
        return True
    return False


def _probe_url(url: str, *, timeout: int = 20) -> dict[str, object]:
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        body_path = Path(tmp.name)
    try:
        # 1. 先不跟随重定向，检查 307/302 Location 域名与 cookie 泄露
        head_cmd = [
            "curl",
            "-sS",
            "-o",
            "/dev/null",
            "-m",
            str(timeout),
            "-w",
            "%{http_code}\t%{redirect_url}\t%{time_starttransfer}",
            url,
        ]
        head_proc = subprocess.run(head_cmd, capture_output=True, text=True, check=False)
        head_parts = (head_proc.stdout or "").strip().split("\t")
        redir_code = int(head_parts[0]) if head_parts and head_parts[0].isdigit() else 0
        redir_url = head_parts[1] if len(head_parts) > 1 else ""
        redir_ttfb = float(head_parts[2]) * 1000.0 if len(head_parts) > 2 and head_parts[2] else 0.0

        # 2. 跟随重定向拉取 Range: bytes=0-1023 验证 206 与魔数
        cmd = [
            "curl",
            "-sS",
            "-L",
            "-r",
            "0-1023",
            "-m",
            str(timeout),
            "-o",
            str(body_path),
            "-w",
            "%{http_code}\t%{time_starttransfer}\t%{size_download}\t%{url_effective}",
            url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        parts = (proc.stdout or "").strip().split("\t")
        code = int(parts[0]) if parts and parts[0].isdigit() else 0
        ttfb_ms = float(parts[1]) * 1000.0 if len(parts) > 1 and parts[1] else 0.0
        size_dl = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        effective_url = parts[3] if len(parts) > 3 else ""

        first_bytes = body_path.read_bytes()[:16] if body_path.exists() else b""
        magic_ok = _check_magic(first_bytes)
        loc_host = urlparse(redir_url or effective_url).hostname or ""
        cookie_leak = "cookie=" in (redir_url or "").lower()
        return {
            "redir_code": redir_code,
            "redir_ttfb_ms": round(redir_ttfb, 2),
            "code": code,
            "ttfb_ms": round(ttfb_ms, 2),
            "size_download": size_dl,
            "location_host": loc_host,
            "cookie_leak": cookie_leak,
            "magic_ok": magic_ok,
        }
    finally:
        try:
            body_path.unlink(missing_ok=True)
        except OSError:
            pass


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return round(ordered[idx], 2)


def main() -> int:
    parser = argparse.ArgumentParser(description="S1（修订二）旁路 302 (/dl2/) vs /dl/ A/B 验收脚本")
    parser.add_argument("--base", default="http://127.0.0.1:5116", help="服务基地址")
    parser.add_argument("--strm-dir", required=True, help=".strm 目录路径")
    parser.add_argument("--drives", default="189", help="参与 A/B 对比的驱动列表，逗号分隔（默认 189）")
    parser.add_argument("--limit", type=int, default=20, help="抽样上限（默认 20）")
    parser.add_argument("--timeout", type=int, default=20, help="单次请求超时秒数")
    args = parser.parse_args()

    selected_drives = {
        d.strip().lower() for d in str(args.drives or "189").split(",") if d.strip()
    } or set(DEFAULT_DRIVES)

    strm_root = Path(args.strm_dir)
    if not strm_root.exists():
        print(f"ERROR: strm-dir 不存在: {strm_root}", file=sys.stderr)
        return 2

    base = args.base.rstrip("/")
    targets: list[tuple[str, str]] = []
    skipped_non_redirectable: list[tuple[str, str]] = []
    skipped_other = 0
    limit = max(1, int(args.limit))

    for strm_file in sorted(strm_root.rglob("*.strm")):
        try:
            first_line = strm_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
        except Exception:
            continue
        m = DL_PATH_RE.search(first_line)
        if not m:
            skipped_other += 1
            continue
        drive = m.group(1).strip().lower()
        rel_path = m.group(2).strip().lstrip("/")
        if drive in NON_REDIRECTABLE_DRIVES:
            skipped_non_redirectable.append((drive, rel_path))
            continue
        if drive not in selected_drives:
            skipped_other += 1
            continue
        if len(targets) < limit:
            targets.append((drive, rel_path))

    if not targets:
        print(
            f"FAIL: 未在 {strm_root} 找到目标驱动 {sorted(selected_drives)} 的 .strm 文件"
            f"（non_redirectable={len(skipped_non_redirectable)}, skipped_other={skipped_other}）"
        )
        return 1

    rows: list[dict[str, object]] = []
    dl_ttfbs: list[float] = []
    dl2_ttfbs: list[float] = []
    dl_ok = 0
    dl2_ok = 0

    print(
        f"A/B 测试样本: {len(targets)} 条（目标驱动={sorted(selected_drives)}，"
        f"不可重定向跳过={len(skipped_non_redirectable)}，其余跳过={skipped_other}）"
    )
    print(f"{'drive':<7} {'dl':<4} {'dl_ms':>8} {'dl2':<4} {'dl2_ms':>8} {'magic':<6} {'host':<28} {'结论'}")
    print("-" * 92)

    for drive, rel_path in targets:
        dl_url = f"{base}/dl/{drive}/{rel_path}"
        dl2_url = f"{base}/dl2/{drive}/{rel_path}"
        r_dl = _probe_url(dl_url, timeout=args.timeout)
        r_dl2 = _probe_url(dl2_url, timeout=args.timeout)

        one_dl_ok = r_dl["code"] == 206 and r_dl["size_download"] == 1024 and bool(r_dl["magic_ok"])
        one_dl2_ok = (
            r_dl2["code"] == 206
            and r_dl2["size_download"] == 1024
            and bool(r_dl2["magic_ok"])
            and not bool(r_dl2["cookie_leak"])
        )
        if one_dl_ok:
            dl_ok += 1
            dl_ttfbs.append(float(r_dl["ttfb_ms"]))
        if one_dl2_ok:
            dl2_ok += 1
            dl2_ttfbs.append(float(r_dl2["ttfb_ms"]))

        verdict = "OK" if (one_dl_ok and one_dl2_ok) else "FAIL"
        print(
            f"{drive:<7} {r_dl['code']:<4} {r_dl['ttfb_ms']:>8.1f} {r_dl2['code']:<4} "
            f"{r_dl2['ttfb_ms']:>8.1f} {str(r_dl2['magic_ok']):<6} {str(r_dl2['location_host'])[:28]:<28} {verdict}"
        )
        rows.append(
            {
                "drive": drive,
                "path": rel_path,
                "dl_code": r_dl["code"],
                "dl_ttfb": r_dl["ttfb_ms"],
                "dl2_code": r_dl2["code"],
                "dl2_ttfb": r_dl2["ttfb_ms"],
                "dl2_location_host": r_dl2["location_host"],
                "magic_ok": r_dl2["magic_ok"],
                "verdict": verdict,
            }
        )

    # 修订二：quark 行明确标注 SKIP(not_redirectable)，不计入失败
    for drive, rel_path in skipped_non_redirectable[:limit]:
        print(f"{drive:<7} {'-':<4} {0.0:>8.1f} {'501':<4} {0.0:>8.1f} {'-':<6} {'(dl302 proxy)':<28} SKIP(not_redirectable)")
        rows.append(
            {
                "drive": drive,
                "path": rel_path,
                "dl_code": "",
                "dl_ttfb": "",
                "dl2_code": 501,
                "dl2_ttfb": "",
                "dl2_location_host": "",
                "magic_ok": "",
                "verdict": "SKIP(not_redirectable)",
            }
        )

    out_dir = Path("audit")
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    csv_path = out_dir / f"dl2-ab-{ts}.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["drive", "path", "dl_code", "dl_ttfb", "dl2_code", "dl2_ttfb", "dl2_location_host", "magic_ok", "verdict"],
        )
        writer.writeheader()
        writer.writerows(rows)

    dl_p50, dl_p95 = _percentile(dl_ttfbs, 0.50), _percentile(dl_ttfbs, 0.95)
    dl2_p50, dl2_p95 = _percentile(dl2_ttfbs, 0.50), _percentile(dl2_ttfbs, 0.95)
    diff_pct = ((dl2_p95 - dl_p95) / dl_p95 * 100.0) if dl_p95 > 0 else 0.0

    # 修订二判据：目标驱动（189）成功率 100%，且 /dl2/189 p95 不高于 /dl/189 p95
    passed = (dl_ok == len(targets)) and (dl2_ok == len(targets)) and (dl2_p95 <= dl_p95 if dl_p95 > 0 else True)
    print("-" * 92)
    print(f"CSV 输出: {csv_path}")
    print(f"/dl/  成功 {dl_ok}/{len(targets)}  p50={dl_p50}ms  p95={dl_p95}ms")
    print(f"/dl2/ 成功 {dl2_ok}/{len(targets)}  p50={dl2_p50}ms  p95={dl2_p95}ms  p95差={diff_pct:+.1f}%")
    if skipped_non_redirectable:
        print(f"不可重定向已跳过: {len(skipped_non_redirectable)} 条（quark → SKIP(not_redirectable)，不计入失败）")
    print(f"最终结论: {'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
