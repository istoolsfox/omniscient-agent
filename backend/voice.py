"""语音（ASR 输入 + TTS 回复）——OpenAI 兼容音频接口的轻封装。

任何实现了 /audio/transcriptions 与 /audio/speech 的 OpenAI 兼容服务商都可用
（默认按硅基流动配：SenseVoiceSmall 听写 + CosyVoice2 合成，国内直连、价格低）；
用户有别的供应商（火山/百炼等 OpenAI 兼容网关）改 env 即可，代码零改动。

配置（backend/.env，未配 API key 时语音整体关闭、端点 503）：
- VOICE_ASR_BASE_URL   默认 https://api.siliconflow.cn/v1
- VOICE_ASR_API_KEY    必填才开 ASR
- VOICE_ASR_MODEL      默认 FunAudioLLM/SenseVoiceSmall
- VOICE_TTS_BASE_URL   默认同 ASR
- VOICE_TTS_API_KEY    必填才开 TTS
- VOICE_TTS_MODEL      默认 FunAudioLLM/CosyVoice2-0.5B
- VOICE_TTS_VOICE      默认 alex（自动展开为 "模型名:alex" 的服务商约定格式）

隐私提示：语音样本会发往所配的第三方 ASR 服务商做识别（README 有说明）。
客户端复用 openai SDK（项目既有依赖），不引入新包。
"""

from __future__ import annotations

import re
from typing import Any

from config import getenv

ASR_BASE_URL_DEFAULT = "https://api.siliconflow.cn/v1"
ASR_MODEL_DEFAULT = "FunAudioLLM/SenseVoiceSmall"
TTS_BASE_URL_DEFAULT = "https://api.siliconflow.cn/v1"
TTS_MODEL_DEFAULT = "FunAudioLLM/CosyVoice2-0.5B"
TTS_VOICE_DEFAULT = "alex"

MAX_AUDIO_BYTES = 15 * 1024 * 1024   # 15MB：几十分钟录音也够，防大文件打爆内存
MAX_TTS_CHARS = 1000                 # 单次合成上限（聊天气泡本来就短）


class VoiceUnavailable(RuntimeError):
    """语音未配置/依赖缺失——端点层映射为 503。"""


def _asr_cfg() -> dict[str, str | None]:
    return {
        "base_url": getenv("VOICE_ASR_BASE_URL", ASR_BASE_URL_DEFAULT) or ASR_BASE_URL_DEFAULT,
        "api_key": getenv("VOICE_ASR_API_KEY", ""),
        "model": getenv("VOICE_ASR_MODEL", ASR_MODEL_DEFAULT) or ASR_MODEL_DEFAULT,
    }


def _tts_cfg() -> dict[str, str | None]:
    return {
        "base_url": getenv("VOICE_TTS_BASE_URL", TTS_BASE_URL_DEFAULT) or TTS_BASE_URL_DEFAULT,
        "api_key": getenv("VOICE_TTS_API_KEY", ""),
        "model": getenv("VOICE_TTS_MODEL", TTS_MODEL_DEFAULT) or TTS_MODEL_DEFAULT,
        "voice": getenv("VOICE_TTS_VOICE", TTS_VOICE_DEFAULT) or TTS_VOICE_DEFAULT,
    }


def asr_available() -> bool:
    return bool(_asr_cfg()["api_key"])


def tts_available() -> bool:
    return bool(_tts_cfg()["api_key"])


def _client(base_url: str, api_key: str) -> Any:
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise VoiceUnavailable(f"缺少 openai 包: {exc}") from exc
    # 音频调用跑在线程池线程上：SDK 默认 600s 超时，几次挂起就能占满线程池
    return OpenAI(api_key=api_key, base_url=base_url, timeout=60, max_retries=1)


def transcribe_bytes(audio: bytes, filename: str = "audio.webm",
                     content_type: str = "audio/webm", *, client: Any = None) -> str:
    """音频字节 → 文本（OpenAI 兼容 /audio/transcriptions）。

    接受 bytearray（HTTP 端点流式累读的 body）并强转 bytes——openai SDK 的
    multipart 编码遇到 bytearray 会抛伪装成连接错误的异常（2026-09-23 实测）。
    """
    audio = bytes(audio)
    if not audio:
        raise ValueError("空音频")
    if len(audio) > MAX_AUDIO_BYTES:
        raise ValueError("录音太长（超过 15MB），请说短一点")
    cfg = _asr_cfg()
    if client is None and not cfg["api_key"]:
        raise VoiceUnavailable("未配置 VOICE_ASR_API_KEY")
    cli = client or _client(cfg["base_url"], cfg["api_key"])
    resp = cli.audio.transcriptions.create(
        model=cfg["model"],
        file=(filename or "audio.webm", audio, content_type or "audio/webm"),
    )
    text = str(getattr(resp, "text", "") or "").strip()
    if not text:
        raise ValueError("没听清，再试一次？")
    return text


_MD_STRIP = re.compile(r"[`*_>#\[\]]")


def _clean_tts_text(text: str) -> str:
    """去掉 markdown 符号——念出来的是字，不是格式。"""
    return _MD_STRIP.sub("", (text or "")).strip()


def synthesize(text: str, *, client: Any = None) -> bytes:
    """文本 → mp3 字节（OpenAI 兼容 /audio/speech）。"""
    body = _clean_tts_text(text)[:MAX_TTS_CHARS]
    if not body:
        raise ValueError("没有可朗读的内容")
    cfg = _tts_cfg()
    if client is None and not cfg["api_key"]:
        raise VoiceUnavailable("未配置 VOICE_TTS_API_KEY")
    cli = client or _client(cfg["base_url"], cfg["api_key"])
    # 硅基流动等服务的 voice 约定是 "模型名:音色"；写裸音色名时自动展开
    voice = str(cfg["voice"])
    if "/" not in voice and ":" not in voice:
        voice = f"{cfg['model']}:{voice}"
    resp = cli.audio.speech.create(
        model=cfg["model"], voice=voice, input=body, response_format="mp3"
    )
    data = getattr(resp, "content", None)
    if callable(data):  # openai SDK 兼容：部分版本是 read()
        data = resp.read()
    if not data:
        raise ValueError("语音合成返回为空")
    return bytes(data)
