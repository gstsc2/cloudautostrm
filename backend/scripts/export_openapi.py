"""T12: 导出静态 OpenAPI JSON 快照供前端离线生成 TypeScript 类型（不依赖线上服务）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile

# 在独立临时数据目录中加载应用，避免写脏仓库内 backend/data/secrets.json
_tmp_dir = tempfile.mkdtemp(prefix="cloudautostrm_openapi_")
os.environ.setdefault("APP_DATA_DIR", _tmp_dir)
os.environ.setdefault("SQLITE_PATH", str(Path(_tmp_dir) / "openapi.db"))
os.environ.setdefault("XXM_TESTING", "1")
os.environ.setdefault("SCHEDULER_ENABLED", "false")

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.main import app  # noqa: E402


def main() -> int:
    out_path = (
        Path(sys.argv[1]).resolve()
        if len(sys.argv) > 1
        else (BACKEND_DIR.parent / "frontend" / "openapi.json").resolve()
    )
    schema = app.openapi()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"OPENAPI_EXPORTED path={out_path} paths={len(schema.get('paths') or {})}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
