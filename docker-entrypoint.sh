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

exec /usr/bin/supervisord -c /etc/supervisord.conf
