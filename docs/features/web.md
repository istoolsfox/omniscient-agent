# Web 界面与多用户功能

> 功能详情文档（承接自 README）。设计系统见根目录 [DESIGN.md](../../DESIGN.md)，产品定义见 [PRODUCT.md](../../PRODUCT.md)。

前端为零依赖单文件 `backend/web/index.html`（LobeChat 气质：暗色玻璃 + 蓝紫渐变 + 呼吸光环），
由 FastAPI 同源伺服。

## 启动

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
python backend/server.py --port 8000      # 或 uvicorn backend.server:build_app --factory
# 浏览器打开 http://127.0.0.1:8000/
```

界面要点：登录即对话、倾听可视化（"正在倾听 · 已缓存 N 条"）、长思考安抚（打字动画+耗时提示）、
主动性关怀专属视觉（"✦ 他主动想到了你"标签，12s 轮询）、深浅主题跟随系统、移动端适配
（安全区/键盘/手势滚动）。

## 登录鉴权（邀请制，多用户）

项目从"单用户直进"升级为**每用户独立 token 的登录制**，适配公网部署：

- **每用户一个 token**：`create_user(user_id, auth_token="...")` 生成，注册表只存 sha256 哈希（`users.py`），
  创建时明文仅返回一次供站长分发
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
# 登录探测（POST，token 走 JSON body 不进访问日志；GET 兼容端点已弃用）：
curl -X POST -H "Content-Type: application/json" \
  -d '{"username":"alice","token":"xxxx"}' http://localhost:8000/v1/auth/login
```

## ChatGPT 式多会话（PostgreSQL）

- 左上角会话按钮 → 会话列表（新建/切换/删除），每轮对话自动绑定会话、首条消息自动生成标题；
  未配置 PostgreSQL 时自动降级为旧的单会话模式
- **自动总结沉淀**：对话落库 `conversations`/`messages`，每 N 条用户消息后台触发滚动摘要 +
  稳定事实提取（写入记忆候选层），越聊越懂你；表结构见 `schema.sql`
- **会话搜索**：`GET /v1/conversations/{user_id}/search?q=...`（pg_trgm 模糊检索标题+消息，
  带相似度排序；UI 侧栏内嵌搜索框）
- 聊天时传 `conv_id` 绑定会话；不传自动新建
- 越权隔离：所有会话操作校验 user_id，他人会话一律 404
- **总结沉淀**：每 N 条用户消息后台触发（滚动摘要 ≤200 字 + 稳定事实提取），事实经 OpenHarness
  分层记忆写入用户记忆桶（`memory_type='user'`，签名去重），无 OpenHarness 时降级 `pending_facts` 表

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

会话端点：`GET/POST /v1/conversations/{user_id}`、`GET/PATCH/DELETE /v1/conversations/{user_id}/{conv_id}`、
`GET /v1/conversations/{user_id}/{conv_id}`（含消息）。

## 管理后台（用量统计）

站长在界面右上角"管理后台"查看 LLM 用量（接口均需站长 token）：

- `GET /v1/admin/usage/overview`：平台总览（调用数 / 总 token / 活跃用户 / 单小时峰值 / 平均延迟 / 24h 分布 / 近 N 天趋势）
- `GET /v1/admin/usage/users`：按用户列表（含零用量用户补零，能看到"谁还没用过"）
- `GET /v1/admin/usage/users/{user_id}`：单用户详情（按类型 / 24h 热力 / 最近请求明细）

用量来源：所有后端可观测的 LLM 调用（回复时机决策 decider / 总结沉淀 sediment / 主动关怀 proactive）
落 `llm_usage` 表逐条审计；主对话（ohmo CLI subprocess）以次数+时长计入（token 后端拿不到）。

## 记忆透明面板（"你知道关于我的什么？"）

顶栏书本图标打开——ohmo 记得你的每一条都摆在明面上，信任不靠黑盒：

- **看**：`GET /v1/memory/{user_id}` 列出记忆层（`.ohmo/memory`，与聊天/沉淀/记忆回调同一真相源）
  的全部条目（标题+正文+更新时间，最近在前）
- **忘**：`DELETE /v1/memory/{user_id}/{title}` 删除单条——删掉他就真的不再记得（containment
  校验防路径穿越，实现见 `adapters/memory_store.py`）
- **教**：`POST /v1/memory/{user_id}` 亲手教他记一件事（如"我对芒果过敏"），走与沉淀事实同一层
- 面板下方同时展示**快要发生的事**（事件型关怀的队列），完事了点一下就销掉

## 每日心情报到（用户自评 ≠ ohmo 自己的情绪）

顶栏爱心图标：6 个 emoji 快选（Russell 环状模型采样点，校准依据见
[../MOOD_CIRCUMPLEX.md](../MOOD_CIRCUMPLEX.md)）+ 可选一句话，一天一条可改口：

- `POST /v1/daily-mood/{user_id}`（报到/改口）、`GET /v1/daily-mood/{user_id}?days=14`（曲线数据）
- 前端用内联 SVG 画 14 天心情曲线（负效价暖红点、正效价蓝紫点），零依赖
- 落 PG `mood_logs` 表（`backend/daily_mood.py`）；未配置 PG 时端点 503、面板仍可看

## 音乐感知（"从你听的歌，看见你的状态"）

> 设计依据：口味↔人格是群体层面的弱相关（Rentfrow & Gosling 的 MUSIC 模型），
> 适合润色画像、不适合贴标签；**何时听什么、怎么听 ↔ 当下状态**才是更强的
> 纵向信号（Spotify Research 2019 / Bristol Mood Music 2025）；悲伤音乐悖论
> （Sachs 2015）——人难过时听伤感的歌要的是"我在"，不是"开心点"。

顶栏音符图标：每日一条"今天在听什么"轻打卡（歌名 + 听感快选 + 可选一句话）：

- **打卡**：`POST /v1/music/{user_id}`；**曲线/记录**：`GET /v1/music/{user_id}?days=14`；
  **一键清除**：`DELETE /v1/music/{user_id}`（听歌史是强身份敏感数据，红线同位置感知）
- 6 个听感快选（燥/轻快/安静/治愈/伤感/发泄）映射 Russell 环状模型坐标，
  与心情报到同一坐标系——听感曲线直接复用心情曲线组件
- **对话注入**：3 天内有打卡时，"用户最近在听《XX》（听感：伤感）"作为背景
  注入 ohmo 的上下文（入口与注入双层净化，注入措辞 400）——他能自然地聊起
  "你循环的那首歌"，但不硬聊
- **关怀转柔**：连续 2 次打卡都是伤感/发泄向时，主动消息顺着音乐轻轻陪
  （`proactive.py` 的 `music_hint`，与心情转柔同通道）
- **偏好沉淀**：聊天里提到喜欢的歌/歌手时，沉淀管线提取为稳定事实进 user.md
- 落 PG `music_logs` 表（`backend/music.py`，懒建）；`delete_user` 联动清库

**音乐人视角的两个深能力（2026-09 二期）**：

- **贴歌词猜听感**（`POST /v1/music/{user_id}/analyze-lyrics`）：本地歌词情感
  词典（歌词语境手工精选 ~250 词 + 二元否定翻转 + 独立能量词表，纯函数零依赖
  零 LLM 成本）——效价×能量平面推荐听感，无命中词绝不瞎猜。词典方法论沿用
  中文情感词典传统（BosonNLP/NTUSD 规则法），能量维度对应速度-唤醒研究
  （Yang 2025）
- **听歌场景与画像**：打卡可选场景（通勤/工作学习/运动/睡前/深夜发呆/怀念
  过去/随便听听，Linnemann 2017：音乐效应高度依赖情境）；画像聚合深夜占比、
  低沉占比、场景分布与**近期对个人基线的漂移**（Spotify Research 2019：
  听歌节律的个人基线与偏离才是状态信号），注入对话与主动关怀
- **音乐知识语料**（`knowledge/music/`，自动接入 RAG 检索）：像懂音乐的朋友
  那样聊歌——乐理常识（大调/小调、速度与唤醒，Jiang 2024）、悲伤音乐悖论的
  陪伴姿势、场景×听感组合状态表、怀旧音乐与自传体记忆（Hennessy 2025）的
  "这首歌连着哪段回忆"对话法

## 语音对话（可选，未配置自动隐藏）

- **语音输入**：输入框左侧麦克风按钮（配置后出现），点一下说话、说完再点一下，
  录音转文字自动填进输入框（可改后发送）；MediaRecorder 采集，浏览器不兼容时隐藏
- **回复朗读**：每条 AI 气泡带"朗读"小按钮，点按播放/停止（mp3 流式返回，前端零依赖）
- 任何 **OpenAI 兼容音频服务**均可用（缺省按硅基流动配：SenseVoiceSmall 听写 +
  CosyVoice2 合成，见 `backend/.env.example` 的 `VOICE_ASR_*`/`VOICE_TTS_*`）；
  复用 openai SDK 零新依赖；未配 key 时端点 503、前端按钮整体隐藏
- **隐私**：录音样本仅用于转发识别，服务端不落盘；样本会发往所配服务商
- 技术实现：`backend/voice.py` + `GET /v1/voice/{user_id}/config`、
  `POST /v1/voice/{user_id}/transcribe`、`POST /v1/voice/{user_id}/speak`（复用聊天限流）
