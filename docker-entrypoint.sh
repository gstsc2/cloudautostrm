#!/bin/sh
set -e

# v2.19.0 凭据硬化（第 22 条）：收紧默认新建文件掩码与数据目录/库文件权限（600/700）
umask 077

mkdir -p /app/backend/data /app/backend/data/backups
chmod 700 /app/backend/data /app/backend/data/backups 2>/dev/null || true

for f in \
  /app/backend/data/app.db \
  /app/backend/data/app.db-wal \
  /app/backend/data/app.db-shm \
  /app/backend/data/dl302.db \
  /app/backend/data/dl302.db-wal \
  /app/backend/data/dl302.db-shm \
  /app/backend/data/secrets.json
do
  if [ -f "$f" ]; then
    chmod 600 "$f" 2>/dev/null || true
  fi
done

if [ -d /app/backend/data/backups ]; then
  chmod 600 /app/backend/data/backups/*.zip 2>/dev/null || true
fi

# v2.46.1: 支持通过 DUAL_PROCESS_PLAYBACK=0 一键退回低内存单进程模式（默认 1 为双进程隔离）
case "${DUAL_PROCESS_PLAYBACK:-1}" in
  0|false|FALSE|no|NO|off|OFF)
    sed -i 's/127\.0\.0\.1:8001/127.0.0.1:8000/g' /etc/nginx/http.d/default.conf 2>/dev/null || true
    cat > /etc/supervisord.conf <<'EOF'
[unix_http_server]
file=/run/supervisor.sock
chmod=0700

[rpcinterface:supervisor]
supervisor.rpcinterface_factory = supervisor.rpcinterface:make_main_rpcinterface

[supervisord]
nodaemon=true

[program:uvicorn]
directory=/app/backend
environment=APP_ROLE="all",DUAL_PROCESS_PLAYBACK="0"
command=python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
autostart=true
autorestart=true
stdout_logfile=/dev/fd/1
stdout_logfile_maxbytes=0
stderr_logfile=/dev/fd/2
stderr_logfile_maxbytes=0

[program:nginx]
command=/usr/sbin/nginx -g "daemon off;"
autostart=true
autorestart=true
stdout_logfile=/dev/fd/1
stdout_logfile_maxbytes=0
stderr_logfile=/dev/fd/2
stderr_logfile_maxbytes=0

[supervisorctl]
serverurl=unix:///run/supervisor.sock
EOF
    ;;
esac

exec /usr/bin/supervisord -c /etc/supervisord.conf
