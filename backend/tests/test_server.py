"""server.py FastAPI 冒烟测试（假 ohmo + 不可达决策 API，per-user token 鉴权）。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402


class ServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"

        cls.ohmo = cls.root / "ohmo"
        cls.ohmo.write_text("#!/bin/sh\necho '模拟回复'\n", encoding="utf-8")
        cls.ohmo.chmod(0o755)
        os.environ["OHMO_BIN"] = str(cls.ohmo)
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        os.environ["DEEPSEEK_BASE_URL"] = "http://127.0.0.1:1"
        # 站长：创建用户/管理端需要站长 token
        cls.admin = users.create_user("admin", "站长", auth_token="admin-token", is_staff=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_http_flow(self) -> None:
        try:
            from fastapi.testclient import TestClient
        except ImportError as exc:
            self.skipTest(f"缺少 httpx: {exc}")

        import server

        app = server.build_app()
        client = TestClient(app)
        admin_headers = {"Authorization": "Bearer admin-token"}

        # 健康检查公开；受保护接口无 token 一律 401
        self.assertEqual(client.get("/health").status_code, 200)
        self.assertEqual(client.get("/v1/users").status_code, 401)

        # 站长创建普通用户（返回其 token）
        r = client.post("/v1/users", json={"user_id": "alice", "display_name": "Alice"},
                        headers=admin_headers)
        self.assertEqual(r.status_code, 201, r.text)
        alice_token = r.json()["token"]
        alice_headers = {"Authorization": f"Bearer {alice_token}"}

        # 非站长 token 访问管理端 → 403
        self.assertEqual(client.get("/v1/users", headers=alice_headers).status_code, 403)

        # 重复创建 → 409
        self.assertEqual(client.post("/v1/users", json={"user_id": "alice"},
                                     headers=admin_headers).status_code, 409)

        # 非法 user_id → 400（路径穿越防护）
        self.assertEqual(client.post("/v1/users", json={"user_id": "../evil"},
                                     headers=admin_headers).status_code, 400)

        # 对话（决策 API 不可达 → 降级；假 ohmo 回复）—— 用自己的 token
        r = client.post("/v1/chat/alice", json={"message": "你好"}, headers=alice_headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(r.json()["reply"], "模拟回复")

        # 用 alice 的 token 访问他人（nobody）路径 → 401（token 与路径 user 不匹配）
        r = client.post("/v1/chat/nobody", json={"message": "hi"}, headers=alice_headers)
        self.assertEqual(r.status_code, 401)

        # 用户列表（站长）
        r = client.get("/v1/users", headers=admin_headers)
        self.assertEqual(r.status_code, 200)
        uids = [u["user_id"] for u in r.json()]
        self.assertIn("alice", uids)
        self.assertIn("admin", uids)

        # 登录探测：正确的（username, token）→ 成功
        r = client.get(f"/v1/auth/login?username=alice&token={alice_token}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["user_id"], "alice")
        # 错误 token → 401
        self.assertEqual(client.get("/v1/auth/login?username=alice&token=wrong").status_code, 401)


if __name__ == "__main__":
    unittest.main()
