# ---------- frontend build ----------
FROM node:22-alpine AS frontend-builder
ARG NPM_REGISTRY=https://registry.npmmirror.com
ARG PNPM_VERSION=9.15.9
ENV COREPACK_NPM_REGISTRY=${NPM_REGISTRY}
WORKDIR /fe
# 不经 corepack 联网查询 npmjs.org，直接从可覆盖的国内镜像源安装固定版本 pnpm（BUG-011）
RUN npm config set registry ${NPM_REGISTRY} \
    && npm install -g pnpm@${PNPM_VERSION} --fetch-retries 5 --fetch-retry-mintimeout 20000 \
    && pnpm config set registry ${NPM_REGISTRY}
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml /fe/
RUN pnpm install --frozen-lockfile
COPY frontend/ /fe/
RUN pnpm build

# ---------- backend deps ----------
FROM python:3.13-alpine AS backend-builder
ARG APK_MIRROR=mirrors.tuna.tsinghua.edu.cn
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN cp /etc/apk/repositories /etc/apk/repositories.orig \
    && ok=0 \
    && for mirror in "${APK_MIRROR}" mirrors.tuna.tsinghua.edu.cn mirrors.aliyun.com dl-cdn.alpinelinux.org; do \
         sed "s#dl-cdn.alpinelinux.org#${mirror}#g" /etc/apk/repositories.orig > /etc/apk/repositories \
         && apk add --no-cache build-base libffi-dev openssl-dev && ok=1 && break || true; \
       done \
    && rm -f /etc/apk/repositories.orig \
    && [ "$ok" -eq 1 ]
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir --timeout 120 --retries 10 -i ${PIP_INDEX_URL} -r /app/backend/requirements.txt \
    || pip install --no-cache-dir --timeout 120 --retries 10 -i https://mirrors.aliyun.com/pypi/simple/ -r /app/backend/requirements.txt \
    || pip install --no-cache-dir --timeout 120 --retries 10 -i https://pypi.org/simple -r /app/backend/requirements.txt
COPY backend/ /app/backend/

# ---------- test stage (docker build --target test) ----------
FROM backend-builder AS test
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
COPY backend/requirements-dev.txt /app/backend/requirements-dev.txt
COPY scripts/ /app/scripts/
RUN (pip install --no-cache-dir --timeout 120 --retries 10 -i ${PIP_INDEX_URL} -r /app/backend/requirements-dev.txt \
      || pip install --no-cache-dir --timeout 120 --retries 10 -i https://mirrors.aliyun.com/pypi/simple/ -r /app/backend/requirements-dev.txt \
      || pip install --no-cache-dir --timeout 120 --retries 10 -i https://pypi.org/simple -r /app/backend/requirements-dev.txt) \
    && mkdir -p /app/backend/data
ENV XXM_TESTING=1
WORKDIR /app/backend
CMD ["python", "-m", "pytest", "-q"]

# ---------- runtime (nginx + uvicorn) ----------
FROM python:3.13-alpine AS runtime
ARG TARGETARCH=amd64
ARG APK_MIRROR=mirrors.tuna.tsinghua.edu.cn
ENV TZ=Asia/Shanghai \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN cp /etc/apk/repositories /etc/apk/repositories.orig \
    && ok=0 \
    && for mirror in "${APK_MIRROR}" mirrors.tuna.tsinghua.edu.cn mirrors.aliyun.com dl-cdn.alpinelinux.org; do \
         sed "s#dl-cdn.alpinelinux.org#${mirror}#g" /etc/apk/repositories.orig > /etc/apk/repositories \
         && apk add --no-cache nginx nginx-mod-http-headers-more supervisor tzdata ca-certificates libffi openssl exiftool mkvtoolnix ffmpeg && ok=1 && break || true; \
       done \
    && rm -f /etc/apk/repositories.orig \
    && [ "$ok" -eq 1 ] \
    && ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && mkdir -p /run/nginx /var/log/supervisor /app/backend/data /app/backend/data/backups \
    && chmod 700 /app/backend/data /app/backend/data/backups

ARG BUILD_SHA=local
ARG BUILD_TAG=v2.57.5
LABEL org.opencontainers.image.title="cloudautostrm" \
      org.opencontainers.image.description="网盘自动转存、监控整理、NFO 刮削与 302/STRM 媒体库管理系统" \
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
    '' \
    '[program:uvicorn-control]' \
    'directory=/app/backend' \
    'environment=APP_ROLE="control",DUAL_PROCESS_PLAYBACK="1"' \
    'command=python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --timeout-keep-alive 75 --backlog 2048' \
    'autostart=true' \
    'autorestart=true' \
    'stdout_logfile=/dev/fd/1' \
    'stdout_logfile_maxbytes=0' \
    'stderr_logfile=/dev/fd/2' \
    'stderr_logfile_maxbytes=0' \
    '' \
    '[program:uvicorn-playback]' \
    'directory=/app/backend' \
    'environment=APP_ROLE="playback",RUN_MIGRATIONS="0",SCHEDULER_ENABLED="0",DUAL_PROCESS_PLAYBACK="1",DB_POOL_SIZE="10",DB_MAX_OVERFLOW="20",DL2_PLAYBACK_THREADS="64"' \
    'command=python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --timeout-keep-alive 75 --backlog 2048' \
    'autostart=true' \
    'autorestart=true' \
    'stdout_logfile=/dev/fd/1' \
    'stdout_logfile_maxbytes=0' \
    'stderr_logfile=/dev/fd/2' \
    'stderr_logfile_maxbytes=0' \
    '' \
    '[program:nginx]' \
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

ENV TZ="Asia/Shanghai" \
    DUAL_PROCESS_PLAYBACK="1"

EXPOSE 5115 8097
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5115/api/health', timeout=4)" || exit 1
CMD ["/app/docker-entrypoint.sh"]
