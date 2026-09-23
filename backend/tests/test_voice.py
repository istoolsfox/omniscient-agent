"""语音（voice.py）与端点的测试：假 OpenAI 客户端，不依赖真实音频服务。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402
from voice import (  # noqa: E402
    MAX_AUDIO_BYTES,
    VoiceUnavailable,
    _clean_tts_text,
    asr_available,
    synthesize,
    transcribe_bytes,
    tts_available,
)


class VoiceConfigTestCase(unittest.TestCase):
    def test_unavailable_without_key(self) -> None:
        with mock.patch.dict(os.environ, {"VOICE_ASR_API_KEY": "", "VOICE_TTS_API_KEY": ""}):
            self.assertFalse(asr_available())
            self.assertFalse(tts_available())

    def test_available_with_key(self) -> None:
        with mock.patch.dict(os.environ, {"VOICE_ASR_API_KEY": "sk-x", "VOICE_TTS_API_KEY": "sk-y"}):
            self.assertTrue(asr_available())
            self.assertTrue(tts_available())


class VoicePureTestCase(unittest.TestCase):
    def test_clean_tts_strips_markdown(self) -> None:
        self.assertEqual(_clean_tts_text("**你好**，`code`。"), "你好，code。")
        self.assertEqual(_clean_tts_text("   "), "")

    def test_transcribe_rejects_oversize(self) -> None:
        with self.assertRaises(ValueError):
            transcribe_bytes(b"x" * (MAX_AUDIO_BYTES + 1))

    def test_transcribe_rejects_empty(self) -> None:
        with self.assertRaises(ValueError):
            transcribe_bytes(b"")

    def test_transcribe_requires_key(self) -> None:
        with mock.patch.dict(os.environ, {"VOICE_ASR_API_KEY": ""}):
            with self.assertRaises(VoiceUnavailable):
                transcribe_bytes(b"abc")

    def test_transcribe_with_fake_client(self) -> None:
        captured: dict = {}

        class FakeTranscriptions:
            def create(self, *, model, file):
                captured.update(model=model, file=file)

                class R:
                    text = " 你好呀 "

                return R()

        class FakeClient:
            audio = type("audio", (), {"transcriptions": FakeTranscriptions()})()

        got = transcribe_bytes(b"audio-bytes", "a.webm", "audio/webm", client=FakeClient())
        self.assertEqual(got, "你好呀")
        name, data, ctype = captured["file"]
        self.assertEqual((name, data, ctype), ("a.webm", b"audio-bytes", "audio/webm"))

    def test_synthesize_voice_normalization_and_clean(self) -> None:
        captured: dict = {}

        class FakeSpeech:
            def create(self, **kwargs):
                captured.update(kwargs)

                class R:
                    content = b"mp3-bytes"

                return R()

        class FakeClient:
            audio = type("audio", (), {"speech": FakeSpeech()})()

        got = synthesize("**你好**，在吗？", client=FakeClient())
        self.assertEqual(got, b"mp3-bytes")
        self.assertEqual(captured["input"], "你好，在吗？")
        # 裸音色名自动展开为 "模型:音色" 的服务商约定
        self.assertIn(":", captured["voice"])
        self.assertTrue(captured["voice"].endswith(":alex"))

    def test_synthesize_empty_after_clean(self) -> None:
        with self.assertRaises(ValueError):
            synthesize("***", client=object())


class VoiceEndpointTestCase(unittest.TestCase):
    """HTTP 层：未配置 503 / 配置后走假客户端、限流复用聊天预算。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    _seq = iter(range(1000))

    def _client_and_headers(self):
        try:
            from fastapi.testclient import TestClient
        except ImportError as exc:
            self.skipTest(f"缺少 httpx: {exc}")
        import server

        try:
            admin = users.create_user(f"vadmin{os.getpid()}", auth_token="Test-Token-Voice1", is_staff=True)
        except users.UserExistsError:
            admin = users.get_user(f"vadmin{os.getpid()}")
        uid = f"vuser{os.getpid()}{next(self._seq)}"
        app = server.build_app()
        client = TestClient(app)
        r = client.post("/v1/users", json={"user_id": uid},
                        headers={"Authorization": "Bearer Test-Token-Voice1"})
        self.assertEqual(r.status_code, 201, r.text)
        return client, {"Authorization": f"Bearer {r.json()['token']}"}, uid

    def test_voice_endpoints_disabled_without_env(self) -> None:
        client, h, uid = self._client_and_headers()
        env = {k: "" for k in ("VOICE_ASR_API_KEY", "VOICE_TTS_API_KEY")}
        with mock.patch.dict(os.environ, env):
            cfg = client.get(f"/v1/voice/{uid}/config", headers=h).json()
            self.assertEqual(cfg, {"asr": False, "tts": False})
            self.assertEqual(client.post(f"/v1/voice/{uid}/transcribe", headers=h,
                                         content=b"abc").status_code, 503)
            r = client.post(f"/v1/voice/{uid}/speak", headers=h, json={"text": "你好"})
            self.assertEqual(r.status_code, 503)

    def test_voice_endpoints_with_fake_backend(self) -> None:
        client, h, uid = self._client_and_headers()
        env = {"VOICE_ASR_API_KEY": "sk-a", "VOICE_TTS_API_KEY": "sk-t"}
        import voice

        with mock.patch.dict(os.environ, env):
            self.assertEqual(client.get(f"/v1/voice/{uid}/config", headers=h).json(),
                             {"asr": True, "tts": True})
            original = (voice.transcribe_bytes, voice.synthesize)
            voice.transcribe_bytes = lambda *a, **k: "转出来的话"
            voice.synthesize = lambda text, **k: b"fake-mp3"
            try:
                r = client.post(f"/v1/voice/{uid}/transcribe", headers=h,
                                content=b"audio", )  # Content-Type 缺省按 webm 处理
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json(), {"text": "转出来的话"})
                r = client.post(f"/v1/voice/{uid}/speak", headers=h, json={"text": "嗨"})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers["content-type"], "audio/mpeg")
                self.assertEqual(r.content, b"fake-mp3")
            finally:
                voice.transcribe_bytes, voice.synthesize = original

    def test_transcribe_empty_body_400(self) -> None:
        client, h, uid = self._client_and_headers()
        with mock.patch.dict(os.environ, {"VOICE_ASR_API_KEY": "sk-a"}):
            self.assertEqual(client.post(f"/v1/voice/{uid}/transcribe",
                                         headers=h).status_code, 400)


    def test_transcribe_accepts_bytearray(self) -> None:
        """HTTP 端点流式累读传 bytearray：SDK 边界必须强转 bytes（线上实测修复）。"""
        import voice as voice_mod

        captured = {}

        class _FakeResp:
            text = "你好"

        class _FakeAudio:
            def create(self, *, model, file):
                captured["file"] = file
                return _FakeResp()

        class _FakeCompletions:
            pass

        class _FakeChat:
            pass

        class _FakeClient:
            audio = type("A", (), {"transcriptions": _FakeAudio()})()

        out = voice_mod.transcribe_bytes(bytearray(b"fake-audio-bytes-1234"),
                                         "audio.webm", "audio/webm",
                                         client=_FakeClient())
        self.assertEqual(out, "你好")
        # 传给 SDK 的必须是 bytes（multipart 编码不接受 bytearray）
        self.assertIsInstance(captured["file"][1], bytes)


if __name__ == "__main__":
    unittest.main()
