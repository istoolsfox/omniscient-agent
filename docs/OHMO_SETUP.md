# ohmo 环境搭建（OpenHarness 个人 Agent）

本仓库以 **OpenHarness（ohmo）** 为运行时底座，OpenHarness 源码不提交进仓库，
按下面步骤安装。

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
cd backend
/mnt/c/.../OpenHarness/.venv/bin/python scripts/acceptance_ohmo.py
```

验收内容：3 轮连续对话 → 触发记忆提取（memory_extract）→ 检查记忆沉淀（≥3 个画像关键词）→ 跨话题召回命中。

## 记忆存储位置

OpenHarness 核心记忆实际落在 `~/.openharness/data/memory/.ohmo-*/`（Markdown 文件 + MEMORY.md 索引），
`~/.ohmo/memory/` 是 ohmo 应用层记忆目录。
