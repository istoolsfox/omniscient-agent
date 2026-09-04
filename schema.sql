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
