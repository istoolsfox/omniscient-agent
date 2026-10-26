#!/usr/bin/env bash
# ohmo 进手机 · M0 验收脚本
#
# 用法（在 Termux 里）：bash check_m0.sh
# 逐项检查依赖链，最后汇总通过/失败清单；故意不开 set -e，
# 为的是把所有失败项一次收集全，而不是遇到第一个错就停。

set -uo pipefail

REPO_DIR="${OHMO_MOBILE_ROOT:-$HOME/omniscient-agent}"
OHVENV="$REPO_DIR/OpenHarness/.venv"
PY="$OHVENV/bin/python"
OHMO="$OHVENV/bin/ohmo"

pass=0
fail=0
ok()  { printf '\033[1;32m  ✓ %s\033[0m\n' "$*"; pass=$((pass + 1)); }
bad() { printf '\033[1;31m  ✗ %s\033[0m\n' "$*"; fail=$((fail + 1)); }
section() { printf '\n\033[1;36m[check] %s\033[0m\n' "$*"; }

section "运行环境"
if [ -n "${TERMUX_VERSION:-}" ]; then
    ok "Termux $TERMUX_VERSION"
else
    bad "不在 Termux 里运行（无 TERMUX_VERSION）"
fi
if [ -x "$PY" ]; then
    ok "venv 解释器存在"
else
    bad "找不到 $PY —— 先跑 bootstrap.sh"
fi

if [ -x "$PY" ]; then
    section "Python 版本（要求 >= 3.10）"
    if "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
        ok "$("$PY" -V 2>&1)"
    else
        bad "Python 版本过低。pkg upgrade python 后删除 venv 重跑 bootstrap.sh"
    fi

    section "关键依赖导入（Rust 扩展在前，纯 Python 抽代表）"
    for m in pydantic pydantic_core watchfiles anthropic openai httpx mcp \
             textual typer rich prompt_toolkit websockets yaml croniter pyperclip; do
        if "$PY" -c "import $m" 2>/dev/null; then
            ok "import $m"
        else
            bad "import $m 失败"
        fi
    done

    section "OpenHarness / ohmo"
    if "$PY" -c 'import openharness' 2>/dev/null; then
        ok "import openharness"
    else
        bad "import openharness 失败（pip install -e 可能没装成）"
    fi
    if "$PY" -c 'import ohmo' 2>/dev/null; then
        ok "import ohmo"
    else
        bad "import ohmo 失败"
    fi
    if [ -x "$OHMO" ] && "$OHMO" --help >/dev/null 2>&1; then
        ok "ohmo --help 正常退出"
    else
        bad "ohmo --help 失败"
    fi
fi

section "结果"
echo "    通过 $pass 项，失败 $fail 项"
if [ "$fail" -eq 0 ]; then
    echo
    echo "    M0 依赖链全部打通。接下来两步（见 README「M0 之后」）："
    echo "    1) 配 API Key / workspace"
    echo "    2) python $REPO_DIR/backend/chat/ohmo_chat.py 首聊"
    exit 0
else
    echo
    echo "    有失败项。把本脚本完整输出贴回会话，对照 README「已知坑」逐项排查；"
    echo "    表里没有的坑，贴回来我补进去。"
    exit 1
fi
