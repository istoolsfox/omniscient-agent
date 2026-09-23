# Changelog

本项目所有显著变更记录在此。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

> 说明：本项目未打 git tag，v0.1–v0.4 为按 README 版本徽章与提交历史**回溯整理**的版本线；
> `commit` 列为该版本代表性提交，完整历史 `git log --oneline`（60 commits）。

## [Unreleased]（2026-09-15 ~ 09-18：架构重构与陪伴深化）

- **后端四层架构重构**：表现层/用例层/接口层（core/ports）/适配层（adapters）分层 + 依赖倒置，
  高层模块只依赖接口，组装点唯一（`adapters/factory.py`）；伴随安全修复批次与 `.env` 出库
  （`bcb6d04`，问题↔修复对照表见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)）
- **知识层重构**：「常驻手册 + RAG 检索注入」取代 skill 渐进加载，语料扩至 9 学科 37 份，
  词法检索 hit@3 78%（skill 基线 33%），skill 路线退役（`5050f7e`/`353c445`，详见 docs/KNOWLEDGE_RAG.md）
- **服务端五功能**：语音对话（ASR+TTS）/ 事件型主动关怀 / 记忆透明面板（可看可删可教）/
  每日心情报到（14 天曲线）/ 危机信号识别与求助路由（高危免倾听+热线卡片）（`d0d6a7c`）
- **红蓝对抗审计修复**：护栏统一/环境互斥锁/全链路超时/业务时区（`0a57dbd`）
- **知识域权重**：学科参考度可插拔，用户可调 + AI 自适应（`18698da`）
- **话题约束层 + 注入样本库 v2**：陪伴基座替换编码基座，46 条真实攻击模板回归（`4c724a6`/`5b2813e`）
- **轮次记忆 + 会话隔离**（修 inproc 失忆）+ 预热 + 部署测试门 + 健康告警（`f7f809f`）
- **深度审计修复**：隐私三件套 P0 + 性能/加固 P1-P2 批量（`34941dd`→`4cc3d26`）
- 部署：公网 8000 收口 + nginx body 上限 + `ohmo-proactive` 守护上线（`a62237c`）

## [v0.4]（2026-08-27 ~ 09-04：会话、感知与安全三线并进）

- **ChatGPT 式多会话**：PostgreSQL 会话轮（conversations.py CRUD + 越权隔离 + 滚动摘要/事实沉淀
  + Web 会话抽屉 + 首条自动标题）（`95cc753`）
- **感知层**：作息/位置/关系阶段拟人化感知喂给 proactive；会话搜索（pg_trgm）；沉淀事实接入
  OpenHarness 分层记忆（`51f1671`）
- **per-user token 登录制**：每用户独立 auth_token（sha256 哈希存储）+ 越权 401 + 站长标记 +
  LLM 用量审计与管理后台（decider/sediment/proactive 埋点）（`3f8baca`）
- **Prompt 注入防护体系**：注入防护+记忆投毒拦截+错误脱敏+pending 上限（`d5538e3`），
  纯聊天关闭工具面（`9752145`/`79e6fde`），防护手册见 docs/PROMPT_INJECTION_GUARD.md
- **回复提速**：inproc 主路径 + 关 thinking + 削减拟人延迟（`099ff4a`/`9b96997`/`09a89e3`）
- **游戏中心扩至 6 款**：新增大富翁经营模拟 + 恋爱模拟（`ebb42bd`）
- **六项增强**：画像反哺对话/onboarding 引导问卷/聊天唤起游戏/位置感知/HTTPS/每日备份（`422209b`）
- 部署：sync.sh 一键同步（后改 rsync 全量）、nginx HTTPS + 301、移除 GitHub Actions CI（按需本地 pytest）（`817d3a8`→`c7195f8`）

## [v0.3]（2026-08-21 ~ 08-26：多用户、拟人化与游戏中心）

- **多用户数据隔离 + 自主进化 + OpenHarness 本地化**（`0b7ed7e`）
- **主动性关怀（Proactive Care）**：时间窗触发 + 防打扰护栏 + 生成失败降级模板（`a1c9520`）
- **Web 聊天界面**（LobeChat 气质单文件）+ 服务端路由整合（`677993f`）
- **一键启动**：start.sh（macOS/Linux/WSL）+ start.bat（Windows）（`960d70d`）
- **游戏中心四款**：2048/贪吃蛇/五子棋/猜拳，图形化 + 事件全量落盘 + 对局中 ohmo 实时插嘴（`f391626`/`1d80011`）
- **拟人化 P0 三件套**：情绪状态机（mood.py 双维度+衰减）/ 回复节奏拟人（拆气泡/思考延迟）/ 记忆回调（"突然想起你"）（`a3383b9`）
- **游戏行为分析系统**：轨迹/画像标签/成就墙/目标推断（`d283bf4`）
- 多学科知识库 skills 一代（六科）+ 开放数据集接入（公版古籍/纳音/茶/营养/Wikidata）+ Russell 情绪环状模型校准（`81c4684`/`b4e5746`）
- 安全加固一轮：沙箱删除校验/水位线竞态/测试环境无关化（`30c9f01`）

## [v0.2]（2026-08-13：类人对话模式）

- **类人对话模式（Reply Decision Layer）**：回复时机决策器 decider.py，三态决策
  （reply_now/listening/nudge）+ 多句一答——"用户发几句，AI 回一句"（`3aeb64b`，详见 docs/features/chat.md）

## [v0.1]（2026-08-11：项目落地）

- 一期后端：FastAPI + PostgreSQL 三层记忆系统（`bd37b48`），原始需求见 项目说明.md
- 整体迁移到 OpenHarness（ohmo 运行时），移除自研编排，全部复用框架能力（`9856e07`/`288da71`）
