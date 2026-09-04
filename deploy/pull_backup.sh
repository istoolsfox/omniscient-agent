#!/usr/bin/env bash
# 把服务器每日备份拉回本机（异地容灾）。
# 服务器端 cron 生成备份（deploy/backup.sh），本脚本按需手动执行，
# 或挂 launchd 每日拉一次（示例见 deploy/README.md）。
#
# 用法（Mac 项目根目录）：./deploy/pull_backup.sh
set -eo pipefail
REPO=$(cd "$(dirname "$0")/.." && pwd -P)
SSH_HOST="${HOST:-toolsfox-ohmo}"
LOCAL_DIR="${LOCAL_DIR:-$HOME/Backups/ohmo-agent}"

mkdir -p "$LOCAL_DIR"
# macOS 自带 rsync 2.6.9 不支持 --info=stats1，用 --stats 兼容
rsync -az --stats "$SSH_HOST:omniscient-agent-backup/" "$LOCAL_DIR/" | grep -E "Number of (created|regular) files|total size" || true
echo "✅ 已拉取到 $LOCAL_DIR（最近几份）："
ls -1t "$LOCAL_DIR" | head -6
