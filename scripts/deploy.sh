#!/usr/bin/env sh
# =============================================================================
# F-147: cloudautostrm 一键防错部署脚本
#
# 用法：
#   sh scripts/deploy.sh v2.23.0
#
# 可选环境变量：
#   COMPOSE_FILE   默认 cloudautostrm.compose.yaml
#   BUILD_SCRIPT   默认自动探测 src/build-image.sh -> ./build-image.sh -> ../build-image.sh
#   IMAGE_NAME     默认 cloudautostrm
#   HEALTH_URL     默认 http://127.0.0.1:5116/api/health
#   HEALTH_TIMEOUT 默认 120（秒）
#   USE_SUDO       默认非 root 自动加 sudo；设为 0 可禁用 sudo
# =============================================================================
set -eu

if [ "$#" -lt 1 ] || [ -z "${1:-}" ]; then
  echo "用法: sh $0 <目标版本，如 v2.23.0>" >&2
  exit 2
fi

TARGET_TAG="$1"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
IMAGE_NAME="${IMAGE_NAME:-cloudautostrm}"
COMPOSE_FILE="${COMPOSE_FILE:-cloudautostrm.compose.yaml}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:5116/api/health}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-120}"

if [ "${USE_SUDO:-auto}" = "0" ] || [ "$(id -u)" -eq 0 ]; then
  SUDO=""
else
  SUDO="sudo"
fi

# 自动探测 build-image.sh 位置
if [ -n "${BUILD_SCRIPT:-}" ]; then
  RESOLVED_BUILD_SCRIPT="$BUILD_SCRIPT"
elif [ -f "src/build-image.sh" ]; then
  RESOLVED_BUILD_SCRIPT="src/build-image.sh"
elif [ -f "./build-image.sh" ]; then
  RESOLVED_BUILD_SCRIPT="./build-image.sh"
elif [ -f "$SCRIPT_DIR/../build-image.sh" ]; then
  RESOLVED_BUILD_SCRIPT="$SCRIPT_DIR/../build-image.sh"
else
  echo "[FATAL] 未找到 build-image.sh，请设置 BUILD_SCRIPT 环境变量或在部署根目录执行。" >&2
  exit 1
fi

echo "==> [1/4] 构建镜像 ${IMAGE_NAME}:${TARGET_TAG}（构建脚本: ${RESOLVED_BUILD_SCRIPT}）"
$SUDO env IMAGE_TAG="$TARGET_TAG" sh "$RESOLVED_BUILD_SCRIPT" --from-tar --tag "$TARGET_TAG"

echo "==> [2/4] 校验镜像内 APP_VERSION 是否等于 ${TARGET_TAG}"
VERSION_LINE="$($SUDO docker run --rm --entrypoint sh "${IMAGE_NAME}:${TARGET_TAG}" -c 'grep APP_VERSION /app/backend/app/core/version.py' || true)"
ACTUAL_VERSION="$(printf '%s\n' "$VERSION_LINE" | sed -n 's/.*APP_VERSION[[:space:]]*=[[:space:]]*["'\'']\([^"'\'']*\)["'\''].*/\1/p' | head -n 1)"
if [ "$ACTUAL_VERSION" != "$TARGET_TAG" ]; then
  echo "[FATAL] 镜像版本断言失败！期望=${TARGET_TAG}，实际=${ACTUAL_VERSION:-<空>}（原始行: ${VERSION_LINE:-<无>}）" >&2
  echo "[HINT] 请确认构建包 cloudautostrm-build-context.tar.gz 已更新为 ${TARGET_TAG}，本次已中止部署，不会重启容器。" >&2
  exit 1
fi
echo "    校验通过: APP_VERSION=${ACTUAL_VERSION}"

# 确保 :latest 同步指向刚校验通过的目标镜像，防止 compose 引用 :latest 启动旧镜像
if [ "$TARGET_TAG" != "latest" ]; then
  $SUDO docker tag "${IMAGE_NAME}:${TARGET_TAG}" "${IMAGE_NAME}:latest"
fi

echo "==> [3/4] 重建并启动容器（compose: ${COMPOSE_FILE}）"
$SUDO docker compose -f "$COMPOSE_FILE" up -d --force-recreate

echo "==> [4/4] 轮询健康检查 ${HEALTH_URL}，等待 build_tag == ${TARGET_TAG}（超时 ${HEALTH_TIMEOUT}s）"
DEADLINE=$(( $(date +%s) + HEALTH_TIMEOUT ))
LAST_BODY=""
LAST_TAG=""
while [ "$(date +%s)" -le "$DEADLINE" ]; do
  LAST_BODY="$(curl -fsS --max-time 5 "$HEALTH_URL" 2>/dev/null || true)"
  if [ -n "$LAST_BODY" ]; then
    LAST_TAG="$(printf '%s' "$LAST_BODY" | sed -n 's/.*"build_tag"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1)"
    if [ "$LAST_TAG" = "$TARGET_TAG" ]; then
      echo "==> 部署成功！健康检查已就绪: build_tag=${LAST_TAG}"
      exit 0
    fi
  fi
  sleep 2
done

echo "[FATAL] 健康检查超时（${HEALTH_TIMEOUT}s），未能确认 build_tag == ${TARGET_TAG}（最近返回 build_tag=${LAST_TAG:-<无>}）" >&2
echo "--- 当前容器 ImageID ---" >&2
for cid in $($SUDO docker compose -f "$COMPOSE_FILE" ps -q 2>/dev/null || true); do
  $SUDO docker inspect --format '{{.Name}}  ImageID={{.Image}}  ConfigImage={{.Config.Image}}  Status={{.State.Status}}' "$cid" >&2 || true
done
echo "--- 本地镜像列表 ---" >&2
$SUDO docker images | grep "$IMAGE_NAME" >&2 || true
exit 1
