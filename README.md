# 个人全知Agent 🤖

> 一个会越来越懂你的个人 AI 全能助理：通过聊天、游戏、位置等渠道持续了解你，用长期记忆记住你，并随时间进化陪伴方式。

![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Framework: OpenHarness](https://img.shields.io/badge/framework-OpenHarness-blue)
![Language: Python](https://img.shields.io/badge/language-Python-3776AB)
![Status: v0.2](https://img.shields.io/badge/status-v0.2-blue)

## 🆕 本次重大更新：类人对话模式（Reply Decision Layer）

**让 AI 像真人一样聊天——懂得倾听，而不是用户发一句回一句。**

日常使用中，用户经常会连续倾诉（讲一件事、倒苦水、说感受），这时 AI 应该保持倾听、不打断，
在合适的时候才插话，实现"**用户发几句，AI 回一句**"的自然节奏。

实现：在 ohmo 对话入口前加了一层 **回复时机决策器**（`backend/chat/decider.py`），每次用户消息先由大模型判断三种状态：

| 决策 | 含义 | 行为 |
|---|---|---|
| `reply_now` | 正常对话 / 用户寻求回应 | 立即回复（你一句我一句） |
| `listening` | 用户在倾诉、连续输出 | **保持倾听**，缓存消息，不打断 |
| `nudge` | 倾诉中适合轻插一句 | 插一句"嗯嗯，我在听"，继续倾听 |

**多句一答**：`listening` 期间的用户消息会被缓存，当决策转为 `reply_now` 时，
缓存的多条消息合并为一次发给 ohmo 回复 → 实现"用户发几句你一句"。

**决策信号**：消息长度、倾诉语气词（"唉/我跟你讲/说实话/压力好大"）、话题连续性、发言间隔时间、是否开放式叙述。
DeepSeek 判断，thinking 模式已关闭保证快速稳定。

真实效果（验收实录）：

```
你 > 唉，最近压力真的好大，一个人在这边打拼好累
    （正在倾听…已缓存 1 条）        ← AI 不打断
你 > 而且今天还被领导说了，感觉特别委屈
    （正在倾听…已缓存 2 条）        ← AI 继续倾听
你 > 你觉得我该怎么办
AI > 春刚，先别急着消化这些，我在。一个人在外面打拼…   ← 合并 3 条一次共情回复
```

体验方式：`backend/chat/ohmo_chat.py`（CLI 交互入口，详见下文"使用"）。

## ✨ 项目定位

不是聊天机器人，而是一个**数字孪生式的个人助理**：它通过多种渠道持续收集关于你的信息（聊天、游戏行为、位置、时间），
用长期记忆记住你，并随时间调整对你的认知与陪伴方式——像一个有性格、有情商、懂时机（该陪你、该让你独处）的真朋友。

**架构原则：直接复用开源轮子，不自研编排/记忆/调度。** 本项目的运行时底座是 [OpenHarness](https://github.com/HKUDS/OpenHarness)（Agent harness 框架），它已经内置：

| 能力 | 说明 |
|---|---|
| 🧠 Agent 主循环 | 工具调用循环、自动上下文压缩、多轮执行 |
| 📝 记忆系统 | OpenClaw 同款文件式记忆（MEMORY.md + memory/*.md，支持取代归档、过期、去重） |
| 🔄 自进化 | `autodream`（后台记忆合并）+ `memory_extract`（自动提炼持久记忆） |
| 👤 个人 Agent（ohmo） | SOUL.md 人格 + user.md 用户画像 + 记忆工作区 |
| 📡 多渠道网关 | 飞书 / Telegram / Discord / QQ / 微信 等 12 个渠道 |
| 🔧 工具生态 | 43 个内置工具 + skills 技能系统 + MCP 协议 + 权限审批 |

## 🚀 快速开始

环境安装与 ohmo 配置见 **[docs/OHMO_SETUP.md](docs/OHMO_SETUP.md)**，覆盖：

1. 安装 OpenHarness（`uv sync`）
2. 配置 DeepSeek provider（OpenAI 兼容接口）
3. 初始化 ohmo 个人 Agent（`ohmo init`）
4. 定制人格与用户画像（`~/.ohmo/soul.md`、`~/.ohmo/user.md`，模板见 `docs/soul.template.md`、`docs/user.template.md`）
5. 开启记忆自进化（autodream / memory_extract）

> ⚠️ **安全提醒**：早期提交曾把 DeepSeek API key 写死在代码里（已进 git 历史）。
> 如果克隆的是旧版本，请先去 DeepSeek 控制台**吊销并重新生成** key；新代码只从
> `backend/.env` 或环境变量读取，绝不写死。

## 💬 使用（类人对话模式）

```bash
# 1) 配置 backend/.env（DEEPSEEK_API_KEY 必填，参考 backend/.env.example）
# 2) 用装有 openai 的 Python 运行（macOS / WSL 均可）
python backend/chat/ohmo_chat.py
```

- 正常聊天：你一句我一句，立即回复
- 倾诉/连续输出：AI 保持倾听（缓存消息不打断），合适时插话，停顿时多句合并一次回复
- 输入 `/quit` 退出

技术实现：`backend/chat/decider.py`（回复时机决策器）+ `backend/chat/ohmo_chat.py`（CLI 入口）。

## 📂 项目结构

```
个人全知Agent/
├── README.md                  # 项目说明（本文件）
├── docs/
│   ├── OHMO_SETUP.md          # 环境搭建 + ohmo 配置 + 验收说明
│   ├── soul.template.md       # SOUL.md 人格模板（高情商/有性格/主动关心）
│   └── user.template.md       # user.md 用户画像模板
├── backend/
│   ├── chat/
│   │   ├── decider.py         # ⭐ 回复时机决策器（reply_now/listening/nudge）
│   │   └── ohmo_chat.py       # 类人对话 CLI 入口（倾听 + 多句一答）
│   ├── users.py               # 多用户数据隔离（沙箱 + 环境隔离 + 文件锁）
│   ├── multi_user.py          # 多用户对话服务（按用户会话状态）
│   ├── evolution.py           # 自主进化（每用户 memory_extract + 守护）
│   ├── server.py              # FastAPI 多用户 HTTP 服务
│   ├── scripts/
│   │   └── acceptance_ohmo.py # 端到端验收脚本（对话→记忆提取→画像沉淀→跨话题召回）
│   └── tests/                 # 单元测试（decider / users / service / server）
├── 记忆系统设计方案.md         # 需求期设计文档（供参考）
└── 项目说明.md                # 原始项目说明
```

> 说明：OpenHarness 作为运行时依赖按 docs 安装，不提交进仓库（见 `.gitignore`）。

## 👥 多用户模式

```bash
python backend/server.py --port 8000   # 启动多用户 HTTP 服务
```

每个用户独立沙箱（数据隔离）+ 每用户自主进化，详见 **[docs/MULTI_USER.md](docs/MULTI_USER.md)**。

## 📚 多学科知识库（ohmo skills）

按项目要求，结合**心理学、医学/中医、玄学/道家、世界观价值观、社会学/人际关系**等影响人发展的学说——
每个学科做成一个 ohmo skill（`~/.ohmo/skills/<学科>/`，含 SKILL.md + 知识文档，对话时渐进披露按需加载）：

| Skill | 覆盖内容 | 来源 |
|---|---|---|
| `daoism` 道家 | 道德经、清静经、抱朴子、河图洛书、庄列文子 | GitHub 开源典籍库 |
| `divination` 玄学 | 周易、八字、奇门遁甲、梅花易数、风水 | GitHub 开源典籍库 |
| `tcm` 医学/中医 | 中医宝典、伤寒论、现代医药、养生调优 | GitHub 开源知识库 |
| `psychology` 心理学 | 人格理论（大五/MBTI/依恋）、情绪管理、认知偏差、共情沟通 | 自建知识框架 |
| `worldview` 世界观 | 论语、君主论、商君书、天道论道（东西方哲学） | GitHub 开源典籍库 |
| `relationships` 人际关系 | 三十六计、五官识人术、社交策略 | GitHub 开源典籍库 |

对话实测（DeepSeek 调用 skills）：
- 问道家 → 引用道德经"宠辱若惊，贵大患若身"解释无为
- 问焦虑 → 给出"命名效应/可控不可控清单/4-7-8呼吸"心理学方法
- 问熬夜气血 → 中医思路"动则生阳/人参养荣丸方向/肝经当令"

## ✅ 端到端验收

```bash
python backend/scripts/acceptance_ohmo.py
```

预期输出：

```
3 轮连续对话        ✅
记忆提取链路        ✅
画像沉淀 ≥3 关键词  ✅
跨话题召回          ✅
```

## 🗺️ Roadmap

- [ ] 模块一：主聊天页（洞察式开场人格问答，从问题中读懂用户）
- [ ] 模块二：游戏模块（棋类/经营模拟/恋爱模拟，记录行为节点）
- [ ] 模块六：位置感知（根据地点做环境感知与主动对话）
- [ ] 多渠道接入（飞书网关）

## 📄 License

MIT
