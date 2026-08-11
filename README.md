# 个人全知Agent 🤖

> 一个会越来越懂你的个人 AI 全能助理：通过聊天、游戏、位置等渠道持续了解你，用长期记忆记住你，并随时间进化陪伴方式。

![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Framework: OpenHarness](https://img.shields.io/badge/framework-OpenHarness-blue)
![Language: Python](https://img.shields.io/badge/language-Python-3776AB)
![Status: v0.1](https://img.shields.io/badge/status-v0.1-orange)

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

## 📂 项目结构

```
个人全知Agent/
├── README.md                  # 项目说明（本文件）
├── docs/
│   ├── OHMO_SETUP.md          # 环境搭建 + ohmo 配置 + 验收说明
│   ├── soul.template.md       # SOUL.md 人格模板（高情商/有性格/主动关心）
│   └── user.template.md       # user.md 用户画像模板
├── backend/scripts/
│   └── acceptance_ohmo.py     # 端到端验收脚本（对话→记忆提取→画像沉淀→跨话题召回）
├── 记忆系统设计方案.md         # 需求期设计文档（供参考）
└── 项目说明.md                # 原始项目说明
```

> 说明：OpenHarness 作为运行时依赖按 docs 安装，不提交进仓库（见 `.gitignore`）。

## ✅ 端到端验收

```bash
cd backend
<OpenHarness>/.venv/bin/python scripts/acceptance_ohmo.py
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
