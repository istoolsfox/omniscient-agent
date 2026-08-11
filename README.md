# 个人全知Agent

一个会越来越懂你的个人 AI 全能助理：通过聊天、游戏、位置等渠道持续了解你，用长期记忆记住你，并随时间进化陪伴方式。

**架构：直接复用开源轮子 [OpenHarness](https://github.com/HKUDS/OpenHarness)（Agent harness 框架）**，不自研编排/记忆/调度——框架已内置：

- **Agent 主循环**：工具调用循环、自动上下文压缩、多轮执行
- **记忆系统**：OpenClaw 同款文件式记忆（MEMORY.md + memory/*.md，支持取代归档、过期、去重）
- **自进化**：autodream（后台记忆合并）+ memory_extract（自动提炼持久记忆）
- **个人 Agent（ohmo）**：SOUL.md 人格 + user.md 用户画像 + 记忆工作区
- **多渠道网关**：飞书 / Telegram / Discord / QQ / 微信 等 12 个渠道
- **工具生态**：43 个内置工具 + skills 技能系统 + MCP 协议 + 权限审批

## 快速开始

环境安装与 ohmo 配置见 **[docs/OHMO_SETUP.md](docs/OHMO_SETUP.md)**（DeepSeek provider、SOUL/user 配置、记忆自进化开关、验收脚本）。

## 项目结构

```
个人全知Agent/
├── docs/OHMO_SETUP.md        # 环境搭建 + ohmo 配置 + 验收说明
├── backend/scripts/
│   └── acceptance_ohmo.py    # 端到端验收脚本（对话→记忆提取→画像沉淀→跨话题召回）
├── 记忆系统设计方案.md        # 需求期设计文档（供参考）
├── 项目说明.md               # 原始项目说明
└── OpenHarness/             # 运行时框架（不提交进仓库，按 docs 安装）
```

## 验收

```bash
cd backend
/mnt/c/.../OpenHarness/.venv/bin/python scripts/acceptance_ohmo.py
```

预期输出：3 轮对话 ✅ → 记忆提取 ✅ → 画像沉淀 ≥3 关键词 ✅ → 跨话题召回命中 ✅
