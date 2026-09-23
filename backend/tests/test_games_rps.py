"""石头剪刀布游戏引擎与 API 测试（假随机 + 假 LLM，不依赖网络）。"""

from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import threading
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402
from games.rps import (  # noqa: E402
    BEST_OF,
    MOVES,
    RpsGame,
    ai_pick,
    judge,
    predict_next,
)


class RpsEngineTestCase(unittest.TestCase):
    def test_judge_rules(self) -> None:
        self.assertEqual(judge("rock", "scissors"), "user_win")
        self.assertEqual(judge("scissors", "paper"), "user_win")
        self.assertEqual(judge("paper", "rock"), "user_win")
        self.assertEqual(judge("rock", "paper"), "ai_win")
        self.assertEqual(judge("rock", "rock"), "draw")
        with self.assertRaises(ValueError):
            judge("fire", "rock")

    def test_markov_needs_samples(self) -> None:
        self.assertIsNone(predict_next(["rock", "rock"]))
        dist = predict_next(["rock", "rock", "rock", "rock"])
        self.assertIsNotNone(dist)
        self.assertAlmostEqual(max(dist.values()), dist["rock"], places=9)

    def test_markov_strategy_counters_prediction(self) -> None:
        # 用户连续 4 次石头 → 预测下一拳石头 → AI 应出布
        pick, strategy = ai_pick(["rock"] * 4, rng=random.Random(7))
        self.assertEqual(strategy, "markov")
        self.assertEqual(pick, "paper")

    def test_full_match_flow_and_logging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            game = RpsGame(home)
            self.assertFalse(game.state()["active"])

            game.start()
            self.assertTrue(game.state()["active"])

            rng = random.Random(42)  # 确定性随机
            rounds = 0
            while True:
                st = game.state()
                if not st["active"] or st.get("finished"):
                    break
                game.move("rock", rng=rng)
                rounds += 1
                self.assertLessEqual(rounds, BEST_OF)

            # 全量节点落盘：start + moves + end
            rows = [json.loads(l) for l in (home / "games" / "rps.jsonl").read_text().splitlines()]
            types = [r["type"] for r in rows]
            self.assertEqual(types[0], "start")
            self.assertEqual(types[-1], "end")
            self.assertEqual(types.count("move"), rounds)
            end = rows[-1]
            self.assertIn(end["winner"], ("user", "ai", "draw"))
            self.assertEqual(len(end["user_move_seq"]), rounds)

            # 终局后内存清空，需要重新 start
            self.assertFalse(game.state()["active"])
            with self.assertRaises(RuntimeError):
                game.move("rock")
            game.start()  # 可再开
            self.assertTrue(game.state()["active"])

    def test_move_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = RpsGame(Path(tmp))
            game.start()
            with self.assertRaises(ValueError):
                game.move("fire")

    def test_concurrent_moves_respect_match_rules(self) -> None:
        """回归：多线程并发出拳不能穿透 5 局 3 胜赛制（曾打出 8 回合）。"""
        with tempfile.TemporaryDirectory() as tmp:
            game = RpsGame(Path(tmp))
            game.start()
            errors: list[str] = []

            def punch() -> None:
                try:
                    game.move("rock")
                except RuntimeError:
                    pass  # 对局已结束，属正常
                except Exception as exc:  # noqa: BLE001
                    errors.append(str(exc))

            threads = [threading.Thread(target=punch) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            rows = [json.loads(line) for line in
                    (Path(tmp) / "games" / "rps.jsonl").read_text().splitlines()]
            moves = [r for r in rows if r["type"] == "move"]
            self.assertLessEqual(len(moves), BEST_OF)


class RpsApiTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        os.environ["DEEPSEEK_BASE_URL"] = "http://127.0.0.1:1"
        # per-user token：统一用 "t" 作为各测试用户的 token，并预建一个站长（admin）
        cls.admin = users.create_user("admin", "站长", auth_token="Test-Token-T1", is_staff=True)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    @staticmethod
    def _ensure(uid: str) -> None:
        """确保某用户存在且 token 为 "t"（普通访问路径用）。"""
        try:
            users.create_user(uid, auth_token="Test-Token-T1")
        except users.UserExistsError:
            pass

    def test_api_flow(self) -> None:
        try:
            from fastapi.testclient import TestClient
        except ImportError as exc:
            self.skipTest(f"缺少 httpx: {exc}")

        import server

        client = TestClient(server.build_app())
        h = {"Authorization": "Bearer Test-Token-T1"}
        self._ensure("gamer")

        self.assertEqual(client.get("/v1/games/rps/gamer/state", headers=h).json()["active"], False)
        self.assertEqual(client.post("/v1/games/rps/gamer/start", headers=h).json()["round"], 1)

        r = client.post("/v1/games/rps/gamer/move", json={"choice": "rock"}, headers=h)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn(body["result"], ("user_win", "ai_win", "draw"))
        self.assertFalse(body["finished"])

        # 非法出拳 422（pydantic pattern）
        self.assertEqual(
            client.post("/v1/games/rps/gamer/move", json={"choice": "fire"}, headers=h).status_code,
            422,
        )

        # 不存在/无权访问的用户（token 不匹配路径 user）→ 401
        self.assertEqual(
            client.post("/v1/games/rps/gamer2/move", json={"choice": "rock"}, headers=h).status_code,
            401,
        )
        self._ensure("gamer2")
        self.assertEqual(
            client.post("/v1/games/rps/gamer2/move", json={"choice": "rock"}, headers=h).status_code,
            409,
        )

    def test_api_rejects_invalid_uid_with_400(self) -> None:
        """回归：非法 user_id 在鉴权层被拦（401），不产生 500。"""
        try:
            from fastapi.testclient import TestClient
        except ImportError as exc:
            self.skipTest(f"缺少 httpx: {exc}")

        import server

        client = TestClient(server.build_app())
        h = {"Authorization": "Bearer Test-Token-T1"}
        cases = [
            ("get", "/v1/games/rps/BadID/state", None),
            ("post", "/v1/games/rps/BadID/start", None),
            ("post", "/v1/games/rps/BadID/move", {"choice": "rock"}),
        ]
        for method, path, payload in cases:
            kwargs = {"json": payload} if payload is not None else {}
            r = getattr(client, method)(path, headers=h, **kwargs)
            self.assertEqual(r.status_code, 401, f"{path} -> {r.status_code}: {r.text}")

    def test_insight_cooldown_blocks_llm_spam(self) -> None:
        """回归：洞察端点冷却期内不得重复排队（防脚本刷接口烧 LLM 账单）。"""
        try:
            from fastapi.testclient import TestClient
        except ImportError as exc:
            self.skipTest(f"缺少 httpx: {exc}")

        import server

        client = TestClient(server.build_app())
        h = {"Authorization": "Bearer Test-Token-T1"}
        self._ensure("cooler")
        r1 = client.post("/v1/games/cooler/insight", json={"game": "snake"}, headers=h)
        r2 = client.post("/v1/games/cooler/insight", json={"game": "snake"}, headers=h)
        self.assertEqual(r1.json().get("queued"), True)
        self.assertEqual(r2.json().get("queued"), False, "冷却期内第二次请求应被拒")


if __name__ == "__main__":
    unittest.main()
