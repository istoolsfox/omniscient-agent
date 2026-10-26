#!/usr/bin/env bash
# ohmo 进手机 · M0 装机脚本（Termux / Android）
#
# 用法（在 Termux 里）：bash bootstrap.sh
# 幂等：每一步都先探测再执行，重复运行无害。
#
# 做六件事：确认 Termux 环境 → 更新包索引 → 装 python/git/python-pydantic/
# python-watchfiles → 定位或克隆本仓库 → 建 venv → pip install -e OpenHarness。
#
# 关键设计：pydantic-core 与 watchfiles 是 OpenHarness 依赖里仅有的两个
# Rust/C 扩展。Termux 是 bionic libc，PyPI 的 manylinux 预编译轮子装不上
# （pydantic-core#1474），所以这两个必须走 Termux 官方仓库的现成包，
# venv 用 --system-site-packages 让它们对 pip 可见。其余依赖全是纯 Python，
# 走 pip 正常装。

set -euo pipefail

REPO_DIR="${OHMO_MOBILE_ROOT:-$HOME/omniscient-agent}"
OHVENV="$REPO_DIR/OpenHarness/.venv"

step() { printf '\n\033[1;36m[bootstrap] %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m  ✓ %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m  ! %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m[bootstrap] 失败：%s\033[0m\n' "$*" >&2; exit 1; }

# ---- 1/6 确认运行环境 -------------------------------------------------
step "1/6 确认运行环境"
if [ -z "${TERMUX_VERSION:-}" ]; then
    die "未检测到 TERMUX_VERSION，本脚本只应在 Termux 里跑。Mac/WSL 部署看 deploy/README.md。"
fi
ok "Termux $TERMUX_VERSION，PREFIX=$PREFIX"

# ---- 2/6 包索引 + 基础包 ----------------------------------------------
step "2/6 安装 Termux 包：python git python-pydantic python-watchfiles"
pkg update -y || die "pkg update 失败。先手动跑 termux-change-repo 换源后重试。"
for p in python git python-pydantic python-watchfiles; do
    if pkg install -y "$p"; then
        ok "$p"
    else
        die "pkg install $p 失败。手动跑一次看完整报错，仍失败把输出贴回来。"
    fi
done

# ---- 3/6 定位或克隆仓库 ------------------------------------------------
step "3/6 定位仓库（$REPO_DIR）"
if [ -d "$REPO_DIR/OpenHarness" ]; then
    ok "仓库已存在，跳过克隆"
else
    if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
        gh repo clone istoolsfox/omniscient-agent "$REPO_DIR" || die "gh 克隆失败，检查网络后重跑。"
        ok "已用 gh 克隆 istoolsfox/omniscient-agent"
    else
        warn "没有已登录的 gh，且 $REPO_DIR 不存在。私有仓二选一："
        echo
        echo "    方式 A（推荐）：pkg install gh && gh auth login"
        echo "        选 GitHub.com → HTTPS → Login with a web browser，"
        echo "        在浏览器打开 github.com/login/device 输一次性码，然后重跑本脚本。"
        echo
        echo "    方式 B：git clone https://github.com/istoolsfox/omniscient-agent.git $REPO_DIR"
        echo "        （提示输用户名和 PAT，PAT 需要 repo 读权限）"
        echo
        die "请按上面提示克隆仓库后重跑 bootstrap.sh"
    fi
fi

# ---- 4/6 建 venv -------------------------------------------------------
step "4/6 建 venv（--system-site-packages，让 pkg 装的 pydantic 可见）"
if [ -x "$OHVENV/bin/python" ]; then
    ok "venv 已存在：$OHVENV"
else
    python -m venv --system-site-packages "$OHVENV" || die "venv 创建失败。"
    ok "venv 已创建：$OHVENV"
fi

# ---- 5/6 安装 OpenHarness ----------------------------------------------
step "5/6 pip install -e OpenHarness（纯 Python，无需编译，约几分钟）"
"$OHVENV/bin/pip" install -e "$REPO_DIR/OpenHarness" \
    || die "pip 安装失败。若是某个包在编译 C 扩展报错，把包名和报错贴回来（预期只有纯 Python 安装）。"
ok "OpenHarness 安装完成"

# ---- 6/6 冒烟 ----------------------------------------------------------
step "6/6 冒烟验证"
"$OHVENV/bin/python" -c "import pydantic, watchfiles; print('  pydantic', pydantic.VERSION, '+ watchfiles 可导入（Rust 扩展链路 OK）')"
"$OHVENV/bin/ohmo" --help >/dev/null 2>&1 && ok "ohmo CLI 可执行" \
    || warn "ohmo --help 异常，跑 check_m0.sh 看具体失败项"

echo
ok "M0 装机完成。下一步：bash check_m0.sh 验收，然后看 README「M0 之后」配 Key 和 workspace。"
