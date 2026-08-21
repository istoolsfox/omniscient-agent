# ohmo 环境搭建（OpenHarness 个人 Agent）

本仓库以 **OpenHarness（ohmo）** 为运行时底座，OpenHarness 源码不提交进仓库，
按下面步骤安装。

## 本地开发（macOS / Linux 本机）

代码不再写死任何机器路径，通过 `backend/.env`（参考 `backend/.env.example`）或环境变量配置：

| 变量 | 必填 | 说明 |
| ---- | ---- | ---- |
| `DEEPSEEK_API_KEY` | ✅ | DeepSeek API key（旧版本曾写死在代码里并进入 git 历史，请先吊销重发） |
| `DEEPSEEK_BASE_URL` | 否 | 默认 `https://api.deepseek.com/v1` |
| `CHAT_MODEL` | 否 | 默认 `deepseek-v4-flash` |
| `OHMO_BIN` | 否 | ohmo 可执行文件，缺省从 PATH 找；WSL 可指到 `/mnt/c/.../OpenHarness/.venv/bin/ohmo` |
| `OPENHARNESS_SRC` | 否 | OpenHarness 源码目录，`import openharness` 失败时自动加入 sys.path |
| `OHMO_RUN_DIR` | 否 | ohmo 运行目录（生成 `.openharness` 配置），缺省 `~/.openharness` |
| `OPENHARNESS_MEMORY_DIR` | 否 | 核心记忆根目录，缺省 `~/.openharness/data/memory` |
| `OHMO_PROFILE` | 否 | 缺省 `deepseek` |

直接运行（需所在 Python 环境装有 `openai`，或使用 OpenHarness 的 `.venv`）：

```bash
python backend/chat/ohmo_chat.py          # 类人对话
python backend/scripts/acceptance_ohmo.py # 端到端验收
```

## 环境要求

- WSL2（Ubuntu）+ Windows 11（mirrored 网络模式，见 `.wslconfig`）
- Python >= 3.10、`uv`（`curl -LsSf https://astral.sh/uv/install.sh | sh`）

## 1. 安装 OpenHarness

```bash
git clone https://github.com/HKUDS/OpenHarness.git
cd OpenHarness
uv sync
```

## 2. 配置 DeepSeek provider

```bash
export PATH=$HOME/.local/bin:$PATH
.venv/bin/oh provider add deepseek \
  --label "DeepSeek API" \
  --provider deepseek \
  --api-format openai \
  --auth-source openai_api_key \
  --model deepseek-v4-flash \
  --base-url https://api.deepseek.com/v1 \
  --api-key sk-你的key
.venv/bin/oh provider use deepseek
```

## 3. 初始化 ohmo 个人 Agent

```bash
ohmo init          # 初始化 ~/.ohmo 工作区
ohmo config        # 选择 deepseek profile
```

定制人格与用户档案（本项目的核心配置）：

- `~/.ohmo/soul.md` — Agent 人格（高情商、有性格、主动关心、懂时机），模板见 `docs/soul.template.md`
- `~/.ohmo/user.md` — 用户档案（王春刚），模板见 `docs/user.template.md`

## 4. 开启记忆自进化（autodream / memory_extract）

编辑 `~/.openharness/settings.json` 的 `memory` 段：

```json
"memory": {
  "enabled": true,
  "auto_extract_enabled": true,
  "auto_extract_max_records": 3,
  "session_memory_enabled": true,
  "auto_dream_enabled": true,
  "auto_dream_min_hours": 1.0,
  "auto_dream_min_sessions": 1
}
```

## 5. 常用命令

```bash
ohmo -p "你好"                          # 单轮对话
ohmo --profile deepseek -p "..."        # 指定 profile
ohmo --continue -p "..."                # 延续最近会话
ohmo memory list                        # 查看记忆
ohmo memory add "标题" "内容"            # 手动记忆
ohmo doctor                             # 环境检查
ohmo gateway                            # 启动消息网关（支持飞书等渠道）
```

## 6. 端到端验收

```bash
python backend/scripts/acceptance_ohmo.py
```

验收内容：3 轮连续对话 → 触发记忆提取（memory_extract）→ 检查记忆沉淀（≥3 个画像关键词）→ 跨话题召回命中。

## 7. 每用户 ohmo 工作区（多用户模式）

多用户模式下，每个用户独立沙箱。一条命令完成初始化：

```bash
# 先确保 backend/.env 已配置 DEEPSEEK_API_KEY
python backend/scripts/setup_user.py --user alice --display-name Alice
```

脚本会：创建用户沙箱 → `ohmo init --no-interactive --workspace`（不覆盖预置的
soul/user）→ 在该用户沙箱内 `oh provider add deepseek`（openai-compatible）→
写 `gateway.json` → `ohmo doctor` 验证。只重配 provider：

```bash
python backend/scripts/setup_user.py --user alice --provider-only
```

## 记忆存储位置

OpenHarness 核心记忆实际落在 `~/.openharness/data/memory/.ohmo-*/`（Markdown 文件 + MEMORY.md 索引），
`~/.ohmo/memory/` 是 ohmo 应用层记忆目录。多用户模式下这两个位置都被重定向到
`<OMNISCIENT_ROOT>/users/<user_id>/` 沙箱内。
