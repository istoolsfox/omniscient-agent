"""users.py 多用户数据隔离单元测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402


class UsersTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        # 重定向沙箱根目录与注册表（函数引用模块级变量）
        users.OMNISCIENT_ROOT = self.root
        users.REGISTRY_PATH = self.root / "users.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_validate_rejects_dangerous_ids(self) -> None:
        for bad in ("../evil", "a/b", "a b", "UPPER", "", ".", "..", "a:b", "x" * 65):
            with self.assertRaises(ValueError):
                users.validate_user_id(bad)

    def test_validate_accepts_normal_ids(self) -> None:
        self.assertEqual(users.validate_user_id("alice-1"), "alice-1")
        self.assertEqual(users.validate_user_id(" bob_2 "), "bob_2")

    def test_create_provisions_sandbox(self) -> None:
        u = users.create_user("alice", "Alice")
        for sub in (".openharness", ".ohmo", ".ohmo/memory", "sessions", "logs"):
            self.assertTrue((u.home / sub).is_dir(), sub)
        self.assertTrue((u.home / ".ohmo" / "soul.md").is_file())
        self.assertTrue((u.home / ".ohmo" / "user.md").is_file())
        self.assertTrue((u.home / ".lock").is_file())
        self.assertEqual(users.get_user("alice").display_name, "Alice")

    def test_duplicate_raises(self) -> None:
        users.create_user("alice")
        with self.assertRaises(users.UserExistsError):
            users.create_user("alice")

    def test_env_isolation_between_users(self) -> None:
        a = users.create_user("alice")
        b = users.create_user("bob")
        ea, eb = users.user_env(a), users.user_env(b)
        self.assertNotEqual(ea["HOME"], eb["HOME"])
        self.assertNotEqual(ea["OHMO_RUN_DIR"], eb["OHMO_RUN_DIR"])
        self.assertNotEqual(ea["OPENHARNESS_MEMORY_DIR"], eb["OPENHARNESS_MEMORY_DIR"])
        self.assertEqual(ea["OMNISCIENT_USER"], "alice")
        self.assertIn(str(a.home), ea["OHMO_RUN_DIR"])
        self.assertIn(str(b.home), eb["OPENHARNESS_MEMORY_DIR"])

    def test_lock_roundtrip(self) -> None:
        a = users.create_user("alice")
        with users.user_lock(a):
            pass

    def test_session_log_roundtrip(self) -> None:
        a = users.create_user("alice")
        users.append_session_log(a, "user", "你好")
        users.append_session_log(a, "assistant", "我在")
        rows = users.read_session_log(a)
        self.assertEqual([r["role"] for r in rows], ["user", "assistant"])

    def test_delete_removes_data(self) -> None:
        a = users.create_user("alice")
        home = a.home
        users.append_session_log(a, "user", "x")
        users.delete_user("alice", remove_data=True)
        self.assertFalse(home.exists())
        with self.assertRaises(users.UserNotFoundError):
            users.get_user("alice")

    def test_get_user_falls_back_when_registry_home_tampered(self) -> None:
        """回归：注册表 home 被篡改指向沙箱外时，get_user 必须回落到标准沙箱路径。"""
        u = users.create_user("tampered")
        # 模拟注册表被篡改
        reg = users._read_registry_unlocked()
        reg["tampered"]["home"] = "/tmp/evil-destination"
        users._write_registry_unlocked(reg)
        got = users.get_user("tampered")
        self.assertEqual(got.home.resolve(), (self.root / "users" / "tampered").resolve())
        self.assertNotEqual(str(got.home), "/tmp/evil-destination")

    def test_staff_batch_authenticate(self) -> None:
        """站长 token 批量校验：命中返回 staff 用户；错 token / 空 / 非 staff 均拒绝。"""
        plain_token = users.create_user("boss", is_staff=True).auth_token
        users.create_user("worker")  # 非 staff：其 token 不应通过站长校验

        hit = users.authenticate_staff_token(plain_token)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.user_id, "boss")
        self.assertTrue(hit.is_staff)

        self.assertIsNone(users.authenticate_staff_token("definitely-not-a-token"))
        self.assertIsNone(users.authenticate_staff_token(""))


    def test_registry_cache_coherent_after_write(self) -> None:
        """回归：注册表 mtime 读缓存必须随写失效——否则 create/delete 之后
        仍读到旧注册表（写方主动清空缓存，读方键含路径+mtime+size）。"""
        users.create_user("cache-u")
        self.assertEqual(users.get_user("cache-u").user_id, "cache-u")
        users.delete_user("cache-u")
        with self.assertRaises(users.UserNotFoundError):
            users.get_user("cache-u")
        # 再建同名：缓存不得把已删条目复活
        users.create_user("cache-u")
        self.assertIn("cache-u", [u.user_id for u in users.list_users()])

    def test_delete_user_keeps_registry_when_pg_purge_fails(self) -> None:
        """回归：删用户必须先清 PG、最后删注册表——PG 清理失败时用户仍在
        注册表里、删除可重试（旧版先删注册表，失败后 UserNotFoundError 卡死）。"""
        import os
        from unittest import mock

        users.create_user("del-u")
        import conversations  # noqa: F401 — 真模块可导入（.venv 有 psycopg）

        with mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://set-for-branch"}), \
             mock.patch("conversations.purge_user_data", side_effect=RuntimeError("pg down")):
            with self.assertRaises(RuntimeError):
                users.delete_user("del-u", remove_data=True)
        # 关键断言：注册表条目还在（重试可达），不是已被删掉
        self.assertEqual(users.get_user("del-u").user_id, "del-u")
        # PG 恢复（remove_data=False 走纯注册表删除）后可完成删除
        users.delete_user("del-u")
        with self.assertRaises(users.UserNotFoundError):
            users.get_user("del-u")

    def test_chat_log_rotation_adjusts_watermark(self) -> None:
        """回归：chat.jsonl 轮转必须同步扣减 evolution 水位线——否则轮转后
        水位线悬在新文件之外，新消息全部被误判"已处理"（静默丢提炼）。"""
        from unittest import mock

        u = users.create_user("rot-u")
        path = u.home / "sessions" / "chat.jsonl"
        wm = u.home / users.WATERMARK_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for i in range(10):
                fh.write(f'{{"role":"user","content":"m{i}"}}\n')
        wm.write_text("8", encoding="utf-8")

        with mock.patch.object(users, "CHAT_LOG_KEEP_LINES", 5):
            users._rotate_chat_log(path, wm)

        self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 5)
        # 水位线 = 8 - 轮转删掉的 5 行 = 3（指向同一条消息，对齐不丢）
        self.assertEqual(wm.read_text(encoding="utf-8").strip(), "3")

        # 回归（审查 P1）：水位线落在被删段内（wm=2 < removed=5）时必须归零——
        # 旧版此分支不写，旧值悬在新文件之外，新文件前 2 行（未处理）被永久跳过
        with path.open("w", encoding="utf-8") as fh:
            for i in range(10):
                fh.write(f'{{"role":"user","content":"r{i}"}}\n')
        wm.write_text("2", encoding="utf-8")
        with mock.patch.object(users, "CHAT_LOG_KEEP_LINES", 5):
            users._rotate_chat_log(path, wm)
        self.assertEqual(wm.read_text(encoding="utf-8").strip(), "0")

    def test_custom_token_entropy(self) -> None:
        # 红队实测弱口令与蓝队误杀面（回归锚点）
        bad = ["admin12345678", "123456abcdef", "aaaaaaaaaaaa", "517355173173111",
               "Test-Token-Admin1"]   # 含独立 "admin" 片段 → 拒
        for b in bad:
            with self.assertRaises(ValueError, msg=b):
                users.assert_acceptable_custom_token(b)
        ok = ["517355173173Qq", "Badminton-2026", "zpx-9f3k2m8q1w"]
        for o in ok:
            users.assert_acceptable_custom_token(o)   # 不抛即过


if __name__ == "__main__":
    unittest.main()
