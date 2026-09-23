"""conversations 存储层 + server 会话端点的测试。

覆盖：
- 会话 CRUD 与消息落库
- 越权隔离（他人 user_id 不可读/删/改）
- 首条消息自动定标题、nudge 落库
- 摘要/沉淀触发边界（SEDIMENT_EVERY_USER_MSGS）
- 沉淀事实去重
- HTTP 端点（需真实 PG：用 ohmo_test 库，环境变量 DATABASE_URL 注入）

运行：
    DATABASE_URL=postgresql://jintunda@localhost:5432/ohmo_test \
      OHMO_BIN=/path/to/fake ohmo 套件或单独运行本文件
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

TEST_DSN = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://jintunda@localhost:5432/ohmo_test"
)

try:
    from fastapi.testclient import TestClient  # noqa: F401
except ImportError:
    TestClient = None  # type: ignore[assignment]

import conversations as cv  # noqa: E402


def _pg_available(dsn: str) -> bool:
    """探测 PostgreSQL 是否可达；不可达时跳过 PG 相关测试（CI 无 PG 服务也能过）。"""
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


def _apply_schema(dsn: str) -> None:
    import psycopg

    sql = (Path(_BACKEND_DIR).parent / "schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql)


class ConversationStoreTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not _pg_available(TEST_DSN):
            raise unittest.SkipTest(f"PostgreSQL 不可达（{TEST_DSN}），跳过会话存储测试")
        os.environ["DATABASE_URL"] = TEST_DSN
        os.environ["SEDIMENT_EVERY_USER_MSGS"] = "4"
        os.environ["CONTEXT_RECENT_MESSAGES"] = "12"
        _apply_schema(TEST_DSN)

    @classmethod
    def tearDownClass(cls) -> None:
        cv.close_pool()

    def setUp(self) -> None:
        # 每个用例清理会话（级联清消息）与沉淀事实，保证独立
        with cv.pool().connection() as conn:
            conn.execute("DELETE FROM conversations")
            conn.execute("DELETE FROM pending_facts")

    def test_crud_and_ownership(self) -> None:
        c = cv.create_conversation("alice", "标题A")
        self.assertEqual(c.user_id, "alice")
        self.assertTrue(c.id)

        # 越权：他人不可见
        self.assertIsNone(cv.get_conversation(c.id, "bob"))
        self.assertIsNone(cv.get_messages(c.id, "bob"))
        self.assertFalse(cv.rename_conversation(c.id, "bob", "篡改"))
        self.assertFalse(cv.delete_conversation(c.id, "bob"))
        self.assertEqual(cv.get_conversation(c.id, "alice").title, "标题A")

        # 改名 + 删除（本人）
        self.assertTrue(cv.rename_conversation(c.id, "alice", "新标题"))
        self.assertEqual(cv.get_conversation(c.id, "alice").title, "新标题")
        self.assertTrue(cv.delete_conversation(c.id, "alice"))
        self.assertIsNone(cv.get_conversation(c.id, "alice"))

    def test_message_persistence_and_count(self) -> None:
        c = cv.create_conversation("alice")
        cv.append_message(c.id, "user", "你好")
        cv.append_message(c.id, "assistant", "你好呀", model="ohmo")
        cv.append_message(c.id, "user", "第二条")

        msgs = cv.get_messages(c.id, "alice")
        self.assertEqual(len(msgs), 3)
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(msgs[1]["model"], "ohmo")

        conv = cv.get_conversation(c.id, "alice")
        self.assertEqual(conv.msg_count, 3)

        # 回归：get_messages 取"最近" limit 条且保持正序——旧版 ORDER BY id
        # LIMIT 拿的是最旧 N 条，超长会话越聊越看不到最新消息
        for i in range(3, 13):
            cv.append_message(c.id, "user", f"第{i}条")
        tail = cv.get_messages(c.id, "alice", limit=5)
        self.assertEqual(len(tail), 5)
        self.assertEqual(tail[0]["content"], "第8条")
        self.assertEqual(tail[-1]["content"], "第12条")

        # 越权列表隔离
        self.assertEqual(cv.list_conversations("bob"), [])

    def test_sediment_boundary(self) -> None:
        c = cv.create_conversation("alice")
        self.assertFalse(cv.should_sediment(c.id, 4))  # 0 条
        for i in range(3):
            cv.append_message(c.id, "user", f"u{i}")
            cv.append_message(c.id, "assistant", f"a{i}")
        self.assertFalse(cv.should_sediment(c.id, 4))  # 3 条 user → 否
        cv.append_message(c.id, "user", "u3")
        self.assertTrue(cv.should_sediment(c.id, 4))  # 4 条 user → 是
        cv.append_message(c.id, "assistant", "a3")
        cv.append_message(c.id, "user", "u4")
        self.assertFalse(cv.should_sediment(c.id, 4))  # 5 条 → 否

    def test_remember_facts_dedup(self) -> None:
        added1 = cv.remember_facts("alice", ["用户做全栈", "用户做全栈", "用户喜欢暗色"])
        self.assertEqual(len(added1), 2)
        added2 = cv.remember_facts("alice", ["用户做全栈", "全新事实"])
        self.assertEqual(added2, ["全新事实"])

    def test_update_summary(self) -> None:
        c = cv.create_conversation("alice")
        cv.update_summary(c.id, "这是一个摘要")
        self.assertEqual(cv.get_conversation(c.id, "alice").summary, "这是一个摘要")


class ServerConversationEndpointTestCase(unittest.TestCase):
    """HTTP 端点冒烟：假 ohmo + 真 PG（ohmo_test）。"""

    @classmethod
    def setUpClass(cls) -> None:
        if not _pg_available(TEST_DSN):
            raise unittest.SkipTest(f"PostgreSQL 不可达（{TEST_DSN}），跳过会话端点测试")
        os.environ["DATABASE_URL"] = TEST_DSN
        os.environ["SEDIMENT_EVERY_USER_MSGS"] = "4"
        os.environ["CONTEXT_RECENT_MESSAGES"] = "12"
        _apply_schema(TEST_DSN)

        if TestClient is None:
            raise unittest.SkipTest("缺少 httpx")

        os.environ["OMNISCIENT_API_TOKEN"] = "test-token"
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        import users  # noqa: PLC0415

        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"
        cls.ohmo = cls.root / "ohmo"
        cls.ohmo.write_text("#!/bin/sh\necho '模拟回复'\n", encoding="utf-8")
        cls.ohmo.chmod(0o755)
        os.environ["OHMO_BIN"] = str(cls.ohmo)
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        os.environ["DEEPSEEK_BASE_URL"] = "http://127.0.0.1:1"

        import server

        cls.app = server.build_app()
        cls.client = TestClient(cls.app)

        # per-user token：直建用户（admin 站长 + alice/bob 普通）
        cls.admin = users.create_user("admin", "站长", auth_token="Test-Token-Staff1", is_staff=True)
        cls.admin_headers = {"Authorization": "Bearer Test-Token-Staff1"}
        cls.alice = users.create_user("alice", "Alice", auth_token="Test-Token-Alice1")
        cls.bob = users.create_user("bob", "Bob", auth_token="Test-Token-Bob1")
        cls.alice_headers = {"Authorization": "Bearer Test-Token-Alice1"}
        cls.bob_headers = {"Authorization": "Bearer Test-Token-Bob1"}
        cls.headers = cls.alice_headers  # 兼容旧引用（大部分用例操作 alice）

    @classmethod
    def tearDownClass(cls) -> None:
        cv.close_pool()
        cls.tmp.cleanup()

    def setUp(self) -> None:
        with cv.pool().connection() as conn:
            conn.execute("DELETE FROM conversations")

    def test_conversation_flow_over_http(self) -> None:
        # 创建
        r = self.client.post("/v1/conversations/alice", json={"title": "开端"}, headers=self.headers)
        self.assertEqual(r.status_code, 201)
        conv_id = r.json()["id"]

        # 列表
        lst = self.client.get("/v1/conversations/alice", headers=self.headers).json()
        self.assertEqual(len(lst), 1)

        # 聊天（首条自动标题）
        r = self.client.post(
            "/v1/chat/alice",
            json={"message": "帮我记录一下这周的计划", "conv_id": conv_id},
            headers=self.headers,
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["convId"], conv_id)
        self.assertEqual(body["convTitle"], "帮我记录一下这周的计划")

        # 会话详情含消息（user+assistant 各一条）
        d = self.client.get(f"/v1/conversations/alice/{conv_id}", headers=self.headers).json()
        self.assertEqual(len(d["messages"]), 2)
        self.assertEqual(d["messages"][0]["role"], "user")

        # 越权：bob（自己的 token）访问 alice 的会话 → 404（会话归属校验）
        self.assertEqual(
            self.client.get(f"/v1/conversations/bob/{conv_id}", headers=self.bob_headers).status_code,
            404,
        )
        # 越权：bob 删 alice 的会话 → 404
        self.assertEqual(
            self.client.delete(f"/v1/conversations/bob/{conv_id}", headers=self.bob_headers).status_code,
            404,
        )
        # 用 alice 的 token 打开 bob 的路径 → 401（token 与路径 user 不匹配）
        self.assertEqual(
            self.client.get("/v1/conversations/bob", headers=self.headers).status_code,
            401,
        )
        # 无 token
        self.assertEqual(self.client.get("/v1/conversations/alice").status_code, 401)

        # 未带 conv_id 自动建会话
        r2 = self.client.post("/v1/chat/alice", json={"message": "新开一个话题"}, headers=self.headers)
        self.assertTrue(r2.json()["convId"])
        self.assertNotEqual(r2.json()["convId"], conv_id)

        # 会话搜索：命中刚聊的内容
        sr = self.client.get(
            f"/v1/conversations/alice/search?q=计划", headers=self.headers
        )
        self.assertEqual(sr.status_code, 200)
        self.assertTrue(any(item["id"] == conv_id for item in sr.json()))
        # 用 alice 的 token 访问 bob 的搜索 → 401（token 与路径 user 不匹配）
        self.assertEqual(
            self.client.get("/v1/conversations/bob/search?q=x", headers=self.headers).status_code,
            401,
        )

    def _conv_count(self) -> int:
        with cv.pool().connection() as conn:
            return int(conn.execute(
                "SELECT count(*)::int AS n FROM conversations WHERE user_id='alice'"
            ).fetchone()["n"])

    def test_chat_empty_message_no_orphan_conversation(self) -> None:
        """回归：纯空白消息 400 且不建会话行——旧版先建会话再被 append 拒掉，
        留下 0 消息的孤儿会话。"""
        before = self._conv_count()
        r = self.client.post(
            "/v1/chat/alice", json={"message": "   "}, headers=self.headers)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self._conv_count(), before)

    def test_chat_failure_cleans_up_created_conversation(self) -> None:
        """回归：service.chat 抛异常（502）时，本次新建的会话行回滚——
        旧版留下空会话残留在列表里。"""
        import server
        from unittest import mock

        before = self._conv_count()
        with mock.patch.object(server.service, "chat", side_effect=RuntimeError("boom")):
            r = self.client.post(
                "/v1/chat/alice", json={"message": "你好"}, headers=self.headers)
        self.assertEqual(r.status_code, 502)
        self.assertEqual(self._conv_count(), before)

    def test_chat_without_pg_graceful(self) -> None:
        """DATABASE_URL 指向不可达 → 会话端点 503，chat 降级为无会话模式。"""
        import server
        from unittest import mock

        with mock.patch.dict(os.environ, {"DATABASE_URL": ""}):
            app2 = server.build_app()
            c2 = TestClient(app2)
            # chat 正常走假 ohmo，不因 PG 失败而 502
            r = c2.post("/v1/chat/alice", json={"message": "hi"}, headers=self.headers)
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("convId", r.json())
            # 会话端点明确 503
            self.assertEqual(
                c2.get("/v1/conversations/alice", headers=self.headers).status_code, 503
            )


if __name__ == "__main__":
    unittest.main()
