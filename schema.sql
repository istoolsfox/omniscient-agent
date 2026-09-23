-- ohmo 会话存储 schema（PostgreSQL 12+）
-- 初始化: psql "$DATABASE_URL" -f schema.sql

CREATE EXTENSION IF NOT EXISTS pg_trgm;   -- 会话模糊检索

CREATE TABLE IF NOT EXISTS conversations (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '新对话',
  summary TEXT NOT NULL DEFAULT '',
  msg_count INTEGER NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS messages (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('user','assistant','nudge')),
  content TEXT NOT NULL,
  model TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, id);

-- 沉淀水位线：记录每个会话"事实提取已处理到的消息 id"，
-- 沉淀窗口 = (last_msg_id, 快照末尾]，与"每条用户消息几行"无关（services/sediment.py）
CREATE TABLE IF NOT EXISTS sediment_state (
  conversation_id UUID PRIMARY KEY,
  last_msg_id BIGINT NOT NULL DEFAULT 0,
  -- 滚动摘要水位线：已并入摘要的最大消息 id（增量摘要，services/sediment.py；
  -- 旧库由代码 ALTER TABLE ... ADD COLUMN IF NOT EXISTS 自愈，此处为新建库的完整形态）
  summary_msg_id BIGINT NOT NULL DEFAULT 0,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- LLM 用量审计（管理后台统计）
CREATE TABLE IF NOT EXISTS llm_usage (
  id UUID PRIMARY KEY,
  user_id TEXT NOT NULL,
  usage_type TEXT NOT NULL,           -- decider/sediment/proactive/chat/insight/evolution
  model TEXT NOT NULL DEFAULT '',
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms INTEGER NOT NULL DEFAULT 0,
  detail TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_usage_user ON llm_usage(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_created ON llm_usage(created_at);

-- 位置感知（模块六）：用户显式开启后上报，只存 ~1.1km 粗化网格，绝不存精确坐标
CREATE TABLE IF NOT EXISTS location_events (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id TEXT NOT NULL,
  grid TEXT NOT NULL,                  -- "纬,经" 各保留 2 位小数（≈1.1km 网格）
  label TEXT NOT NULL DEFAULT '',      -- 反地理编码的简短地名（可空，如"杭州市 西湖区"）
  local_date DATE NOT NULL,
  local_hour SMALLINT NOT NULL CHECK (local_hour BETWEEN 0 AND 23),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (user_id, grid, local_date, local_hour)   -- 每网格每小时至多一条，体量极小
);
CREATE INDEX IF NOT EXISTS idx_loc_user ON location_events(user_id, local_date DESC);

-- 网格 → 地名 缓存（外部反地理编码只查一次）
CREATE TABLE IF NOT EXISTS location_labels (
  grid TEXT PRIMARY KEY,
  label TEXT NOT NULL DEFAULT '',
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 事件型主动关怀：用户在聊天里提到的未来事件（面试/搬家/考试…），
-- 沉淀管线提取写入，proactive 守护在当天/前一晚各提醒一次（backend/user_events.py）
CREATE TABLE IF NOT EXISTS user_events (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id TEXT NOT NULL,
  event_text TEXT NOT NULL,            -- "面试" / "搬家"（≤60字）
  event_date DATE NOT NULL,            -- 事件发生的本地日期
  reminded_eve BOOLEAN NOT NULL DEFAULT FALSE,   -- 前一晚（≥20点）已提醒
  reminded_day BOOLEAN NOT NULL DEFAULT FALSE,   -- 当天已提醒
  done BOOLEAN NOT NULL DEFAULT FALSE,           -- 用户确认完成/取消，或日期已过自动完结
  source TEXT NOT NULL DEFAULT 'sediment',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (user_id, event_text, event_date)       -- 反复聊同一件事只存一条
);
CREATE INDEX IF NOT EXISTS idx_user_events ON user_events(user_id, event_date);

-- 每日心情报到（用户自评，非 ohmo 情绪）：一天一条可覆盖更新，
-- valence/energy 用 Russell 环状模型坐标（backend/daily_mood.py）
CREATE TABLE IF NOT EXISTS mood_logs (
  user_id TEXT NOT NULL,
  day DATE NOT NULL,
  valence REAL NOT NULL,               -- -1 低落 ~ +1 愉悦
  energy REAL NOT NULL,                -- 0 疲惫 ~ 1 兴奋
  mood TEXT NOT NULL DEFAULT '',       -- 象限命名，如"开心"/"烦躁"
  note TEXT NOT NULL DEFAULT '',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, day)
);

-- 记忆事实降级暂存（无用户沙箱/ohmo 记忆组件不可用时，conversations.remember_facts
-- 落到这里兜底；代码侧 CREATE TABLE IF NOT EXISTS 懒建，本定义与之等价）
CREATE TABLE IF NOT EXISTS pending_facts (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id TEXT NOT NULL,
  content TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (user_id, content)
);

-- 音乐感知（模块七）：每日听歌打卡——"今天在听什么"。
-- 听感 preset 映射 Russell 环状坐标（backend/music.py）；local_hour 记录打卡
-- 时段（深夜打卡与听感组合是状态信号）。听歌史是强身份敏感数据：
-- DELETE /v1/music/{uid} 一键清除，purge_user_data 联动。
CREATE TABLE IF NOT EXISTS music_logs (
  user_id TEXT NOT NULL,
  day DATE NOT NULL,
  local_hour SMALLINT NOT NULL CHECK (local_hour BETWEEN 0 AND 23),
  track TEXT NOT NULL,                 -- 歌名（自由文本，≤80 字，入口过注入净化）
  preset TEXT NOT NULL,                -- hype/groovy/calm/healing/wistful/venting
  valence REAL NOT NULL,               -- 环状模型坐标
  energy REAL NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  scene TEXT NOT NULL DEFAULT '',      -- 听歌场景（music.SCENES 的 key，可空）
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, day)
);
