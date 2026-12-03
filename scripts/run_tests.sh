#!/usr/bin/env sh
# =============================================================================
# cloudautostrm 发布前四道门禁脚本（T1 / T17）
# 串行执行：0) 独立临时数据目录 + Alembic 建表  1) 后端 pytest  2) F823 静态检查  3) 静默 except 基线  4) 前端类型检查与构建
# =============================================================================
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PY_BIN="${PYTHON:-python3}"

export APP_DATA_DIR="${APP_DATA_DIR:-$(mktemp -d)}"
export SQLITE_PATH="${SQLITE_PATH:-$APP_DATA_DIR/app.db}"
export XXM_TESTING=1
mkdir -p "$APP_DATA_DIR"

echo "==> [0/4] Bootstrap isolated test DB (APP_DATA_DIR=$APP_DATA_DIR)"
(cd "$ROOT_DIR/backend" && "$PY_BIN" -m alembic upgrade head)

echo "==> [1/4] Backend pytest"
(cd "$ROOT_DIR/backend" && "$PY_BIN" -m pytest -q)

echo "==> [2/4] Static check (F823/F821 + datetime + error_catalog + cross_module_calls + architecture_bounds)"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_static_f823.py" "$ROOT_DIR/backend/app"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_error_catalog.py" "$ROOT_DIR/backend/app"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_cross_module_calls.py" "$ROOT_DIR/backend/app"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_architecture_bounds.py" "$ROOT_DIR/backend/app"

echo "==> [3/4] Silent except baseline check"
"$PY_BIN" "$ROOT_DIR/backend/scripts/check_swallow.py" --baseline

echo "==> [4/4] Frontend type-check & build"
pnpm --dir "$ROOT_DIR/frontend" build

echo "==> ALL GATES PASSED (APP_DATA_DIR=$APP_DATA_DIR)"
