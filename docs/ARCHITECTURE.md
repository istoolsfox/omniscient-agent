# 架构说明（2026-09 大重构后）

本次重构解决审计发现的 P0/P1 问题，并把后端重组为清晰的四层结构，
落实**依赖倒置、高内聚低耦合、单一职责**等设计原则。

## 分层与依赖方向

```
┌─────────────────────────────────────────────────────┐
│ 表现层  server.py（FastAPI 端点，薄）                 │
│         只做协议适配：鉴权/限流映射/错误码/JSON        │
├─────────────────────────────────────────────────────┤
│ 用例层  services/sediment.py（沉淀管线）              │
│         multi_user.py（对话编排）                     │
│         chat/decider.py（回复时机决策）               │
├─────────────────────────────────────────────────────┤
│ 接口层  core/ports.py        ← 高层定义的接口（端口） │
│         core/safety.py       回复安全过滤策略          │
│         core/ratelimit.py    滑动窗口限流器            │
├─────────────────────────────────────────────────────┤
│ 适配层  adapters/ohmo_gateway.py  实现 OhmoGateway    │
│         adapters/memory_store.py  实现 MemoryStore    │
│         adapters/factory.py       组装点（唯一 new 处）│
├─────────────────────────────────────────────────────┤
│ 基础设施 users.py（沙箱/锁/注册表） config.py（.env）  │
│           conversations.py（PG）  proactive/mood/...  │
└─────────────────────────────────────────────────────┘

依赖方向：上层 ──▶ core.ports（接口）；adapters ──▶ 接口 + 基础设施。
高层模块永不 import 具体实现；实现只准在 adapters/factory.py 被组装。
```

### 依赖倒置的落点

| 接口（core.ports） | 实现（adapters） | 注入点 |
|---|---|---|
| `OhmoGateway` | `InprocOhmoGateway` / `SubprocessOhmoGateway` / `ChainedOhmoGateway`（主备） | `MultiUserChatService(gateway=...)` |
| `MemoryStore` | `OhmoWorkspaceMemoryStore`（`.ohmo/memory` 唯一真相源） | `conversations.remember_facts` |
| `ReplySafetyFilter` | `DefaultReplySafetyFilter` | `InprocOhmoGateway(safety_filter=...)` |

收益：测试注入假网关即可模拟慢生成/失败（见 `test_service.py`），
未来换引擎只改 `adapters/factory.py`，高层一行不动。

## 本次修复的问题 ↔ 代码位置

| 级别 | 问题 | 修复 |
|---|---|---|
| P0 | `_run_ohmo_inproc` 的 `os.environ.update` 污染进程全局环境 → 多用户隔离击穿 | `adapters/ohmo_gateway.py`：`sandbox_env` 上下文管理器（进前保存/出时还原，异常也还原）+ 进程级 `_INPROC_LOCK` 串行化所有 inproc 调用 |
| P0 | 沉淀事实写入 OpenHarness 数据目录哈希桶，聊天读不到 → "越聊越懂你"断链 | `adapters/memory_store.py` 统一写 `.ohmo/memory`（与 runtime/evolution/记忆回调同源）；`conversations.remember_facts` 改走 MemoryStore，缺组件降级 PG `pending_facts` |
| P1 | inproc 无超时 → 请求无限挂 | `InprocOhmoGateway`：`asyncio.wait_for(OHMO_TIMEOUT=180s)`，超时返回明确文案 |
| P1 | 聊天接口无限流 → 刷接口烧 LLM 账单 | `core/ratelimit.py` + `MultiUserChatService(rate_limiter=...)`，超限抛 `RateLimitedError` → HTTP 429（默认 30 次/分钟/用户，`CHAT_RATE_LIMIT_PER_MIN` 可调） |
| P1 | 登录 token 走 URL query → 进访问日志 | 新增 `POST /v1/auth/login`（JSON body），前端已切换；GET 仅为兼容保留 |
| P1 | 登录无限流 → 在线猜 token | `login_limiter`（默认 10 次/分钟/IP，`LOGIN_RATE_LIMIT_PER_MIN` 可调） |
| P1 | `proactive._memory_texts` 对 float 调 `.get` 必崩 → 文本位置感知静默失效 | 重写：读 `.ohmo/memory` + 正确解析 `sessions/chat.jsonl` 尾部 |
| P1 | 作息/相识天数读错路径（`.ohmo/sessions/session.jsonl`、`user_home/user.md`） | 统一读自己的 `sessions/chat.jsonl`；`_first_seen` 先读 `.ohmo/user.md` |
| P1 | `backend/.env`（真实 key）入库 git | `.git rm --cached`，`!backend/.env` 特例删除（历史清洗见 deploy/README.md） |
| P2 | 沉淀窗口按"每用户消息 2 行"折算消息 id，合并/失败即错位 | `services/sediment.py`：PG 持久化水位线（`sediment_state` 表），窗口 = (水位线, 快照末尾]，成功才推进 |
| P2 | `_leaks_sensitive` "含 api+key 就拦" 误伤科普回复 | `core/safety.py`：只拦凭据形状（`sk-…`/PEM 头/`api_key=值`），概念讨论放行 |
| P2 | chat.jsonl/outbox.jsonl 无限增长且每次全量读 | `users.tail_lines`（尾部块读）；`last_activity_ts`/`_session_ts`/history 端点全部改尾读 |
| P2 | user.md 并发 read-modify-write 互覆 | `users.lock_home`（唯一实现）+ onboarding/profile_sync 写前持锁；proactive 旧的自制锁删除 |
| P2 | locations 在持连接池连接时做 4s 外部 HTTP | 查缓存/写回/落事件三段短连接，Nominatim 调用移出连接 |
| P2 | ILIKE 通配符未转义 | `conversations._escape_like` |
| P2 | 自定义用户 token 可为弱口令 | `UserCreate.auth_token` 强制 ≥16 位（API 层） |
| P2 | server.py 千行 God 模块 | 沉淀管线抽到 `services/sediment.py`；冷却表改 `SedimentScheduler`（OrderedDict 上限淘汰，会话删除即清理） |

## 新增配置（backend/.env）

| 变量 | 默认 | 说明 |
|---|---|---|
| `OHMO_TIMEOUT` | 180 | 单次 ohmo 生成超时秒数（inproc/subprocess 通用） |
| `CHAT_RATE_LIMIT_PER_MIN` | 30 | 每用户聊天限流（次/分钟） |
| `LOGIN_RATE_LIMIT_PER_MIN` | 10 | 登录尝试限流（次/分钟/IP） |

## 数据库变更

`schema.sql` 新增 `sediment_state` 表（沉淀水位线）；服务启动后首次沉淀会
自动 `CREATE TABLE IF NOT EXISTS`，存量库无需手动迁移（与 `pending_facts` 同策略）。

## 行为不变性

- 对外 API 形状不变（除新增 POST 登录与 429 状态码）；
- `run_ohmo()` 保留为薄壳，老调用方零改动；
- 决策三态（reply_now/listening/nudge）、拟人节奏、情绪注入、游戏画像闭环全部原样。
