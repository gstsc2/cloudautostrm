# ---------- frontend build ----------
FROM --platform=$BUILDPLATFORM node:22-alpine AS frontend-builder
ARG NPM_REGISTRY=https://registry.npmmirror.com
ARG PNPM_VERSION=9.15.9
ENV COREPACK_NPM_REGISTRY=${NPM_REGISTRY}
WORKDIR /fe
RUN npm config set registry ${NPM_REGISTRY} \
    && npm install -g pnpm@${PNPM_VERSION} --fetch-retries 5 --fetch-retry-mintimeout 20000 \
    && pnpm config set registry ${NPM_REGISTRY}
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml /fe/
RUN pnpm install --frozen-lockfile
COPY frontend/ /fe/
RUN pnpm build

# ---------- backend deps (pure OSS shell, zero proprietary core files) ----------
FROM python:3.13-alpine AS backend-builder
ARG APK_MIRROR=mirrors.tuna.tsinghua.edu.cn
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN cp /etc/apk/repositories /etc/apk/repositories.orig && (( \
      sed -E "s#https?://(dl-)?cdn\.alpinelinux\.org(/alpine)?/#https://${APK_MIRROR}/alpine/#g" /etc/apk/repositories.orig > /etc/apk/repositories \
      && apk add --no-cache build-base libffi-dev openssl-dev \
    ) || ( \
      sed -E "s#https?://(dl-)?cdn\.alpinelinux\.org(/alpine)?/#https://mirrors.aliyun.com/alpine/#g" /etc/apk/repositories.orig > /etc/apk/repositories \
      && apk add --no-cache build-base libffi-dev openssl-dev \
    ) || ( \
      sed -E "s#https?://(dl-)?cdn\.alpinelinux\.org(/alpine)?/#https://dl-cdn.alpinelinux.org/alpine/#g" /etc/apk/repositories.orig > /etc/apk/repositories \
      && apk add --no-cache build-base libffi-dev openssl-dev \
    )) && rm -f /etc/apk/repositories.orig
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir --timeout 120 --retries 10 -i ${PIP_INDEX_URL} -r /app/backend/requirements.txt \
    || pip install --no-cache-dir --timeout 120 --retries 10 -i https://mirrors.aliyun.com/pypi/simple/ -r /app/backend/requirements.txt \
    || pip install --no-cache-dir --timeout 120 --retries 10 -i https://pypi.org/simple -r /app/backend/requirements.txt
COPY backend/ /app/backend/
# 显式物理剥离全部专有核心后端服务目录/模块及 4 个路由薄壳（私有仓直接构建同样零核心残留，公开仓下亦安全幂等）
RUN rm -rf \
    /app/core \
    /app/core-go \
    /app/backend/app/services/dl2_redirect.py \
    /app/backend/app/services/dl2_redirect_parts \
    /app/backend/app/services/dl2_playback_probe.py \
    /app/backend/app/services/native_cas.py \
    /app/backend/app/services/native_cas \
    /app/backend/app/services/cas_rapid_upload.py \
    /app/backend/app/services/edge_gateway.py \
    /app/backend/app/services/edge_gateway \
    /app/backend/app/services/edge_gateway_handlers.py \
    /app/license-server \
    /app/backend/app/services/pro_engine \
    /app/backend/app/services/playback_replica \
    /app/backend/app/services/uds_control_service.py \
    /app/backend/app/api/routes/dl2.py \
    /app/backend/app/api/routes/dl2_edge.py \
    /app/backend/app/api/routes/dl2_probe.py \
    /app/backend/app/api/routes/uds_control.py

# ---------- runtime (pure OSS single-process control plane + nginx :5115) ----------
FROM python:3.13-alpine AS runtime
ARG APK_MIRROR=mirrors.tuna.tsinghua.edu.cn
ENV TZ=Asia/Shanghai \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN cp /etc/apk/repositories /etc/apk/repositories.orig && (( \
      sed -E "s#https?://(dl-)?cdn\.alpinelinux\.org(/alpine)?/#https://${APK_MIRROR}/alpine/#g" /etc/apk/repositories.orig > /etc/apk/repositories \
      && apk add --no-cache nginx nginx-mod-http-headers-more supervisor su-exec tzdata ca-certificates libffi openssl exiftool mkvtoolnix ffmpeg \
    ) || ( \
      sed -E "s#https?://(dl-)?cdn\.alpinelinux\.org(/alpine)?/#https://mirrors.aliyun.com/alpine/#g" /etc/apk/repositories.orig > /etc/apk/repositories \
      && apk add --no-cache nginx nginx-mod-http-headers-more supervisor su-exec tzdata ca-certificates libffi openssl exiftool mkvtoolnix ffmpeg \
    ) || ( \
      sed -E "s#https?://(dl-)?cdn\.alpinelinux\.org(/alpine)?/#https://dl-cdn.alpinelinux.org/alpine/#g" /etc/apk/repositories.orig > /etc/apk/repositories \
      && apk add --no-cache nginx nginx-mod-http-headers-more supervisor su-exec tzdata ca-certificates libffi openssl exiftool mkvtoolnix ffmpeg \
    )) && rm -f /etc/apk/repositories.orig \
    && ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && mkdir -p /run/nginx /var/log/supervisor /app/backend/data /app/backend/data/backups \
    && chmod 700 /app/backend/data /app/backend/data/backups

ARG BUILD_SHA=local
ARG BUILD_TAG=v3.5.0
LABEL org.opencontainers.image.title="cloudautostrm-oss" \
      org.opencontainers.image.description="cloudautostrm 开源控制面外壳（不含专有核心数据面）" \
      org.opencontainers.image.revision="$BUILD_SHA" \
      org.opencontainers.image.version="$BUILD_TAG"
ENV BUILD_SHA=$BUILD_SHA \
    BUILD_TAG=$BUILD_TAG

COPY --from=backend-builder /usr/local /usr/local
COPY --from=backend-builder /app/backend /app/backend
COPY --from=frontend-builder /fe/dist /usr/share/nginx/html

COPY default /etc/nginx/http.d/default.conf
COPY migrate-to-mysql.sh /app/migrate-to-mysql.sh
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod 755 /app/migrate-to-mysql.sh /app/docker-entrypoint.sh

RUN printf '%s\n' \
    '[unix_http_server]' \
    'file=/run/supervisor.sock' \
    'chmod=0700' \
    '' \
    '[rpcinterface:supervisor]' \
    'supervisor.rpcinterface_factory = supervisor.rpcinterface:make_main_rpcinterface' \
    '' \
    '[supervisord]' \
    'nodaemon=true' \
    'logfile=/var/log/supervisor/supervisord.log' \
    'logfile_maxbytes=0' \
    'pidfile=/run/cloudautostrm/supervisord.pid' \
    '' \
    '[program:uvicorn]' \
    'priority=10' \
    'stopsignal=TERM' \
    'stopwaitsecs=60' \
    'directory=/app/backend' \
    'environment=APP_ROLE="all",DUAL_PROCESS_PLAYBACK="0"' \
    'command=python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --timeout-keep-alive 75 --backlog 2048 --timeout-graceful-shutdown 15' \
    'autostart=true' \
    'autorestart=true' \
    'stdout_logfile=/dev/fd/1' \
    'stdout_logfile_maxbytes=0' \
    'stderr_logfile=/dev/fd/2' \
    'stderr_logfile_maxbytes=0' \
    '' \
    '[program:nginx]' \
    'priority=20' \
    'stopsignal=QUIT' \
    'stopwaitsecs=12' \
    'command=/usr/sbin/nginx -g "daemon off;"' \
    'autostart=true' \
    'autorestart=true' \
    'stdout_logfile=/dev/fd/1' \
    'stdout_logfile_maxbytes=0' \
    'stderr_logfile=/dev/fd/2' \
    'stderr_logfile_maxbytes=0' \
    '' \
    '[supervisorctl]' \
    'serverurl=unix:///run/supervisor.sock' \
    > /etc/supervisord.conf

# 构建期纯开源壳无核心冷启冒烟断言（零残留临时库）
RUN tmp_smoke="$(mktemp -d)" \
    && APP_DATA_DIR="$tmp_smoke" DATABASE_URL="sqlite:///$tmp_smoke/oss_smoke.db" RUN_MIGRATIONS=0 XXM_TESTING=1 \
       PYTHONPATH=/app/backend python -c "from fastapi.testclient import TestClient; from app.main import create_app; from app.services import core_client; assert core_client.get_core_mode() == 'absent'; app = create_app('all'); c = TestClient(app); r = c.get('/api/health'); assert r.status_code == 200, r.text; r2 = c.get('/dl2/189/test.mkv'); assert r2.status_code == 503 and r2.json().get('code') == 'CORE_ENGINE_UNAVAILABLE', r2.text; print('OSS_IMAGE_SMOKE_OK')" \
    && rm -rf "$tmp_smoke"

ENV TZ="Asia/Shanghai" \
    DUAL_PROCESS_PLAYBACK="0"

EXPOSE 5115
HEALTHCHECK --interval=60s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5115/api/health', timeout=4)" || exit 1
CMD ["/app/docker-entrypoint.sh"]
