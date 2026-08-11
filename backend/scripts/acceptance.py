"""端到端验收脚本：对话 → 画像 → 跨话题检索。

验收场景（对应《记忆系统设计方案.md》第 11 节）：
1. 连续对话 20 轮（模拟用户聊爱好/工作/家庭）
2. 触发 Dreaming → 核心画像自动生成 ≥3 条
3. 换话题问"我喜欢什么运动" → memory_search 能检索到

前置：backend/.env 中已配置真实 DEEPSEEK_API_KEY。
运行（在 WSL 内）：~/venvs/omniscient/bin/python scripts/acceptance.py
"""
import sys
import time

sys.path.insert(0, ".")

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.memory.dreaming import run_dreaming  # noqa: E402
from app.memory.search import memory_search  # noqa: E402
from app.memory.core import get_active_entries  # noqa: E402

SETTINGS = get_settings()

# 20 轮模拟对话（覆盖爱好/工作/家庭/生活模式/价值观）
CHAT_SCRIPT = [
    "你好呀，今天想跟你聊聊我",
    "我平时特别喜欢爬山，每个周末都会去",
    "上周去爬了黄山，风景真的太美了，感觉特别治愈",
    "工作的话，我最近在考虑跳槽，想找个 AI 相关的方向",
    "其实我是学 Java 和 Python 的，做后端开发",
    "我对 AI 应用落地特别感兴趣，想做 Agent 相关的产品",
    "家人方面，我妈在杭州，我们每周都视频",
    "我爸比较严肃，但是其实很关心我",
    "我作息还行，工作日一般 11 点半睡",
    "中午必须午睡一小会儿，不然下午没精神",
    "我吃东西不太挑，但是特别喜欢辣的",
    "最近在考虑学点心理学，想更了解自己",
    "我这个人比较内向，但是跟熟悉的人话很多",
    "我觉得过程比结果重要，不太喜欢急功近利",
    "最近有点焦虑，可能是求职压力",
    "不过我心态还行，焦虑的时候就去爬山",
    "未来想自己做点 AI 产品，不想一直打工",
    "我觉得帮助别人是很有价值的事",
    "最近在练习早睡，想调整作息",
    "好了，聊了这么多，你觉得你了解我了吗",
]


def main() -> int:
    if not SETTINGS.deepseek_api_key or SETTINGS.deepseek_api_key.startswith("sk-你的"):
        print("[FAIL] 未配置 DEEPSEEK_API_KEY，请先填入 backend/.env 再运行验收")
        return 1

    session_id = None
    with TestClient(app) as client:
        # 1. 连续对话 20 轮
        print("=== 第 1 步：连续对话 20 轮 ===")
        for i, msg in enumerate(CHAT_SCRIPT, 1):
            resp = client.post("/chat", json={"session_id": session_id, "message": msg})
            if resp.status_code != 200:
                print(f"[FAIL] 第 {i} 轮对话失败: {resp.status_code} {resp.text[:120]}")
                return 1
            data = resp.json()
            session_id = data["session_id"]
            if i % 5 == 0 or i == 1:
                print(f"  第 {i} 轮 OK（注入画像 {data['injected_memory_count']} 条，检索 {data['retrieved_memory_count']} 条）")
            time.sleep(0.3)  # 避免触发 API 限流
        print(f"[OK] 20 轮对话全部成功")

        # 2. 触发 Dreaming → 生成画像
        print("=== 第 2 步：触发 Dreaming 生成画像 ===")
        db = SessionLocal()
        try:
            log = run_dreaming(db, 1)
            print(f"  Dreaming: {log.summary if log else '无候选'}")
            entries = get_active_entries(db, 1)
            print(f"  核心画像条目数: {len(entries)}")
            for e in entries:
                print(f"    [{e.category}] {e.content} (conf={e.confidence:.2f})")
            if len(entries) < 3:
                print(f"[FAIL] 画像条目不足 3 条（实际 {len(entries)}）")
                return 1
            print("[OK] 画像生成 ≥3 条")
        finally:
            db.close()

        # 3. 跨话题检索
        print("=== 第 3 步：跨话题检索（'我喜欢什么运动'）===")
        db = SessionLocal()
        try:
            hits = memory_search(db, 1, "我喜欢什么运动", top_k=3)
            print(f"  检索命中 {len(hits)} 条")
            for h in hits:
                print(f"    [{h['source']}] score={h['score']} {h['content'][:40]}")
            if not hits:
                print("[FAIL] 跨话题检索无命中")
                return 1
            print("[OK] 跨话题检索命中")
        finally:
            db.close()

    print("\n=== 验收通过 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
