"""F-057 CLI 兜底脚本：批量原地替换 .strm 文件的播放地址前缀（不读缓存、不动 manifest）。

用法：
  python -m app.scripts.rewrite_strm_prefix --new http://192.168.9.200:5116 [--old http://192.168.9.117:5116] [--root /strm] [--apply] [--no-backup] [--apply-config]
"""

from __future__ import annotations

import argparse
import json
import sys

from app.db.session import SessionLocal
from app.services.dl302_strm import rewrite_strm_prefix


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="批量原地替换 .strm 文件首行播放地址前缀（默认 dry-run）")
    parser.add_argument("--new", required=True, dest="new_prefix", help="新地址前缀，如 http://192.168.9.200:5116")
    parser.add_argument("--old", default=None, dest="old_prefix", help="可选：只替换匹配该旧前缀的 .strm")
    parser.add_argument("--root", default=None, dest="root_dir", help="可选：STRM 根目录（默认读配置）")
    parser.add_argument("--apply", action="store_true", help="实际写盘（不加此参数默认仅 dry-run 预览）")
    parser.add_argument("--no-backup", action="store_true", help="写盘前不生成 ZIP 备份")
    parser.add_argument("--apply-config", action="store_true", help="同时将新前缀写回 dl302 strm_prefix_url 配置")
    args = parser.parse_args(argv)

    with SessionLocal() as db:
        result = rewrite_strm_prefix(
            db,
            new_prefix=args.new_prefix,
            old_prefix=args.old_prefix,
            root_dir=args.root_dir,
            dry_run=not args.apply,
            backup=not args.no_backup,
            apply_to_config=bool(args.apply_config),
        )
        db.commit()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
