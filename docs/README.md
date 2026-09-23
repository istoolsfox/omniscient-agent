# omniscient-agent 文档地图

按"你想干什么"分流。全项目文档一览与阅读路径。

## 我想把它跑起来

1. 根目录 [README.md](../README.md) 快速开始（CLI 三行 / Web 一键启动）
2. [OHMO_SETUP.md](OHMO_SETUP.md) —— OpenHarness 安装、DeepSeek provider 配置、ohmo 初始化、
   人格与用户画像定制（soul.md / user.md）、记忆自进化开启
3. [../deploy/README.md](../deploy/README.md) —— 服务器部署与同步（sync.sh / 备份 / HTTPS / 排查经验）

## 我想懂它的架构

| 文档 | 内容 |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | ⭐ 后端四层架构（2026-09 重构后）：分层图、依赖倒置落点、P0-P2 问题↔修复对照表 |
| [MULTI_USER.md](MULTI_USER.md) | 多用户架构：数据隔离（沙箱/环境/文件锁）+ 每用户自主进化 |
| [KNOWLEDGE_RAG.md](KNOWLEDGE_RAG.md) | 知识检索架构：常驻手册 + RAG 注入，skill 路线退役的决策依据与评测数据 |

## 我想懂它的功能

| 文档 | 内容 |
|---|---|
| [features/chat.md](features/chat.md) | 类人对话模式：回复时机决策三态、倾听缓存、多句一答 |
| [features/care.md](features/care.md) | 主动性关怀、感知层（作息/位置/关系阶段）、事件型关怀、危机识别 |
| [features/games.md](features/games.md) | 游戏中心 6 款、行为分析、画像反哺对话 |
| [features/knowledge.md](features/knowledge.md) | 多学科知识库、RAG 检索、知识域权重、开放数据集 |
| [features/web.md](features/web.md) | Web 界面与多用户：登录鉴权、多会话、沉淀配置、管理后台、记忆透明面板、心情报到、音乐感知、语音 |

## 我想懂它的设计

| 文档 | 内容 |
|---|---|
| [../DESIGN.md](../DESIGN.md) | Web 界面设计系统：色彩/字体/组件语法/动效（由已构建页面提炼，记录事实） |
| [../PRODUCT.md](../PRODUCT.md) | 产品定义：谁在用、要做成什么样、必须可见的产品机制 |
| [MOOD_CIRCUMPLEX.md](MOOD_CIRCUMPLEX.md) | 情绪双维度与 Russell 环状模型（mood.py 校准依据） |

## 安全与代码规范

| 文档 | 内容 |
|---|---|
| [PROMPT_INJECTION_GUARD.md](PROMPT_INJECTION_GUARD.md) | Prompt 注入防护手册：市场方案调研、项目现状、剩余风险表 |
| [CODE_PRINCIPLES.md](CODE_PRINCIPLES.md) | 代码原则与风格（本项目唯一标准）——写代码前必读 |

## 模板与历史

| 文档 | 内容 |
|---|---|
| [soul.template.md](soul.template.md) / [user.template.md](user.template.md) | ohmo 人格与用户画像模板（复制到 ~/.ohmo/ 定制） |
| [../项目说明.md](../项目说明.md) | 原始需求（2026-08-10，历史稿） |
| [../记忆系统设计方案.md](../记忆系统设计方案.md) | 需求期记忆设计（历史稿，现状见 ARCHITECTURE.md） |
| [../CHANGELOG.md](../CHANGELOG.md) | 版本演进记录（v0.1 起按提交历史回溯整理） |
