# 个人全知Agent 🤖

> 一个会越来越懂你的数字孪生式个人 AI 助理：通过聊天、游戏、位置、听歌等渠道持续了解你，
> 用长期记忆记住你，并随时间进化陪伴方式——像一个有性格、懂时机（该陪你、该让你独处）的真朋友。

![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Framework: OpenHarness](https://img.shields.io/badge/framework-OpenHarness-blue)
![Language: Python](https://img.shields.io/badge/language-Python-3776AB)
![Status: v0.4](https://img.shields.io/badge/status-v0.4-blue)

> 写完代码跑 `./check.sh`（密钥 / 调试残留 / 大文件 / ruff）。ruff 基线 53 错待清，红是历史债，不是这次改坏的。

## 核心特性

| 特性 | 一句话 | 详情 |
|---|---|---|
| 💬 类人对话 | 懂得倾听而非有问必答：倾诉时保持倾听、合适时机插话、"用户发几句 AI 回一句" | [features/chat.md](docs/features/chat.md) |
| 🌤️ 主动性关怀 | 早午晚餐/夜深/长时间沉默主动问候；情绪低落自动转柔；防打扰护栏 | [features/care.md](docs/features/care.md) |
| 🧠 感知与记忆 | 作息/位置/关系阶段感知；ChatGPT 式多会话 + 滚动摘要 + 稳定事实沉淀，越聊越懂你 | [features/care.md](docs/features/care.md) · [features/web.md](docs/features/web.md) |
| 🎮 游戏中心 | 6 款可玩游戏（2048/贪吃蛇/五子棋/猜拳/大富翁/恋爱模拟），行为全量落盘，画像反哺对话 | [features/games.md](docs/features/games.md) |
| 📚 多学科知识库 | 9 学科 37 份语料，常驻手册 + RAG 检索注入，学科参考度可调 | [features/knowledge.md](docs/features/knowledge.md) |
| 🛡️ 安全底线 | 危机信号识别 + 求助路由；Prompt 注入防护 + 记忆投毒拦截；每用户 token 越权隔离 | [features/care.md](docs/features/care.md) · [docs/PROMPT_INJECTION_GUARD.md](docs/PROMPT_INJECTION_GUARD.md) |
| 🖥️ Web 界面 | LobeChat 气质单文件：登录遮罩/多会话/倾听可视化/记忆透明面板/心情报到/听歌打卡/语音/管理后台 | [features/web.md](docs/features/web.md) |

**架构原则：直接复用开源轮子，不自研编排/记忆/调度。** 运行时底座是
[OpenHarness](https://github.com/HKUDS/OpenHarness)（Agent harness 框架）：Agent 主循环、
文件式记忆（MEMORY.md + memory/*.md，支持取代归档/过期/去重）、自进化（autodream +
memory_extract）、SOUL.md 人格 + user.md 画像、多渠道网关、43 工具 + skills + MCP。

## 快速开始

```bash
# CLI 类人对话（1 配置 backend/.env 的 DEEPSEEK_API_KEY，2 运行）
python backend/chat/ohmo_chat.py

# Web 一键启动（macOS/Linux/WSL，自动装依赖+开浏览器；Windows 双击 start.bat）
./start.sh            # 默认 8000 端口，同时启动主动性关怀守护
NO_PROACTIVE=1 ./start.sh 9000   # 指定端口 / 只起 Web
```

环境安装与 ohmo 配置（OpenHarness 安装、DeepSeek provider、人格与画像定制、记忆自进化）
见 **[docs/OHMO_SETUP.md](docs/OHMO_SETUP.md)**；服务器部署与备份见
**[deploy/README.md](deploy/README.md)**。

> ⚠️ **安全提醒**：早期提交曾把 DeepSeek API key 写死在代码里（已进 git 历史）。
> **历史中的 key 一律视为已泄露**：请去 DeepSeek 控制台吊销并重新生成；新代码只从
> `backend/.env` 或环境变量读取。历史清洗步骤见 [deploy/README.md](deploy/README.md)。

## 架构（分层 + 依赖倒置）

```
表现层 server.py（FastAPI 端点，薄）→ 用例层 services/ multi_user/ chat/decider
→ 接口层 core/ports.py（高层定义接口）→ 适配层 adapters/（唯一组装点 factory.py）
```

| 要点 | 说明 |
|---|---|
| OhmoGateway | inproc（快）主 + subprocess（稳）备的链式网关：沙箱环境隔离、全程超时（OHMO_TIMEOUT）、回复安全过滤 |
| MemoryStore | `.ohmo/memory` 唯一真相源：沉淀事实/进化提炼/记忆回调/聊天 runtime 同一套记忆 |
| 限流 | 聊天 30 次/分/用户 + 登录 10 次/分/IP（可配），超限 429 |
| 沉淀 | 水位线持久化（PG `sediment_state`），窗口成功才推进 |

全景图、依赖倒置落点、P0-P2 问题↔修复对照表见 **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**。

## 文档

- **[docs/README.md](docs/README.md)** —— 文档地图（按"想跑起来/懂架构/懂功能/懂设计"分流）
- **[CHANGELOG.md](CHANGELOG.md)** —— 版本演进（v0.1 底座 → v0.4 会话感知安全三线 → 架构重构轮）
- 历史稿：[项目说明.md](项目说明.md)（原始需求）、[记忆系统设计方案.md](记忆系统设计方案.md)

## 项目结构

```
├── README.md / CHANGELOG.md
├── DESIGN.md / PRODUCT.md     # 设计语言 / 产品定义
├── schema.sql                 # PostgreSQL 表结构（会话/沉淀/事件/心情/用量/位置）
├── start.sh / start.bat       # 本地一键启动
├── docs/                      # 文档地图 + 架构/多用户/RAG/注入防护/情绪模型 + features/ 功能详情
├── deploy/                    # 部署：sync.sh / backup.sh / systemd / patches
└── backend/
    ├── server.py              # ⭐ FastAPI 多用户 HTTP 服务（表现层，薄）
    ├── core/                  # 领域核心：ports / safety / crisis / ratelimit / 陪伴基座
    ├── adapters/              # 基础设施适配：ohmo_gateway / memory_store / RAG retriever
    ├── services/              # 业务服务：sediment / knowledge_context
    ├── chat/                  # decider（回复时机决策）+ ohmo_chat（CLI 入口）
    ├── games/                 # 游戏中心：引擎/存储/洞察/跨游戏分析/画像反哺
    ├── knowledge/             # 9 域语料 + MANUAL.md + build_index.py
    ├── proactive.py           # ⭐ 主动性关怀（时间窗触发 + 防打扰护栏）
    ├── awareness.py / mood.py / daily_mood.py / music.py / user_events.py / locations.py
    ├── web/index.html         # 前端单页（零依赖）
    ├── scripts/               # 验收/评测/知识安装/健康告警/注入样本库
    └── tests/                 # pytest（本地验证，CI 已按需移除）
```

> OpenHarness 作为运行时依赖按 docs 安装，不提交进仓库（见 `.gitignore`）。

## 端到端验收

```bash
python backend/scripts/acceptance_ohmo.py
# 预期：3 轮连续对话 ✅ / 记忆提取链路 ✅ / 画像沉淀 ≥3 关键词 ✅ / 跨话题召回 ✅
```

## Roadmap

- [x] 主聊天页（类人对话 + ChatGPT 式多会话 + 总结沉淀 + 新用户引导问卷）
- [x] 游戏模块（6 款 + 行为落盘 + 终局洞察 + 画像反哺对话）
- [x] 记忆管线接入 OpenHarness 分层记忆（签名去重 + 降级 pending_facts）
- [x] 位置感知（~1.1km 粗化网格，默认关、一键清除）+ 事件型关怀 + 记忆透明面板
- [x] 每日心情报到 + 音乐感知 + 语音对话 + 危机信号识别与求助路由
- [x] 语音通话模式（豆包式连续对话：VAD 自动断句收音 + TTS 自动播报 + 人声打断）
- [x] 智能识人（行为观察 → 六维结构化报告：性格/动机/风险信号/一致性/建议/信息质量，证据分级 + 确定性护栏）
- [x] 站长控制台 `/admin`（用量监控 + 账号管理 + API Key 重置，独立登录门）
- [x] 评测体系三层（error discovery 人工审查工具 / 确定性护栏 / 回归评测集，见 docs/EVALS.md）
- [ ] 多渠道接入（飞书网关）
- [ ] 游戏事件入库 PG（game_events 表）

## 部署安全与数据备份

HTTPS：服务器 nginx 443 反代（见 [deploy/README.md](deploy/README.md)）；
备份：服务器每日 04:30 备份 PostgreSQL + 用户沙箱（保留 14 天），Mac 端 `deploy/pull_backup.sh` 随时拉回。

## License

MIT
