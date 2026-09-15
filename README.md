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

> ⚠️ **安全提醒**：早期提交曾把 DeepSeek API key 写死在代码里（已进 git 历史），
> `backend/.env` 也曾长期随仓库提交（2026-09 起 `git rm --cached` 出库）。
> **历史中的 key 一律视为已泄露**：请先去 DeepSeek 控制台吊销并重新生成；
> 新代码只从 `backend/.env` 或环境变量读取，绝不写死。历史清洗步骤见
> [deploy/README.md](deploy/README.md) 安全运维一节。

## 🏗️ 架构（分层 + 依赖倒置）

后端按「表现层 → 用例层 → 接口层（core/ports）→ 适配层（adapters）」分层，
高层模块只依赖 `core/ports.py` 里定义的接口，具体实现（进程内 OpenHarness runtime /
子进程 CLI、记忆存取、安全过滤）由 `adapters/factory.py` 组装注入——
换实现只改 factory，高层零改动。全景图与修复清单见 **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**。

| 能力 | 说明 |
|---|---|
| 🛡️ OhmoGateway | inproc（快）主 + subprocess（稳）备的链式网关：沙箱环境隔离（修复进程级环境污染）、全程超时（OHMO_TIMEOUT）、回复安全过滤 |
| 🧠 MemoryStore | `.ohmo/memory` 唯一真相源：沉淀事实/进化提炼/记忆回调/聊天 runtime 同一套记忆（修复沉淀断链） |
| ⏱️ 限流 | 聊天 30 次/分/用户 + 登录 10 次/分/IP（可配），超限 429 |
| 🌊 沉淀 | 水位线持久化（PG `sediment_state`），事实窗口不再依赖"每条消息 2 行"的脆弱假设 |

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

## 🖥️ Web 聊天界面

```bash
# 一键启动（macOS / Linux / WSL）：自动选 Python → 装依赖 → 开浏览器
./start.sh              # 默认 8000 端口，同时启动主动性关怀守护
./start.sh 9000         # 指定端口
NO_PROACTIVE=1 ./start.sh   # 只起 Web 服务

# Windows：双击 start.bat（或命令行 start.bat [端口]）
```

手动方式：

```bash
pip install -r backend/requirements.txt   # fastapi + uvicorn
python backend/server.py --port 8000      # 或 uvicorn backend.server:app --factory
# 浏览器打开 http://127.0.0.1:8000/
```

- **单用户直进**：打开即是对话框，自动加载最近会话（`GET /v1/conversations/{user_id}`）
- **ChatGPT 式多会话**：左上角会话按钮 → 会话列表（新建/切换/删除），每轮对话自动绑定会话、首条消息自动生成标题；未配置 PostgreSQL 时自动降级为旧的单会话模式
- **自动总结沉淀（PostgreSQL）**：对话落库 `conversations`/`messages`，每 N 条用户消息后台触发滚动摘要 + 稳定事实提取（写入记忆候选层），越聊越懂你；表结构见 `schema.sql`
- LobeChat 气质：暗色玻璃 + 蓝紫渐变 + 呼吸光环（头像光环颜色 = AI 状态：思考/倾听/在线）
- **倾听可视化**：AI 决定"先听完再回"时，界面实时显示"正在倾听 · 已缓存 N 条"
- **长思考安抚**：ohmo 回复慢时打字动画 + 耗时提示
- **主动性关怀**：AI 主动消息带"✦ 他主动想到了你"标签降临（12s 轮询）
- 深浅主题跟随系统 + 手动切换；移动端适配（安全区/键盘/手势滚动）
- 零依赖单文件：`backend/web/index.html`，设计系统见 `DESIGN.md`

### 会话存储配置（PostgreSQL，可选）

```bash
# 1. 建库 + 建表
createdb ohmo
psql "$DATABASE_URL" -f schema.sql
# 2. backend/.env 里加：
DATABASE_URL="postgresql://user:pass@localhost:5432/ohmo"
SEDIMENT_EVERY_USER_MSGS=4     # 每 4 条用户消息沉淀一次
CONTEXT_RECENT_MESSAGES=12     # 模型上下文最近消息条数
# 3. 依赖
pip install -r backend/requirements.txt   # 新增 psycopg[binary,pool]
```

- 会话端点：`GET/POST /v1/conversations/{user_id}`、`GET/PATCH/DELETE /v1/conversations/{user_id}/{conv_id}`、`GET /v1/conversations/{user_id}/{conv_id}`（含消息）
- **会话搜索**：`GET /v1/conversations/{user_id}/search?q=...`（pg_trgm 模糊检索标题+消息，带相似度排序；UI 侧栏内嵌搜索框）
- 聊天时传 `conv_id` 绑定会话；不传自动新建
- 越权隔离：所有会话操作校验 user_id，他人会话一律 404
- **总结沉淀**：每 N 条用户消息后台触发（滚动摘要 ≤200 字 + 稳定事实提取），事实经 OpenHarness 分层记忆写入用户记忆桶（`memory_type='user'`，签名去重），无 OpenHarness 时降级 `pending_facts` 表

### 登录鉴权（邀请制，多用户）

项目从"单用户直进"升级为**每用户独立 token 的登录制**，适配公网部署：

- **每用户一个 token**：`create_user(user_id, auth_token="...")` 生成，注册表只存 sha256 哈希（`users.py`），创建时明文仅返回一次供站长分发
- **前端登录遮罩**：打开即要求 用户名+token；token 存 `localStorage`（`ohmo_auth`）；错误 token 显示提示
- **新用户引导问卷**：首次登录弹出 5 个小问题（称呼/日常/爱好/陪伴偏好/作息），
  答案写入 user.md「基础印象」段落 + 沉淀进记忆层，让 ohmo 一开始就懂你一点；
  可随时跳过（`backend/onboarding.py`，纯确定性不依赖 LLM）
- **越权隔离**：每个请求 Bearer token 必须属于路径中的 user_id（A 的 token 打不开 B 的路径，401）
- **站长角色**：`is_staff=True` 用户可见顶部"管理后台"按钮

```bash
# 管理员创建一个用户并取回 token（token 仅显示一次，线下发给对方）
curl -X POST -H "Authorization: Bearer <站长token>" \
  http://localhost:8000/v1/users -d '{"user_id":"alice","display_name":"Alice"}'
# → {"user_id":"alice","token":"xxxx","is_staff":false}
# 重置某用户 token：
curl -X POST -H "Authorization: Bearer <站长token>" http://localhost:8000/v1/users/alice/token
# 登录探测：
curl "http://localhost:8000/v1/auth/login?username=alice&token=xxxx"
```

### 管理后台（用量统计）

站长在界面右上角"管理后台"查看 LLM 用量（接口均需站长 token）：

- `GET /v1/admin/usage/overview`：平台总览（调用数 / 总 token / 活跃用户 / 单小时峰值 / 平均延迟 / 24h 分布 / 近 N 天趋势）
- `GET /v1/admin/usage/users`：按用户列表（含零用量用户补零，能看到"谁还没用过"）
- `GET /v1/admin/usage/users/{user_id}`：单用户详情（按类型 / 24h 热力 / 最近请求明细）

用量来源：所有后端可观测的 LLM 调用（回复时机决策 decider / 总结沉淀 sediment / 主动关怀 proactive）落 `llm_usage` 表逐条审计；主对话（ohmo CLI subprocess）以次数+时长计入（token 后端拿不到，见会话存储配置）。

### 拟人化感知层（awareness）

`backend/awareness.py` 提供三块纯函数感知，喂给主动性关怀以贴合语气：

| 能力 | 说明 | 开关 |
|---|---|---|
| 作息感知 | 从会话活跃时间推断起床/入睡窗口、是否夜猫 | 深夜慰问自动柔化 |
| 位置感知（文本） | 从沉淀记忆/会话识别 在家/公司/出差 | 主动消息贴合场景 |
| 位置感知（真实坐标） | 浏览器 Geolocation 显式开启后上报，推断 家/公司/外出 | 顶栏定位按钮，默认关 |
| 关系阶段 | 由相处时长+对话频率+主动关怀算出 初识/熟悉/亲密/默契 | 主动消息称呼与温度随阶段变化 |

配置：`AWARENESS_LATE_HOUR_CUTOFF`（默认 1.0）、`RELATION_MILESTONES_DAYS`（默认 36）

### 位置感知（完整版，隐私优先）

顶栏定位按钮手动开启（默认关，浏览器再授权一次），开启后每 30 分钟上报一次：

- **粗化存储**：服务端收到坐标第一行代码即四舍五入到 2 位小数（≈1.1km 网格），
  原始坐标绝不落盘；表结构见 `schema.sql` 的 `location_events`/`location_labels`
- **简短地名**：Nominatim 反地理编码（免 key，每网格只查一次并缓存），失败留空不影响主流程
- **常在地推断**：夜间高频网格≈家、工作日白天≈公司/常在地；当前在别处=外出
  （`awareness.infer_place` 纯函数 + `locations.place_summary`，主动消息自动贴合"在外面呢"）
- **一键清除**：再点按钮即关闭并删光该用户全部位置数据（`DELETE /v1/location/{user_id}`）
- 需要 PostgreSQL（复用 `DATABASE_URL`）；未配置时端点返回 503，其余功能不受影响

## 🧠 记忆透明面板 & 每日心情报到

### 记忆透明（"你知道关于我的什么？"）

顶栏书本图标打开——ohmo 记得你的每一条都摆在明面上，信任不靠黑盒：

- **看**：`GET /v1/memory/{user_id}` 列出记忆层（`.ohmo/memory`，与聊天/沉淀/记忆回调同一真相源）
  的全部条目（标题+正文+更新时间，最近在前）
- **忘**：`DELETE /v1/memory/{user_id}/{title}` 删除单条——删掉他就真的不再记得（containment
  校验防路径穿越，实现见 `adapters/memory_store.py`）
- **教**：`POST /v1/memory/{user_id}` 亲手教他记一件事（如"我对芒果过敏"），走与沉淀事实同一层
- 面板下方同时展示**快要发生的事**（事件型关怀的队列），完事了点一下就销掉

### 每日心情报到（用户自评 ≠ ohmo 自己的情绪）

顶栏爱心图标：6 个 emoji 快选（Russell 环状模型采样点）+ 可选一句话，一天一条可改口：

- `POST /v1/daily-mood/{user_id}`（报到/改口）、`GET /v1/daily-mood/{user_id}?days=14`（曲线数据）
- 前端用内联 SVG 画 14 天心情曲线（负效价暖红点、正效价蓝紫点），零依赖
- 落 PG `mood_logs` 表（`backend/daily_mood.py`）；未配置 PG 时端点 503、面板仍可看

## 🎙️ 语音对话（可选，未配置自动隐藏）

- **语音输入**：输入框左侧麦克风按钮（配置后出现），点一下说话、说完再点一下，
  录音转文字自动填进输入框（可改后发送）；MediaRecorder 采集，浏览器不兼容时隐藏
- **回复朗读**：每条 AI 气泡带"朗读"小按钮，点按播放/停止（mp3 流式返回，前端零依赖）
- 任何 **OpenAI 兼容音频服务**均可用（缺省按硅基流动配：SenseVoiceSmall 听写 +
  CosyVoice2 合成，见 `backend/.env.example` 的 `VOICE_ASR_*`/`VOICE_TTS_*`）；
  复用 openai SDK 零新依赖；未配 key 时端点 503、前端按钮整体隐藏
- **隐私**：录音样本仅用于转发识别，服务端不落盘；样本会发往所配服务商
- 技术实现：`backend/voice.py` + `GET /v1/voice/{user_id}/config`、
  `POST /v1/voice/{user_id}/transcribe`、`POST /v1/voice/{user_id}/speak`（复用聊天限流）

## 🆘 危机信号识别与求助路由（安全底线）

以倾诉陪伴为核心的产品必须有这张安全网。纯函数检测（`backend/core/crisis.py`，零 LLM 成本）：

- **两级识别**：高危（自杀/自伤意念与计划："不想活了""打算跳楼"）与中危（强烈绝望/负担感：
  "撑不下去""觉得自己是累赘"）；口语误报先剥离再匹配（"累死了/想死你了/你去死吧"不触发），
  全部模式可穷举测试
- **安全优先于拟人**：高危消息**跳过倾听决策立即回应**——"多句一答"的节奏让路；
  同时给 ohmo 注入陪伴守则（放下俏皮、接住情绪、不说教，自然带出求助资源）
- **求助路由不依赖 LLM 自觉**：响应附带 `crisis.resources`（全国心理援助热线 12356、
  北京 010-82951332、希望24热线 400-161-9995、紧急 120/110），前端确定性渲染求助卡片
- 覆盖 Web（`multi_user.py`）与 CLI（`ohmo_chat.py`）两条对话链路

## 🌤️ 主动性关怀（Proactive Care）

**Agent 不再只是被动应答——它会主动想到你。**

| 触发器 | 行为 |
|---|---|
| 早安（06:30–09:30）/ 午餐（11:30–13:30）/ 晚餐（17:00–19:30） | 到点主动问候一句，结合你的画像带点小俏皮 |
| 夜深休息（22:15–23:24） | 提醒别熬太久，早点睡 |
| 长时间沉默（白天 ≥6 小时没说话） | 轻声问候近况 |
| 记忆回调 | 到点重提你之前说过的某件事，追问近况 |
| **你说过的事（事件型关怀）** | 聊天里提到"下周三面试""周末搬家"，沉淀管线自动提取日期入 `user_events` 表；**前一晚**与**当天**各轻轻提一次，完事了可手动销掉 |

**情绪转柔**：连续 3 次每日心情报到都是低落/烦躁时，主动消息自动换成"轻轻陪着"的语气——不追问、不说教、不强行 cheer up。

**防打扰护栏**（全部通过才会发）：
- 安静时段 23:30–07:00 一律沉默
- 你正在对话中（15 分钟内有活动）绝不打断
- 同类窗口每天最多一次；两条主动消息间隔 ≥3 小时；每日 ≤4 条

```bash
# 常驻调度（独立进程，配合 CLI 或 HTTP 使用）
python backend/proactive.py --daemon
# 手动跑一轮看效果
python backend/proactive.py --once
```

投递通道：
- **CLI**：`ohmo_chat.py` 运行中后台线程自动接收，主动消息会实时打印出来
- **HTTP**：`GET /v1/proactive/{user_id}?since=<offset>` 轮询拉取（Web/移动端用）

生成失败自动降级为内置模板语，调度永不阻塞。技术实现：`backend/proactive.py`。

## 🎮 游戏中心（6 款真·可玩游戏）

Web 界面右上角游戏手柄图标打开，全部图形化、支持键盘 + 触屏：

| 游戏 | 玩法 | ohmo 观察什么 |
|------|------|--------------|
| **2048** | 滑动合并数字，冲击 2048（经典配色 + 合并动画 + 最佳分） | 策略风格：守角还是乱凑、耐心 |
| **贪吃蛇** | canvas 吃食物变长，速度递增，空格暂停 | 风险偏好：贪食冲长度 vs 稳健苟活 |
| **五子棋** | 15 路棋盘 vs 启发式 AI（会挡你的冲三、会做自己的活三），支持悔棋 | 思维节奏：每步思考时长、攻守风格 |
| **猜拳** | 5 局 3 胜，一阶马尔科夫学你的套路 | 行为模式：连出、输后反应 |
| **大富翁** | 20 天经营一家小店：进货/定价/宣传/升级店面，随机事件（旺季/雨天/网红探店），看谁净资产最高 | 长线思维：现金流管理、升级投入、囤货还是稳健 |
| **恋爱模拟** | 8 个心动抉择，影响 TA 的心动与信任，结局由点滴积累决定（告白成功/成为朋友/遗憾收场） | 恋爱思维：共情/真诚 vs 莽撞/冷淡、共情率 |

游戏中心还内置**「我的分析」面板**：跨游戏行为统计、画像标签（每条带数据依据）、
成就墙（15 枚徽章）、目标推断、最近对局轨迹——游戏数据全部可回看。

**游戏画像反哺对话**：每次终局，行为分析（标签/战绩/目标）会自动同步进用户画像
`user.md` 的标记段落——ohmo 聊天与主动关怀时能自然引用你的游戏行为
（"你猜拳连出三次石头""五子棋还没开张"），真正闭环"游戏即画像输入"。

**聊天唤起游戏**：聊天里说"我们来玩一把五子棋吧""来局猜拳"，对应游戏面板
自动打开（ohmo 照常回复你）；说"玩游戏/来一局"则打开游戏中心。

**每一步行为都落盘**（`games/<游戏>.jsonl`：开始/每次操作/随机事件/终局/悔棋…），终局后 ohmo
会根据对局数据在聊天里给你一句性格观察——游戏即画像输入（对应模块二设计要求：
棋类考验思维逻辑、大富翁类经营模拟考验长线思维、恋爱模拟考验恋爱思维，理性与感性都齐了）。

```bash
# API 也可直接用（白名单校验）
POST /v1/games/{user_id}/log       {"game":"g2048","type":"move","data":{...}}
POST /v1/games/{user_id}/insight   {"game":"gomoku"}
```

技术实现：`backend/games/rps.py`（猜拳引擎）+ `backend/games/store.py`（事件存储）
+ `backend/games/insight.py`（分游戏洞察）+ Web 游戏中心面板。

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
│   ├── proactive.py           # ⭐ 主动性关怀（时间窗触发 + 防打扰护栏）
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

## 📚 多学科知识库（常驻手册 + 检索注入）

按项目要求，结合**心理学、医学/中医、玄学/道家、世界观价值观、社会学/人际关系、
人生哲学、思维认知、人文社科**等影响人发展的学说构建知识语料
（`backend/knowledge/` 下 9 个学科、37 份文档）。

交付方式为「**两层知识架构**」（skill 渐进加载已退役，原因与数据见
[docs/KNOWLEDGE_RAG.md](docs/KNOWLEDGE_RAG.md)——skill 工具在 inproc 主路径
不可调，且实测模型自主选择漏调 41%+调偏 26%）：

1. **常驻行为手册**：`knowledge/MANUAL.md`（对话原则/话题分诊/安全红线/AI 身份规则）
   每轮必在注入，行为底色不依赖检索命中；
2. **检索注入（RAG）**：用户消息 → 本地向量检索（`adapters/knowledge_retriever.py`）
   → top-3 知识段落随对话注入。按标题切块 335 段，跨学科自动召回。

| 组件 | 说明 |
|---|---|
| 语料 | `backend/knowledge/<学科>/`：daoism 道家 / divination 玄学 / tcm 中医 / psychology 心理学 / worldview 世界观 / relationships 人际 / philosophy 人生哲学 / thinking 思维认知 / humanities 人文社科 |
| 嵌入 provider | `EMBEDDING_PROVIDER=auto`：配置任一 OpenAI 兼容 /embeddings 端点（百炼/火山/硅基流动/本地 Ollama）→ 语义检索；未配置 → 零依赖词法检索（纯标准库底座） |
| 评测 | 27 条典型话术回归：词法 hit@3 **78%**（skill 路线基线 33%）；`python backend/scripts/eval_knowledge.py` |
| 退役/恢复 skill 模式 | `python backend/scripts/install_knowledge.py`（缺省清理已装知识 skill；`--with-skills` 恢复） |

多用户模式下知识为全局共享（不做用户隔离），检索与注入不增加任何用户数据面。

安装语料后无需其它步骤：`start.sh` 启动即生效；改了语料跑
`python backend/knowledge/build_index.py --force`（或重启服务自动重建词法索引）。

安装（写入 OpenHarness 用户级技能目录 `$OPENHARNESS_CONFIG_DIR/skills`，即本机 `~/.openharness/skills`）：

```bash
python backend/scripts/install_knowledge.py                # 本机主用户
python backend/scripts/install_knowledge.py --all-users    # 全部沙箱用户
```

多用户模式下，skill 会随 `user_env` 注入的 `OPENHARNESS_CONFIG_DIR` 落到各沙箱
`users/<id>/.openharness/skills/`，实现每用户独立知识库。

### 开放数据集接入（awesome-public-datasets 精选）

```bash
python backend/scripts/fetch_classics.py    # Gutenberg 公版古籍：道德经/庄子故事/论语/易经全文 → 各 skill references/classics/
python backend/scripts/fetch_open_data.py   # 八字纳音30术语(CC-BY4.0) + 136款中国茶(非商业)  → references/data/
```

运行时客户端：

- `backend/nutrition.py` —— 食物营养查询（Open Food Facts 免 key；USDA FDC 可选 `FDC_API_KEY`）。
  `python3 backend/nutrition.py 可乐` → 让养生建议有硬数字；
- `backend/wikidata.py` —— Wikidata 实体查询（CC0，中文标签），多学科问答的实体消歧骨架。

方法论应用：

- `mood.py` 的 describe() 按 **Russell 情绪环状模型**象限命名复合情绪（烦躁=高唤醒×负效价），
  校准依据见 [docs/MOOD_CIRCUMPLEX.md](docs/MOOD_CIRCUMPLEX.md)；
- `games/analysis.py` 新增**连败检测**（tilt 口径，平局不打断）与**会话爆发分析**
  （60 分钟间隔切分会话），产出"越挫越勇/沉浸式玩家"等画像标签。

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

- [x] 模块一：主聊天页（类人对话 + ChatGPT 式多会话 + PostgreSQL 总结沉淀 + 新用户引导问卷）
- [x] 模块二：游戏模块（棋类/猜拳/2048/贪吃蛇 + 大富翁经营模拟 + 恋爱模拟，行为节点全量落盘 + 终局洞察 + 画像反哺对话）
- [x] 记忆管线打通 OpenHarness 分层记忆（沉淀事实写入用户记忆桶，签名去重；无 OpenHarness 时降级 pending_facts 表）
- [x] 位置感知（完整版）：Geolocation 显式开启 → ~1.1km 粗化网格 → 家/公司/外出推断，主动消息贴合场景；默认关、一键清除
- [x] 事件型主动关怀（聊天里提到的未来事件 → 前一晚/当天各提醒一次）+ 记忆透明面板（可看/可删/可教）+ 每日心情报到（14 天曲线 + 连续低落关怀转柔）
- [x] 语音对话（ASR 听写 + 气泡朗读，OpenAI 兼容服务可选配）+ 危机信号识别与求助路由（高危免倾听 + 热线卡片，口语零误报）
- [ ] 多渠道接入（飞书网关）
- [ ] 游戏事件入库 PG（game_events 表，当前 JSONL 全量读在单用户量级下够用）

## 🔒 部署安全与数据备份

- HTTPS：服务器 nginx 443 自签证书反代（详见 [deploy/README.md](deploy/README.md)），`https://118.178.142.2/`（浏览器首次需信任证书）
- 备份：服务器每日 04:30 `deploy/backup.sh` 备份 PostgreSQL + 用户沙箱（保留 14 天）；Mac 端 `deploy/pull_backup.sh` 随时拉回本机

## 📄 License

MIT
