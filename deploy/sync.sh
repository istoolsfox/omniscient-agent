#!/usr/bin/env bash
# 一键把本地源码同步到 omniscient-agent 服务器，并重启服务。
#
# 用法（在本机 Mac 上执行，从项目根目录）:
#   ./deploy/sync.sh                # 增量同步后端源码 + 重启（rsync 校验增量）
#   ./deploy/sync.sh --check        # 只比对差异（rsync --dry-run），不改动服务器
#   deploy/HOST=xxx ./deploy/sync.sh   # 覆盖目标主机（默认 toolsfox-ohmo）
#
# 设计要点：
#   - 服务器是"非 git 部署"（OpenHarness 在仓库外 ~/OpenHarness），用 rsync 对齐代码。
#   - rsync 常驻连接批量校验 + 增量传输，比逐文件 scp/md5sum 快且可靠，天然跳过 unchanged。
#   - .env（含密钥）与 OpenHarness/ 被 .gitignore 排除，绝不推送 .env（服务器有独立一份）。
#   - knowledge/（语料 + 检索索引，共 ~2MB）随常规同步：知识检索层运行时要读语料，
#     语料变了词法索引会在服务器现场自动重建（旧版默认跳过大语料的策略已过时）。
#   - 结束后自动 systemctl restart，并做健康检查。
#
set -eo pipefail
# 用绝对路径解析项目根（路径可能含空格），避免相对路径在管道/子 shell 中错乱
REPO=$(cd "$(dirname "$0")/.." && pwd -P)
cd "$REPO"

SSH_HOST="${HOST:-toolsfox-ohmo}"
REMOTE_BASE="~/omniscient-agent"
MODE="sync"            # sync | check | full（full 为历史兼容，现与 sync 等价）

case "$1" in
  --check) MODE="check" ;;
  --full)  MODE="full" ;;
  "")      MODE="sync" ;;
  *)       echo "未知参数: $1（支持 --check / --full）"; exit 1 ;;
esac

echo "== [1/4] 服务器连通性 =="
ssh -o BatchMode=yes -o ConnectTimeout=8 "$SSH_HOST" 'echo OK' >/dev/null
echo "   目标: $SSH_HOST:$REMOTE_BASE"

# rsync 参数：archive+压缩，排除虚拟环境/缓存/.env，只同步 backend 源码 + schema.sql
# 注意 exclude 以 / 开头锚定"传输根"（源是 backend/，故 /.env 即 backend/.env）。
# 不能写成 'backend/.env'——相对传输根解析不到该路径，排除静默失效，
# 曾把本地 .env 推上服务器覆盖独立配置（丢 ALLOWED_HOSTS/DATABASE_URL → 403 + 会话存储瘫痪）。
RSYNC_ARGS=(
  -az --compress
  --itemize-changes          # 让 --check 模式真正打印差异清单（否则 dry-run 永远无输出，检查形同虚设）
  -e "ssh -o BatchMode=yes"
  --exclude='__pycache__/'
  --exclude='*.py[cod]'
  --exclude='*.log'
  --exclude='/.env'           # 服务器本地 .env 有权独立，绝不覆盖
  --exclude='/.venv/'
  --exclude='/users/'         # 用户沙箱数据只存在于服务器，绝不回灌
)

echo "== [2/4] rsync 比对 + 同步 =="
RSYNC_DRY=""
if [ "$MODE" = "check" ]; then RSYNC_DRY="--dry-run"; fi

# 同步 backend/
rsync "${RSYNC_ARGS[@]}" $RSYNC_DRY backend/ "$SSH_HOST:$REMOTE_BASE/backend/"
# 部署脚本也保持对齐（backup.sh 由服务器 crontab 直接调用）
rsync "${RSYNC_ARGS[@]}" $RSYNC_DRY deploy/ "$SSH_HOST:$REMOTE_BASE/deploy/"
# 同时同步根目录的非目录文件（schema.sql 等）
rsync "${RSYNC_ARGS[@]}" $RSYNC_DRY --include='*' --exclude='*/' \
  schema.sql "$SSH_HOST:$REMOTE_BASE/"

if [ "$MODE" = "check" ]; then
  echo "== （check 模式，仅比对）=="
  echo "   以上为 rsync --dry-run 输出；无输出=全部一致 ✅"
  exit 0
fi

# 部署前测试门：服务器上跑 pytest（~16s），红了不重启（SKIP_TESTS=1 跳过）
if [ "${SKIP_TESTS:-0}" != "1" ]; then
  echo "== [3/5] 服务器端测试 =="
  if ! ssh -o BatchMode=yes "$SSH_HOST" "cd $REMOTE_BASE/backend && .venv/bin/python -m pytest tests -q"; then
    echo "❌ 服务器端测试未通过，中止重启（代码已同步但服务保持旧版本运行）"
    echo "   修复后重新 sync；确认要带病上线用 SKIP_TESTS=1 ./deploy/sync.sh"
    exit 1
  fi
else
  echo "== [3/5] 服务器端测试（SKIP_TESTS=1，跳过）=="
fi

echo "== [4/5] 重启服务 =="
# 部署保险：确认服务器 .env 关键行仍在（防止 .env 被意外覆盖后带病重启）
ssh "$SSH_HOST" "grep -q '^OMNISCIENT_ALLOWED_HOSTS=' $REMOTE_BASE/backend/.env" \
  || { echo "❌ 服务器 .env 缺 OMNISCIENT_ALLOWED_HOSTS，中止重启（见 deploy/README.md）"; exit 1; }
ssh "$SSH_HOST" 'sudo systemctl restart ohmo-agent && sleep 4 && sudo systemctl is-active ohmo-agent'
# 主动关怀守护（装了才重启；unit 文件在 deploy/ohmo-proactive.service，安装见其头部注释）
ssh "$SSH_HOST" 'if systemctl list-unit-files --type=service | grep -q "^ohmo-proactive"; then sudo systemctl restart ohmo-proactive && sudo systemctl is-active ohmo-proactive; else echo "ohmo-proactive 未安装，跳过"; fi'

echo "== [5/5] 健康检查 =="
sleep 2
# 公网 8000 已收口（防火墙只放 22/80/443）：健康检查走 nginx HTTPS 正门（自签证书 -k）
code=$(curl -sk --noproxy '*' --max-time 8 -o /dev/null -w "%{http_code}" "https://$(ssh -G "$SSH_HOST" 2>/dev/null | awk '/^hostname /{print $2; exit}' 2>/dev/null)/health" 2>/dev/null || echo "")
# 兜底：从 ssh config 取 hostname
if [ "$code" != "200" ]; then hn=$(grep -A5 "Host $SSH_HOST" ~/.ssh/config | awk '/HostName/{print $2; exit}'); code=$(curl -sk --noproxy '*' --max-time 8 -o /dev/null -w "%{http_code}" "https://$hn/health"); fi
echo "   /health → HTTP $code"
[ "$code" = "200" ] && echo "✅ 同步完成，服务健康" || echo "⚠️ 服务可能异常，检查: ssh $SSH_HOST; sudo journalctl -u ohmo-agent -f"
