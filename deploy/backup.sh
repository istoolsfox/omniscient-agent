#!/usr/bin/env bash
# 服务器本地每日备份：PostgreSQL ohmo 库 + 用户沙箱（画像/记忆/游戏记录/会话）。
#
# 安装（服务器上执行一次）：
#   crontab -e
#   30 4 * * * /home/toolsfox/omniscient-agent/deploy/backup.sh >> /home/toolsfox/omniscient-agent-backup/backup.log 2>&1
#
# 恢复：
#   数据库：gunzip -c ohmo-db-YYYYmmdd.sql.gz | psql "$DATABASE_URL"
#   沙箱：  tar xzf users-sandbox-YYYYmmdd.tar.gz -C ~/.omniscient
set -eo pipefail

BACKUP_DIR="${BACKUP_DIR:-$HOME/omniscient-agent-backup}"
REPO="${REPO:-$HOME/omniscient-agent}"
OMNISCIENT_ROOT="${OMNISCIENT_ROOT:-$HOME/.omniscient}"
KEEP_DAYS=14
STAMP=$(date +%Y%m%d)
mkdir -p "$BACKUP_DIR"

# 1) PostgreSQL：连接串从 backend/.env 读取（密码不落脚本、不进日志）
DSN=$(grep -E '^DATABASE_URL=' "$REPO/backend/.env" 2>/dev/null | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")
if [ -n "$DSN" ]; then
  pg_dump "$DSN" | gzip > "$BACKUP_DIR/ohmo-db-$STAMP.sql.gz"
else
  echo "[$(date '+%F %T')] WARN: backend/.env 无 DATABASE_URL，跳过数据库备份"
fi

# 2) 用户沙箱（一切"越来越懂你"的原始数据）
if [ -d "$OMNISCIENT_ROOT/users" ]; then
  tar czf "$BACKUP_DIR/users-sandbox-$STAMP.tar.gz" -C "$OMNISCIENT_ROOT" users
fi

# 3) 保留策略：超过 KEEP_DAYS 天的备份删除
find "$BACKUP_DIR" -name 'ohmo-db-*.sql.gz' -mtime +"$KEEP_DAYS" -delete 2>/dev/null || true
find "$BACKUP_DIR" -name 'users-sandbox-*.tar.gz' -mtime +"$KEEP_DAYS" -delete 2>/dev/null || true

echo "[$(date '+%F %T')] backup ok: $(ls -1 "$BACKUP_DIR" 2>/dev/null | grep -c "$STAMP" || true) 份今日文件"
