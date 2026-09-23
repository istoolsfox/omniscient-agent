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
        cls.admin = users.create_user("admin", "站长", auth_token="Test-Token-Staff1", is_staff=True)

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
        admin_headers = {"Authorization": "Bearer Test-Token-Staff1"}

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

        # 自助轮换：新 token 生效、旧 token 立即作废、身份保持（非 staff）
        r = client.post("/v1/auth/rotate/alice", headers=alice_headers)
        self.assertEqual(r.status_code, 200, r.text)
        new_token = r.json()["token"]
        self.assertNotEqual(new_token, alice_token)
        r = client.post("/v1/chat/alice", json={"message": "还在吗"},
                        headers={"Authorization": f"Bearer {new_token}"})
        self.assertEqual(r.status_code, 200, r.text)
        r = client.post("/v1/chat/alice", json={"message": "旧token应失效"},
                        headers=alice_headers)
        self.assertEqual(r.status_code, 401)
        alice_token = new_token
        alice_headers = {"Authorization": f"Bearer {new_token}"}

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

    def test_memory_transparency_and_feature_endpoints(self) -> None:
        """记忆透明面板（列/删/教）+ 事件/心情端点的基础行为。"""
        try:
            from fastapi.testclient import TestClient
        except ImportError as exc:
            self.skipTest(f"缺少 httpx: {exc}")

        import server

        app = server.build_app()
        client = TestClient(app)
        admin_headers = {"Authorization": "Bearer Test-Token-Staff1"}
        r = client.post("/v1/users", json={"user_id": "bob", "display_name": "Bob"},
                        headers=admin_headers)
        self.assertEqual(r.status_code, 201, r.text)
        bob_headers = {"Authorization": f"Bearer {r.json()['token']}"}

        # 空记忆
        self.assertEqual(client.get("/v1/memory/bob", headers=bob_headers).json()["entries"], [])
        # 手工放一条记忆文件（记忆层唯一真相源 = .ohmo/memory）
        mem = users.get_user("bob").home / ".ohmo" / "memory"
        mem.mkdir(parents=True, exist_ok=True)
        (mem / "用户爱爬山.md").write_text("用户喜欢周末爬山", encoding="utf-8")
        entries = client.get("/v1/memory/bob", headers=bob_headers).json()["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "用户爱爬山")
        self.assertIn("爬山", entries[0]["content"])

        # 他人路径 → 401（token 与路径 user 不匹配）
        self.assertEqual(client.get("/v1/memory/nobody", headers=bob_headers).status_code, 401)

        # 删除（被遗忘权）→ 再删 404
        r = client.delete("/v1/memory/bob/用户爱爬山", headers=bob_headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(client.get("/v1/memory/bob", headers=bob_headers).json()["entries"], [])
        self.assertEqual(client.delete("/v1/memory/bob/用户爱爬山", headers=bob_headers).status_code, 404)

        # 手动教一条记忆：本环境无 OpenHarness → 503（有则 201）
        r = client.post("/v1/memory/bob", json={"content": "我对芒果过敏"}, headers=bob_headers)
        self.assertIn(r.status_code, (201, 503))

        # 事件 / 心情端点：无 PG → 503；有 PG（前置用例设置了 DATABASE_URL）→ 200
        r = client.get("/v1/events/bob", headers=bob_headers)
        self.assertIn(r.status_code, (200, 503))
        r = client.post("/v1/daily-mood/bob", json={"mood": "great"}, headers=bob_headers)
        self.assertIn(r.status_code, (200, 503))
        # 非法心情 key → 400/503（有 PG 时 pydantic 层即 422）
        r = client.post("/v1/daily-mood/bob", json={"mood": "nope"}, headers=bob_headers)
        self.assertIn(r.status_code, (400, 422, 503))

    def test_knowledge_weights_endpoints(self) -> None:
        """知识域权重：默认均一 → auto 模式拒收手动值 → 切手动后可设 → 越界被钳。"""
        try:
            from fastapi.testclient import TestClient
        except ImportError as exc:
            self.skipTest(f"缺少 httpx: {exc}")

        import server

        client = TestClient(server.build_app())
        admin_headers = {"Authorization": "Bearer Test-Token-Staff1"}
        r = client.post("/v1/users", json={"user_id": "carol", "display_name": "Carol"},
                        headers=admin_headers)
        self.assertEqual(r.status_code, 201, r.text)
        headers = {"Authorization": f"Bearer {r.json()['token']}"}
        url = "/v1/knowledge/carol/weights"

        # 无 token / 他人路径 → 401
        self.assertEqual(client.get(url).status_code, 401)
        self.assertEqual(client.get("/v1/knowledge/nobody/weights", headers=headers).status_code, 401)

        # 默认：auto=True，全员 0.5，学科清单带中文名
        r = client.get(url, headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertTrue(data["auto"])
        self.assertTrue(data["domains"])
        labels = {d["key"]: d["label"] for d in data["domains"]}
        self.assertEqual(labels.get("tcm"), "中医养生")
        self.assertEqual(set(data["values"].values()), {0.5})

        # auto 模式下手动改值 → 400（"勾选 AI 时用户不能自己调整"是硬约束）
        r = client.put(url, json={"values": {"tcm": 0.9}}, headers=headers)
        self.assertEqual(r.status_code, 400, r.text)

        # 只切模式（auto 保持 true）不受影响；带 auto:false 的手动设置生效
        self.assertEqual(client.put(url, json={"auto": True}, headers=headers).status_code, 200)
        r = client.put(url, json={"auto": False, "values": {"tcm": 5.0, "daoism": 0.85, "hack": 1.0}},
                       headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        values = client.get(url, headers=headers).json()["values"]
        self.assertEqual(values["tcm"], 1.0, "超界钳到 1")
        self.assertAlmostEqual(values["daoism"], 0.85)
        self.assertNotIn("hack", values, "未知学科丢弃")

        # 手动模式下再带 values 也合法
        self.assertEqual(
            client.put(url, json={"values": {"tcm": 0.3}}, headers=headers).status_code, 200)


if __name__ == "__main__":
    unittest.main()
