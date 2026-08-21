"""server.py FastAPI 冒烟测试（假 ohmo + 不可达决策 API）。"""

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
        os.environ["OMNISCIENT_API_TOKEN"] = "test-token"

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

        # 健康检查公开；设置了 token 时，受保护接口无 token 一律 401
        self.assertEqual(client.get("/health").status_code, 200)
        self.assertEqual(client.get("/v1/users").status_code, 401)
        headers = {"Authorization": "Bearer test-token"}
        self.assertEqual(client.get("/health", headers=headers).json()["status"], "ok")

        # 创建用户
        r = client.post(
            "/v1/users",
            json={"user_id": "alice", "display_name": "Alice"},
            headers=headers,
        )
        self.assertEqual(r.status_code, 201, r.text)

        # 重复创建 → 409
        r = client.post("/v1/users", json={"user_id": "alice"}, headers=headers)
        self.assertEqual(r.status_code, 409)

        # 非法 user_id → 400（路径穿越防护）
        r = client.post("/v1/users", json={"user_id": "../evil"}, headers=headers)
        self.assertEqual(r.status_code, 400)

        # 对话（决策 API 不可达 → 降级；假 ohmo 回复）
        r = client.post("/v1/chat/alice", json={"message": "你好"}, headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(r.json()["reply"], "模拟回复")

        # 不存在用户 → 404
        r = client.post("/v1/chat/nobody", json={"message": "hi"}, headers=headers)
        self.assertEqual(r.status_code, 404)

        # 用户列表
        r = client.get("/v1/users", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([u["user_id"] for u in r.json()], ["alice"])


if __name__ == "__main__":
    unittest.main()
