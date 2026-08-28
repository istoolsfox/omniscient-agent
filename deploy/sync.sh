#!/usr/bin/env bash
# 一键把本地源码推送到 omniscient-agent 服务器，并重启服务。
#
# 用法（在本机 Mac 上执行，从项目根目录）:
#   ./deploy/sync.sh                # 推送后端源码 + 重启
#   ./deploy/sync.sh --check        # 只比对差异，不做推送/重启
#   ./deploy/sync.sh --full         # 连 knowledge/games 等全部 tracked 文件一起推
#   deploy/HOST=xxx ./deploy/sync.sh   # 覆盖目标主机（默认 toolsfox-ohmo）
#
# 设计要点：
#   - 服务器是"非 git 部署"（OpenHarness 在仓库外 ~/OpenHarness），因此用 scp 对齐，
#     而不是 git pull。md5 校验保证只推有差异的文件，避免每次都全量传。
#   - .env（含密钥）与 OpenHarness/ 被 .gitignore 排除，不在同步范围（服务器本地已有）。
#   - 只同步"运行时必需"源码（backend 的 .py/.html/.sql），默认跳过 knowledge/games 大目录，
#     避免把几十 MB 的语料反复上传；需要时用 --full。
#   - 结束后自动 systemctl restart，并做健康检查。
#
set -eo pipefail
cd "$(dirname "$0")/.."

SSH_HOST="${HOST:-toolsfox-ohmo}"
REMOTE_BASE="~/omniscient-agent"
MODE="sync"            # sync | check | full

case "$1" in
  --check) MODE="check" ;;
  --full)  MODE="full" ;;
  "")      MODE="sync" ;;
  *)       echo "未知参数: $1（支持 --check / --full）"; exit 1 ;;
esac

# ---- 需要同步的文件：默认跳过 knowledge/games（大语料）--，且绝不覆盖服务器 .env ----
# 说明：backend/.env 含密钥，服务器有自己独立的一份（服务器 DB 密码/白名单），绝不能从本地覆盖。
sync_targets() {
  git ls-files backend/ \
    | grep -vE "^backend/(knowledge|games)/" \
    | grep -vE "__pycache__|/__pycache__/" \
    | grep -vE "^backend/\.env$"          # 服务器本地 .env 不在同步范围
}

targets=$(sync_targets)
if [ "$MODE" = "full" ]; then
  targets=$(git ls-files backend/ | grep -vE "__pycache__|/__pycache__/" | grep -vE "^backend/\.env$")
fi

echo "== [1/5] 服务器连通性 =="
ssh -o BatchMode=yes -o ConnectTimeout=8 "$SSH_HOST" 'echo OK' >/dev/null
echo "   目标: $SSH_HOST:$REMOTE_BASE"

echo "== [2/5] 比对差异（md5）=="
changes=0; todo=""
for f in $targets; do
  local_md5=$(md5 -q "$f" 2>/dev/null || echo "")
  remote_md5=$(ssh "$SSH_HOST" "md5sum $REMOTE_BASE/$f 2>/dev/null | awk '{print \$1}'" 2>/dev/null || echo "")
  if [ "$local_md5" != "$remote_md5" ] || [ -z "$remote_md5" ]; then
    changes=$((changes+1)); todo="$todo $f"
  fi
done
echo "   差异文件数: $changes"
[ "$MODE" = "check" ] && { echo "== （check 模式，仅比对）=="; [ $changes -eq 0 ] && echo "   全部一致 ✅" || echo "   $todo"; exit 0; }

if [ $changes -eq 0 ]; then
  echo "== [3/5] 无差异，跳过推送 =="
else
  echo "== [3/5] 推送 $changes 个文件 =="
  for f in $todo; do
    dest="$(dirname "$REMOTE_BASE/$f")"
    ssh "$SSH_HOST" "mkdir -p '$dest'"
    scp -q "$f" "$SSH_HOST:$REMOTE_BASE/$f" && echo "   + $f"
  done
fi

echo "== [4/5] 重启服务 =="
ssh "$SSH_HOST" 'sudo systemctl restart ohmo-agent && sleep 4 && sudo systemctl is-active ohmo-agent'

echo "== [5/5] 健康检查 =="
sleep 2
code=$(curl -s --noproxy '*' --max-time 8 -o /dev/null -w "%{http_code}" "http://$(ssh -G "$SSH_HOST" 2>/dev/null | awk '/^hostname /{print $2; exit}' 2>/dev/null):8000/health" 2>/dev/null || echo "")
# 兜底：从 ssh config 取 hostname
[ "$code" != "200" ] && { hn=$(grep -A5 "Host $SSH_HOST" ~/.ssh/config | awk '/HostName/{print $2; exit}'); code=$(curl -s --noproxy '*' --max-time 8 -o /dev/null -w "%{http_code}" "http://$hn:8000/health"); }
echo "   /health → HTTP $code"
[ "$code" = "200" ] && echo "✅ 同步完成，服务健康" || echo "⚠️ 服务可能异常，检查: ssh $SSH_HOST; sudo journalctl -u ohmo-agent -f"
