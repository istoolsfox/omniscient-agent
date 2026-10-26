# deploy/termux —— ohmo 进手机（Android / Termux）

目标：把 OpenHarness（ohmo）整套 Agent Harness 跑在 Android 手机本机，
不依赖任何服务器。分两步走：

- **M0（当前阶段）**：ohmo CLI 在 Termux 终端里能聊。验证整条依赖链在
  Android（bionic libc）上成立。
- **M1（待做）**：FastAPI 后端 + PostgreSQL + Web 聊天界面全搬进手机，
  浏览器打开 localhost 得到完整 ohmo 界面，再加后台保活。

对应调研结论（2026-10-26）：OpenHarness 全依赖为纯 Python（requires-python >=3.10），
唯二带 Rust/C 扩展的 pydantic-core 和 watchfiles 在 Termux 官方仓库有现成包
（`python-pydantic` / `python-watchfiles`），不需要手机上编译 Rust。

## 前置条件

1. 一台 Android 手机（Android 8+ 即可）。
2. **Termux 必须从 F-Droid 或 GitHub Releases 安装**
   （https://f-droid.org/packages/com.termux/ 或 https://github.com/termux/termux-app/releases）。
   Google Play 上的 Termux 已停止维护且签名不同，插件互不兼容，不要用。
3. 手机能联网。

## M0：三步装好 ohmo CLI

### 第 1 步：装 Termux，进入终端

打开 Termux，先给存储权限（后续拷贝文件方便，可选）：

```bash
termux-setup-storage
```

### 第 2 步：跑装机脚本

把本目录的 `bootstrap.sh` 弄进手机（最简单：在手机浏览器打开仓库 raw 链接
下载，或先在电脑上 `scp`）。然后：

```bash
bash bootstrap.sh
```

脚本做六件事，全部幂等（重复跑无害）：确认 Termux 环境 → 更新包索引 →
装 `python git python-pydantic python-watchfiles` → 定位/克隆本仓库 →
建 venv（`--system-site-packages`，这样 pkg 装的 pydantic 能被 venv 看到）→
`pip install -e OpenHarness/`。

其中「克隆仓库」这一步：私有仓需要先在手机 Termux 里登录 GitHub：

```bash
pkg install gh
gh auth login        # 选 GitHub.com → HTTPS → Login with a web browser
                     # 浏览器打开 github.com/login/device 输一次性码
```

如果 `gh` 已登录，脚本自动 `gh repo clone istoolsfox/omniscient-agent`；
否则脚本会打印要手动执行的命令，跑完后再重跑 `bootstrap.sh` 即可。

### 第 3 步：跑验收

```bash
bash check_m0.sh
```

检查项：Python 版本 >= 3.10、关键依赖可导入（pydantic / watchfiles /
anthropic / openai / mcp / textual / typer / httpx / rich）、`openharness`
包可导入、`ohmo --help` 正常退出。全绿即 M0 依赖链打通。

## M0 之后：第一次聊天

还差数据层的两样东西（脚本不自动做，人工决定）：

1. **API Key**：Mac 上 `backend/.env` 里的 `DEEPSEEK_API_KEY`（等）
   需要在手机上也有一份。在手机上建 `~/omniscient-agent/backend/.env` 填入，
   或按 ohmo 首次运行的提示配置。
2. **workspace（`~/.ohmo`）**：ohmo 的记忆/soul/网关配置都在这里。
   可以把 Mac 的 `~/.ohmo/` 整个拷到手机同路径（记忆随身带走），
   也可以在手机上初始化全新 workspace。

然后：

```bash
source ~/omniscient-agent/OpenHarness/.venv/bin/activate
python ~/omniscient-agent/backend/chat/ohmo_chat.py
```

（或直接跑 `ohmo` 自带 CLI。两条入口都属 M0 验收范围，哪条通算哪条。）

## M1 全栈（待做，此处先记路线）

- `pkg install postgresql`（Termux 官方支持，参考 wiki.termux.com/wiki/Postgresql），
  `initdb $PREFIX/var/lib/postgresql` 后 `pg_ctl -D ... start`。
- psycopg 不能用 `psycopg[binary]`（bionic 无轮子）；先装 postgresql 提供
  libpq，再 `pip install psycopg psycopg-pool`。
- uvicorn 装**纯版**，不要 `uvicorn[standard]`（standard 拖 uvloop/httptools，
  安卓上编译是大坑；纯版性能对单人使用完全够）。
- 后台保活三件套：`termux-wake-lock` + 关闭系统对 Termux 的电池优化 +
  `Termux:Boot` 插件开机自启（从 F-Droid 装，与主应用同来源）。
- 落地形态：`deploy/termux/bootstrap_m1.sh` + backend 在 127.0.0.1 起服务，
  手机浏览器访问。写完 M1 脚本后在本节回填实测记录。

## 已知坑（调研结论 + 预防）

| 坑 | 原因 | 对策 |
|---|---|---|
| pip 装不上 pydantic/watchfiles | Termux 是 bionic libc，不是 manylinux，PyPI 预编译轮子不适用（pydantic-core issue #1474） | 用 Termux 仓库的 `python-pydantic` / `python-watchfiles`，venv 加 `--system-site-packages` |
| 装了 `uvicorn[standard]` 起不来 | uvloop/httptools 需要在设备上编译 | 只装纯 uvicorn（M1 阶段注意） |
| Termux 从 Play 商店装的版本异常 | Play 版停更、签名不同、插件不兼容 | 只用 F-Droid / GitHub Releases 版 |
| python 升级后 pydantic 报 ABI 错 | pkg 包按构建时的 Python 版本编译 | `pkg upgrade` 升级 python 后，同步重装 python-pydantic / python-watchfiles 并重建 venv |
| 后台服务被杀（M1） | Android 省电策略激进 | wake-lock + 电池白名单 + Termux:Boot，三者缺一不可 |
| 私有仓克隆不动 | 仓库是私有的 | 手机的 gh 先 `gh auth login`（device code 流程，浏览器输码即可） |

## 验证状态（诚实账）

- 2026-10-26：bootstrap.sh / check_m0.sh 在 Mac 端完成 bash 语法检查与逻辑
  审查；依赖可用性基于 Termux 官方仓库与社区实证（python-pydantic /
  python-watchfiles 在 termux-packages 仓库中存在并有 2026 年的 issue 记录）。
- **实机首跑尚未进行**。首次在真机上跑通后，把实际结果（手机型号 /
  Android 版本 / Termux python 版本 / 踩到的坑）回填到本节。
