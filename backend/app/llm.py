"""DeepSeek API 客户端：对话 + embedding（OpenAI 兼容协议）。"""
import logging

from openai import OpenAI

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


class LLMClient:
    def __init__(self) -> None:
        self.client = OpenAI(api_key=settings.deepseek_api_key, base_url=settings.deepseek_base_url)

    def chat(self, messages: list[dict], temperature: float = 0.7, max_tokens: int = 1024) -> str:
        """messages: [{"role": "system"|"user"|"assistant", "content": "..."}]
        关闭 DeepSeek 的 thinking 模式，避免思考内容耗尽 max_tokens 导致 content 为空。
        """
        resp = self.client.chat.completions.create(
            model=settings.chat_model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body={"thinking": {"type": "disabled"}},
        )
        return resp.choices[0].message.content or ""

    def embed(self, texts: list[str]) -> list[list[float]]:
        """批量文本 → 向量列表。"""
        if not texts:
            return []
        resp = self.client.embeddings.create(model=settings.embedding_model, input=texts)
        # 按输入顺序返回
        ordered = sorted(resp.data, key=lambda d: d.index)
        return [d.embedding for d in ordered]
