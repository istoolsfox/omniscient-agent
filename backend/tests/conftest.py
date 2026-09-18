"""测试全局状态还原（autouse）。

背景：11 个测试类各自在 setUpClass 里改 users.OMNISCIENT_ROOT /
REGISTRY_PATH / 环境变量且不还原——同进程跑全套时顺序耦合，先跑类的
临时目录被 cleanup 后，后跑且未自设的类读到悬空路径（曾让
test_server::test_http_flow 只在全量跑时红）。

这里在每个用例前后快照/还原"测试会动到的全局量"：
- users 模块的两处全局（沙箱根 / 注册表路径）
- 已知会被测试改写的环境变量

不改各测试类自身的 setUp（它们仍优先生效），只保证泄漏不跨用例传播。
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

_TRACKED_ENV = (
    "OHMO_BIN",
    "OMNISCIENT_USER",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "CHAT_MODEL",
    "DATABASE_URL",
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
    # 测试默认与数据库隔离：config 会自动加载 backend/.env——在有 .env 的
    # 机器（服务器）上跑测试若不剥离，delete_user 等新逻辑会真的连上生产库。
    # PG 测试（test_conversations 等）在 setUpClass 里显式设置自己的 DSN。
    os.environ.pop("DATABASE_URL", None)
    yield
    users.OMNISCIENT_ROOT = saved_root
    users.REGISTRY_PATH = saved_reg
    for key, val in saved_env.items():
        if val is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = val
