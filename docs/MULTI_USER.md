# 多用户架构：数据隔离 + 自主进化

个人全知Agent 从"单机单用户 CLI"升级为**多用户服务**：每个用户独立沙箱，
数据互不可见；自主进化按用户各自提炼记忆；现有类人对话功能全部保留。

## 架构

```
                    ┌─────────────────────────────┐
                    │  FastAPI (backend/server.py) │
                    │  POST /v1/chat/{user_id}     │
                    │  POST /v1/users              │
                    │  POST /v1/evolution/{user_id}│
                    └──────────────┬──────────────┘
                                   │
                    ┌──────────────▼──────────────┐
                    │  MultiUserChatService        │
                    │  每用户独立决策上下文         │
                    └──────────────┬──────────────┘
                                   │ user_env + user_lock
        ┌──────────────────────────┼──────────────────────────┐
        ▼                          ▼                          ▼
  ohmo 子进程（沙箱内）      memory_extract 子进程       会话日志 chat.jsonl
        │                          │                          │
   <OMNISCIENT_ROOT>/users/<user_id>/.openharness   <user_id>/sessions/
   <user_id>/.ohmo（soul/user/memory）               <user_id>/sessions/.watermark
```

## 数据隔离（backend/users.py）

每个用户一个沙箱目录，所有路径由 user_id 推导：

```
<OMNISCIENT_ROOT>/users/<user_id>/
├── .openharness/        # ohmo 运行目录（配置、数据）
├── .ohmo/               # soul.md / user.md / memory/
├── sessions/            # 会话日志（自主进化输入）+ .watermark
├── logs/
└── .lock                # 跨进程文件锁
```

隔离保证：

1. **路径安全**：user_id 只允许 `[a-z0-9_-]` 且字母/数字开头，直接杜绝路径穿越；
2. **进程级隔离**：ohmo / memory_extract 都以子进程运行，注入
   `HOME`、`OHMO_RUN_DIR`、`OPENHARNESS_MEMORY_DIR` 环境变量，进程看不到其他用户目录；
3. **并发安全**：同一用户的写操作用文件锁串行化，不同用户可并行；
4. **注册表原子写**：`users.json` 用临时文件 + rename 写入，避免半写状态。

## 快速开始

```bash
# 1. 依赖（.venv 已建好则跳过）
python3 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt

# 2. 配置 backend/.env（DEEPSEEK_API_KEY 必填；可选 OMNISCIENT_API_TOKEN）

# 3. CLI 方式（本地体验）
.venv/bin/python backend/chat/ohmo_chat.py --user alice

# 4. 每个用户初始化 ohmo 工作区（provider + init + doctor 一条龙）
.venv/bin/python backend/scripts/setup_user.py --user alice --display-name Alice

# 5. HTTP 服务方式（多用户）
.venv/bin/python backend/server.py --host 127.0.0.1 --port 8000
```

> 换新 API key 时：`python backend/scripts/setup_user.py --user alice --provider-only`

## HTTP API

设置 `OMNISCIENT_API_TOKEN` 后，所有接口（除 `/health`）需要
`Authorization: Bearer <token>`。

| 方法 | 路径 | 说明 |
| ---- | ---- | ---- |
| `POST` | `/v1/users` | 创建用户 `{"user_id": "alice", "display_name": "Alice"}` |
| `GET` | `/v1/users` | 用户列表 |
| `DELETE` | `/v1/users/{user_id}?remove_data=true` | 删除用户（默认只删注册表，`remove_data=true` 才删数据） |
| `POST` | `/v1/chat/{user_id}` | 发消息 `{"message": "你好"}`，返回决策与回复 |
| `POST` | `/v1/evolution/{user_id}` | 立即为该用户跑一次进化循环 |
| `GET` | `/health` | 健康检查 |

对话返回示例：

```json
{"decision": "reply_now", "ok": true, "reply": "我在听，你说吧", "pending": 0}
```

`decision` 取值：`reply_now`（立即回复）、`listening`（倾听缓存）、`nudge`（轻插一句）、
`empty`（空消息）；`ok=false` 表示 ohmo 调用失败（回复内容为错误说明）。

## 自主进化（backend/evolution.py）

每个用户独立提炼记忆：

- 对话记录实时追加到沙箱 `sessions/chat.jsonl`；
- 进化循环读取水位线（`sessions/.watermark`）之后的新消息，交给 OpenHarness
  `memory_extract` 提炼为持久记忆，**双层落盘**：
  1. OpenHarness 核心记忆层：`<沙箱>/.openharness/data/memory/.ohmo-*/`；
  2. ohmo 工作区记忆（召回用）：`<沙箱>/.ohmo/memory/`，通过 ohmo 自身的
     `add_memory_entry` 写入（自动去重、更新 MEMORY.md 索引）；
- 提炼在**子进程**内执行并注入沙箱环境，多用户提炼互不污染；
- 提炼失败**不推进水位线**，下个周期自动重试；
- 守护进程：

```bash
.venv/bin/python backend/evolution.py --daemon --interval 3600   # 每 1 小时
.venv/bin/python backend/evolution.py --once                     # 所有用户各跑一次
.venv/bin/python backend/evolution.py --user alice --cycle       # 单用户单次
```

## 未来扩展（已预留接口）

- **PostgreSQL 多租户**：`users.py` 的注册表与沙箱路径是唯一数据入口，后续可把
  注册表换成 SQL 表、把记忆目录换成 pgvector，而不动对话服务；
- **容器级隔离**：需要更强隔离时，把 ohmo/memory_extract 子进程包进
  Docker（每用户一个容器），环境变量注入方式不变；
- **pi 编码 Agent 接入**：作为 ohmo 的一个 tool，沙箱内调用 `pi -p ...`，权限收敛到用户工作目录。

## 已知边界

- 单机部署：决策上下文存在进程内存，服务重启后需重新暖场（ohmo 侧会话仍延续）；
- 用户沙箱默认建在 `~/.omniscient`（`OMNISCIENT_ROOT` 可改），请确保磁盘有配额/备份；
- 本机未安装 OpenHarness 时，进化循环会返回 `failed` 并自动重试，不影响对话。
- 修复前已提炼到核心记忆层的旧记录不会自动进入 ohmo 工作区记忆，需要一次性回填
  （`ohmo memory add` 或重跑一次新对话触发提炼）。
