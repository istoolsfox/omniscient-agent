"""测试全局状态还原（autouse）。

背景：11 个测试类各自在 setUpClass 里改 users.OMNISCIENT_ROOT /
REGISTRY_PATH / 环境变量且不还原——同进程跑全套时顺序耦合，先跑类的
临时目录被 cleanup 后，后跑且未自设的类读到悬空路径（曾让
test_server::test_http_flow 只在全量跑时红）。

DATABASE_URL 特殊处理（测试永不隐式连生产库）：
- config 导入时会把 backend/.env 灌进 os.environ——在有 .env 的机器
  （服务器）上跑测试，新逻辑（如 delete_user→purge_user_data）会真的
  连上生产库。conftest 导入时记下这个".env 基线"；
- 每个用例前：若当前值仍是基线（=没人显式设置），剥掉；
- 每个用例后：若当前值非基线（=某测试类自设了 TEST_DSN），也剥掉，
  防止跨类泄漏。PG 测试类在 setUpClass 里设置的 DSN 不受影响
  （setUpClass 先于本 fixture 执行，值 ≠ 基线，进入时不剥）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402

# 导入 users（连带 config 加载 .env）后立即抓基线
_BASELINE_DB = os.environ.get("DATABASE_URL")

_TRACKED_ENV = (
    "OHMO_BIN",
    "OMNISCIENT_USER",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "CHAT_MODEL",
    "TEST_DATABASE_URL",
    "KNOWLEDGE_RETRIEVAL",
    "SEDIMENT_EVERY_USER_MSGS",
    "CONTEXT_RECENT_MESSAGES",
    "SEDIMENT_COOLDOWN",
)


@pytest.fixture(autouse=True)
def _restore_globals():
    saved_root = users.OMNISCIENT_ROOT
    saved_reg = users.REGISTRY_PATH
    saved_env = {k: os.environ.get(k) for k in _TRACKED_ENV}
    db_at_entry = os.environ.get("DATABASE_URL")
    if _BASELINE_DB and db_at_entry == _BASELINE_DB:
        os.environ.pop("DATABASE_URL", None)  # .env 泄漏的生产 DSN：测试内不可见
    yield
    users.OMNISCIENT_ROOT = saved_root
    users.REGISTRY_PATH = saved_reg
    for key, val in saved_env.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
    # DATABASE_URL 还原为"进入时的值"：PG 类 setUpClass 只跑一次，
    # 类内第二条用例仍要能用它自设的 DSN（进入时值即测试类设的值）
    if db_at_entry is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = db_at_entry
