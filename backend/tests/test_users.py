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


if __name__ == "__main__":
    unittest.main()
