#!/usr/bin/env bash
# ============================================================
# check.sh — 写完代码跑一下
#
# 这不是提交钩子。它只在你想检查的时候跑，跑得很快。
# 装进项目根目录后，就是那个项目的"收工前照一面镜子"。
#
# 用法:
#   ./check.sh            检查当前目录
# ============================================================

set -uo pipefail

ROOT="$(cd "${1:-.}" 2>/dev/null && pwd)" || { echo "路径不存在"; exit 2; }
cd "$ROOT" || exit 2

ERR=0
WARN=0
ok()   { printf '  %-10s ✅\n' "$1"; }
warn() { printf '  %-10s ⚠️  %s\n' "$1" "$2"; WARN=1; }
err()  { printf '  %-10s ❌ %s\n' "$1" "$2"; ERR=1; }
skip() { printf '  %-10s ○  %s\n' "$1" "$2"; }

echo ""
echo "  代码检查 · $(basename "$ROOT")"
echo ""

# 只扫 git 跟踪的文件 —— 构建产物、虚拟环境、node_modules
# 都会被项目自己的 .gitignore 挡在外面，不用硬编码目录名
if git rev-parse --git-dir >/dev/null 2>&1; then
  FILE_LIST="$(git ls-files)"
else
  FILE_LIST="$(find . -type f -not -path './.git/*' 2>/dev/null)"
fi

# ---------- 1. 密钥 ----------
SECRET_RE='(sk-(proj-|ant-|live-)?[A-Za-z0-9]{32,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{32,}|-----BEGIN [A-Z ]*PRIVATE KEY-----.*[A-Za-z0-9+/=]{40,})'
LEAK=""
while IFS= read -r f; do
  [ -z "$f" ] && continue
  [ -f "$f" ] || continue
  case "$f" in *.py|*.js|*.jsx|*.ts|*.tsx|*.go|*.rs|*.json|*.env|*.yaml|*.yml) ;; *) continue ;; esac
  hit="$(grep -nE "$SECRET_RE" "$f" 2>/dev/null | head -1 || true)"
  [ -n "$hit" ] && LEAK="${LEAK}${f}:${hit}
"
done <<EOF
$FILE_LIST
EOF
if [ -n "$LEAK" ]; then
  err "密钥" "疑似真钥匙写进代码了"
  printf '%s' "$LEAK" | head -3 | sed 's/^/             /'
else
  ok "密钥"
fi

# ---------- 2. 调试残留 ----------
DEBUG_RE='(console\.log\(|debugger;|^[[:space:]]*import pdb|^[[:space:]]*breakpoint\(\))'
DBG=""
while IFS= read -r f; do
  [ -z "$f" ] && continue
  [ -f "$f" ] || continue
  case "$f" in *.py|*.js|*.jsx|*.ts|*.tsx) ;; *) continue ;; esac
  hit="$(grep -nE "$DEBUG_RE" "$f" 2>/dev/null | head -1 || true)"
  [ -n "$hit" ] && DBG="${DBG}${f}:${hit}
"
done <<EOF
$FILE_LIST
EOF
if [ -n "$DBG" ]; then
  warn "调试残留" "顺手删掉？"
  printf '%s' "$DBG" | head -3 | sed 's/^/             /'
else
  ok "调试残留"
fi

# ---------- 3. 大文件 ----------
# 文本/数据类放宽到 10MB —— 数据项目里 JSON 就是内容
# 二进制类保持 2MB —— 图片、压缩包、视频不该进 git
BIG=""
while IFS= read -r f; do
  [ -z "$f" ] && continue
  [ -f "$f" ] || continue
  case "$f" in
    *.json|*.csv|*.tsv|*.md|*.txt|*.yaml|*.yml|*.html|*.xml|*.parquet) LIMIT=$((10 * 1024 * 1024)) ;;
    *) LIMIT=$((2 * 1024 * 1024)) ;;
  esac
  bytes=$(wc -c <"$f" 2>/dev/null | tr -d ' ')
  [ -z "$bytes" ] && continue
  [ "$bytes" -gt "$LIMIT" ] && BIG="${BIG}${f} ($((bytes / 1024 / 1024))MB)
"
done <<EOF
$FILE_LIST
EOF
if [ -n "$BIG" ]; then
  warn "大文件" "二进制 >2MB / 数据 >10MB 不该被 git 跟踪"
  printf '%s' "$BIG" | head -3 | sed 's/^/             /'
else
  ok "大文件"
fi

# ---------- 4. 项目自己的 linter ----------
echo ""

if [ -f pubspec.yaml ]; then
  if command -v dart >/dev/null 2>&1; then
    if dart analyze --no-fatal-warnings >/tmp/_cr.log 2>&1; then ok "dart"; else
      err "dart" "dart analyze 有问题"
      tail -6 /tmp/_cr.log | sed 's/^/             /'
    fi
  else skip "dart" "未装 dart"; fi

elif [ -f pyproject.toml ] || [ -f requirements.txt ] || ls ./*.py >/dev/null 2>&1; then
  RUFF=""
  for c in ./.venv/bin/ruff "$(command -v ruff 2>/dev/null || true)" "$ROOT/../../05-scripts/.tools/bin/ruff"; do
    if [ -n "$c" ] && [ -x "$c" ]; then RUFF="$c"; break; fi
  done
  if [ -n "$RUFF" ]; then
    if "$RUFF" check . --output-format concise >/tmp/_cr.log 2>&1; then ok "ruff"; else
      err "ruff" "$(grep -E '^Found [0-9]+ error' /tmp/_cr.log | tail -1)"
      grep -E '^[^ ]+:[0-9]+:[0-9]+:' /tmp/_cr.log | head -6 | sed 's/^/             /'
    fi
  else skip "ruff" "未装，跳过"; fi

elif [ -f package.json ] || [ -f tsconfig.json ]; then
  if [ -f biome.json ] || [ -f biome.jsonc ]; then
    if [ -x ./node_modules/.bin/biome ]; then
      if ./node_modules/.bin/biome check . >/tmp/_cr.log 2>&1; then ok "biome"; else
        err "biome" "biome check 有问题"
        tail -6 /tmp/_cr.log | sed 's/^/             /'
      fi
    else skip "biome" "没装 biome"; fi
  elif [ -x ./node_modules/.bin/eslint ]; then
    if ./node_modules/.bin/eslint . >/tmp/_cr.log 2>&1; then ok "eslint"; else
      err "eslint" "eslint 有问题"
      ./node_modules/.bin/eslint . --format unix 2>&1 | head -6 | sed 's/^/             /'
    fi
  else
    skip "linter" "没找到 biome/eslint"
  fi

  if [ -f tsconfig.json ] && [ -x ./node_modules/.bin/tsc ]; then
    if ./node_modules/.bin/tsc --noEmit >/tmp/_cr.log 2>&1; then ok "tsc"; else
      err "tsc" "类型检查不过"
      tail -5 /tmp/_cr.log | sed 's/^/             /'
    fi
  fi
else
  skip "linter" "没认出项目类型"
fi

# ---------- 收口 ----------
rm -f /tmp/_cr.log
echo ""
if [ "$ERR" -ne 0 ]; then
  echo "  ❌ 有问题，先改再继续"
  echo ""
  exit 1
elif [ "$WARN" -ne 0 ]; then
  echo "  ⚠️  只有提醒，可以继续"
  echo ""
  exit 0
else
  echo "  ✅ 干净"
  echo ""
  exit 0
fi
