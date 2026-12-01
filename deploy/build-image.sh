#!/usr/bin/env sh
# =============================================================================
# cloudautostrm Docker 镜像构建与导出脚本（在 Linux / NAS / Docker 主机执行）
#
# 用法：
#   ./build-image.sh                       # 默认构建本机架构 cloudautostrm:latest
#   ./build-image.sh --arch arm64          # 指定架构 (amd64 / arm64)
#   ./build-image.sh --tag v2.0.0          # 指定标签（同时打 latest）
#   ./build-image.sh --export              # 构建后额外导出 cloudautostrm-<tag>-<arch>.tar.gz
#   ./build-image.sh --from-tar            # 直接使用同目录 cloudautostrm-build-context.tar.gz 构建
# =============================================================================
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
FORK_DIR="${FORK_DIR:-$(cd "$SCRIPT_DIR/.." 2>/dev/null && pwd || true)}"
TAR_CONTEXT="$SCRIPT_DIR/cloudautostrm-build-context.tar.gz"

IMAGE_NAME="${IMAGE_NAME:-cloudautostrm}"
IMAGE_TAG="${IMAGE_TAG:-v2.37.14}"
BUILD_SHA="${BUILD_SHA:-cloudautostrm-full}"
DO_EXPORT=0
FROM_TAR=0

# 自动识别当前宿主机架构
UNAME_ARCH="$(uname -m 2>/dev/null || echo x86_64)"
case "$UNAME_ARCH" in
  x86_64|amd64) TARGETARCH="amd64" ;;
  aarch64|arm64) TARGETARCH="arm64" ;;
  *) TARGETARCH="amd64" ;;
esac

while [ "$#" -gt 0 ]; do
  case "$1" in
    --arch)
      TARGETARCH="$2"; shift 2 ;;
    --tag)
      IMAGE_TAG="$2"; shift 2 ;;
    --name)
      IMAGE_NAME="$2"; shift 2 ;;
    --export)
      DO_EXPORT=1; shift ;;
    --from-tar)
      FROM_TAR=1; shift ;;
    -h|--help)
      sed -n '2,12p' "$0"
      exit 0 ;;
    *)
      echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

if ! command -v docker >/dev/null 2>&1; then
  echo "[FATAL] 未检测到 docker 命令，请在已安装 Docker 的 Linux/NAS 或 Docker Desktop 环境中执行。" >&2
  exit 1
fi

if [ "$FROM_TAR" -eq 0 ] && [ -d "$FORK_DIR" ] && [ -f "$FORK_DIR/Dockerfile" ]; then
  if command -v python3 >/dev/null 2>&1 && [ -f "$FORK_DIR/backend/scripts/check_static_f823.py" ]; then
    echo "==> 执行静态防回归检查 (F823 局部变量遮蔽)..."
    python3 "$FORK_DIR/backend/scripts/check_static_f823.py" "$FORK_DIR/backend/app"
  fi
  if command -v git >/dev/null 2>&1 && [ -d "$FORK_DIR/.git" ]; then
    BUILD_SHA="$(git -C "$FORK_DIR" rev-parse --short HEAD 2>/dev/null || echo "$BUILD_SHA")"
  fi
  echo "==> 使用源码目录构建: $FORK_DIR"
  echo "==> 镜像: ${IMAGE_NAME}:${IMAGE_TAG} (TARGETARCH=${TARGETARCH}, BUILD_SHA=${BUILD_SHA})"
  docker build \
    --build-arg "TARGETARCH=${TARGETARCH}" \
    --build-arg "BUILD_SHA=${BUILD_SHA}" \
    --build-arg "BUILD_TAG=${IMAGE_TAG}" \
    -t "${IMAGE_NAME}:${IMAGE_TAG}" \
    "$FORK_DIR"
elif [ -f "$TAR_CONTEXT" ]; then
  echo "==> 使用打包上下文构建: $TAR_CONTEXT"
  echo "==> 镜像: ${IMAGE_NAME}:${IMAGE_TAG} (TARGETARCH=${TARGETARCH}, BUILD_SHA=${BUILD_SHA})"
  docker build \
    --build-arg "TARGETARCH=${TARGETARCH}" \
    --build-arg "BUILD_SHA=${BUILD_SHA}" \
    --build-arg "BUILD_TAG=${IMAGE_TAG}" \
    -t "${IMAGE_NAME}:${IMAGE_TAG}" \
    - < "$TAR_CONTEXT"
else
  echo "[FATAL] 未找到源码目录 ($FORK_DIR) 或构建包 ($TAR_CONTEXT)" >&2
  exit 1
fi

if [ "$IMAGE_TAG" != "latest" ]; then
  docker tag "${IMAGE_NAME}:${IMAGE_TAG}" "${IMAGE_NAME}:latest"
fi

echo "==> 镜像构建完成:"
docker images "${IMAGE_NAME}" --format "table {{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.Size}}"

if [ "$DO_EXPORT" -eq 1 ]; then
  OUT_FILE="${SCRIPT_DIR}/${IMAGE_NAME}-${IMAGE_TAG}-${TARGETARCH}.tar.gz"
  echo "==> 导出离线镜像包: ${OUT_FILE}"
  docker save "${IMAGE_NAME}:${IMAGE_TAG}" | gzip -c > "${OUT_FILE}"
  ls -lh "${OUT_FILE}"
  echo "==> 目标机器导入命令: gunzip -c $(basename "${OUT_FILE}") | docker load"
fi
