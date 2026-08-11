"""应用配置：从环境变量 / .env 读取。"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # 数据库（mirrored 模式 WSL 共享 localhost，显式 127.0.0.1 避免 IPv6 ::1 卡住）
    database_url: str = "postgresql+psycopg://omni:omni_dev_pass@127.0.0.1:5432/omniscient"

    # DeepSeek API
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    chat_model: str = "deepseek-v4-flash"
    embedding_model: str = "text-embedding-v3"
    embedding_dim: int = 1024

    # 核心层预算（token）
    core_budget_tokens: int = 1500

    # Dreaming 触发
    dreaming_nightly_hour: int = 3
    dreaming_message_threshold: int = 50

    log_level: str = "INFO"


@lru_cache
def get_settings() -> Settings:
    return Settings()
