"""端到端验收脚本（OpenHarness / ohmo 版本）。

验收场景（对应《记忆系统设计方案.md》第 11 节，适配 ohmo 运行时）：
1. 连续对话 3 轮（模拟用户聊爱好/工作/家庭，使用 --continue 保持同一会话）
2. 对话后触发记忆提取（memory_extract）
3. 检查 OpenHarness 核心记忆沉淀（默认 ~/.openharness/data/memory/.ohmo-* 下应有记忆文件）
4. 跨话题召回：问"我喜欢什么运动"应能召回爬山/户外运动记忆

前置：
- ohmo 已配置 deepseek profile（ohmo doctor 显示 configured）
- DEEPSEEK_API_KEY 已设置（backend/.env 或环境变量）

配置（backend/.env 或环境变量，详见 backend/.env.example）：
- OHMO_BIN / OPENHARNESS_SRC / OHMO_RUN_DIR / OPENHARNESS_MEMORY_DIR / OHMO_PROFILE

运行：
    python backend/scripts/acceptance_ohmo.py
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import (  # noqa: E402
    ensure_openharness_importable,
    getenv,
    memory_root,
    ohmo_bin,
    require_env,
    run_cwd,
)

OHMO = ohmo_bin()
RUN_CWD = run_cwd()
PROFILE = getenv("OHMO_PROFILE", "deepseek")
MEMORY_ROOT = memory_root()

# 3 轮高密度对话（ohmo 单轮调用约 40-60s，每轮 120s 超时上限）
# 覆盖：爱好/工作/技术栈/家庭/作息/性格/价值观/焦虑，足够触发记忆沉淀
CHAT_SCRIPT = [
    "我平时特别喜欢爬山，每个周末都会去，上周刚爬了黄山，感觉特别治愈",
    "我在考虑跳槽做 AI 方向，我是学 Java 和 Python 的；我妈在杭州我们每周视频，我爸严肃但很关心我；我作息还行，工作日 11 点半睡，中午必须午睡",
    "我比较内向但跟熟人话多，觉得过程比结果重要；最近有点求职压力，焦虑的时候就去爬山",
]

KEYWORDS = ["爬山", "AI", "Java", "Python", "午睡", "焦虑", "杭州"]


def run_ohmo(prompt: str, *, cont: bool = False) -> tuple[bool, str]:
    """调用 ohmo 单轮对话，返回 (成功?, 输出文本)。"""
    cmd = [OHMO, "--profile", PROFILE, "-p", prompt]
    if cont:
        cmd.append("--continue")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=str(RUN_CWD))
    except subprocess.TimeoutExpired:
        return False, "[TIMEOUT] ohmo 调用超时（120 秒）"
    except OSError as exc:
        return False, f"[FAIL] 无法运行 ohmo（{OHMO}）：{exc}"
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()
        return False, f"[FAIL] ohmo 调用失败（exit {r.returncode}）：{detail[-300:] if detail else '无输出'}"
    return True, r.stdout.strip()


def run_memory_extract(messages: list[str]) -> tuple[int, bool, str]:
    """调用 OpenHarness memory_extract 从对话中提取持久记忆，写入记忆目录。

    返回 (提取条数, 是否跳过, 跳过原因)。0 条可能是"记忆已沉淀，无新记忆可提取"。
    """
    import asyncio

    ensure_openharness_importable()
    from openharness.api.openai_client import OpenAICompatibleClient
    from openharness.engine.messages import ConversationMessage
    from openharness.services.memory_extract import extract_memories_from_turn

    key = require_env("DEEPSEEK_API_KEY", hint="参考 backend/.env.example")
    base_url = getenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")
    model = getenv("CHAT_MODEL", "deepseek-ai/DeepSeek-V4-Flash")

    async def _extract() -> tuple[int, bool, str]:
        client = OpenAICompatibleClient(api_key=key, base_url=base_url)
        try:
            msgs = [ConversationMessage.from_user_text(m) for m in messages]
            result = await extract_memories_from_turn(
                cwd=str(Path.home() / ".ohmo"),
                api_client=client,
                model=model,
                messages=msgs,
                max_records=3,
            )
            records = getattr(result, "records", ())
            return len(records), result.skipped, result.reason
        finally:
            await client.close()

    return asyncio.run(_extract())


def main() -> int:
    if not (os.path.isabs(OHMO) and os.path.isfile(OHMO)) and not shutil.which(OHMO):
        print(
            f"[FAIL] 找不到 ohmo 可执行文件: {OHMO}\n"
            "       请按 docs/OHMO_SETUP.md 安装 OpenHarness，或设置 OHMO_BIN 环境变量。"
        )
        return 1
    try:
        require_env("DEEPSEEK_API_KEY", hint="参考 backend/.env.example 创建 backend/.env")
    except RuntimeError as exc:
        print(f"[FAIL] {exc}")
        return 1

    # 1. 连续对话 3 轮（同一会话）
    print("=== 第 1 步：连续对话 3 轮（--continue 保持会话）===")
    for i, msg in enumerate(CHAT_SCRIPT, 1):
        ok, out = run_ohmo(msg, cont=(i > 1))
        if not ok or not out:
            print(f"[FAIL] 第 {i} 轮对话失败: {out[:120]}")
            return 1
        print(f"  第 {i} 轮 OK（回复 {len(out)} 字）")
        time.sleep(0.3)
    print("[OK] 3 轮对话全部成功")

    # 2. 触发记忆提取（模拟 ohmo 后台 memory_extract）
    #    0 条可能是"记忆已沉淀，无新记忆可提取"（正常跳过，不判失败）
    print("=== 第 2 步：触发记忆提取（memory_extract）===")
    try:
        count, skipped, reason = run_memory_extract(CHAT_SCRIPT)
    except Exception as exc:
        print(f"[FAIL] 记忆提取调用异常: {exc}")
        return 1
    status = "跳过" if skipped else "完成"
    print(f"  提取结果: {count} 条（{status}）原因: {reason or '-'}")
    print("[OK] 记忆提取链路正常")

    # 3. 检查记忆沉淀（OpenHarness 核心记忆目录）
    print("=== 第 3 步：检查记忆沉淀 ===")
    memory_dirs = sorted(glob.glob(str(MEMORY_ROOT / ".ohmo-*")))
    if not memory_dirs:
        print(f"[FAIL] 未找到 OpenHarness 记忆目录（{MEMORY_ROOT}/.ohmo-*）")
        return 1
    corpus = ""
    for d in memory_dirs:
        for f in sorted(glob.glob(os.path.join(d, "*.md"))):
            if os.path.basename(f) == "MEMORY.md":
                continue
            try:
                with open(f, encoding="utf-8") as fh:
                    corpus += fh.read()
            except OSError:
                continue
    hit = [k for k in KEYWORDS if k in corpus]
    print(f"  记忆目录: {memory_dirs}")
    print(f"  记忆命中关键词: {hit}")
    if len(hit) < 3:
        print(f"[FAIL] 记忆沉淀不足（命中 {len(hit)}/{len(KEYWORDS)} 个关键词，至少需 3 个）")
        return 1
    print("[OK] 记忆已沉淀（≥3 个画像关键词）")

    # 4. 跨话题召回
    print("=== 第 4 步：跨话题召回（'我喜欢什么运动'）===")
    ok, out = run_ohmo("我喜欢什么运动？你记得吗", cont=True)
    if not ok:
        print(f"[FAIL] 召回调用失败: {out[:120]}")
        return 1
    print(f"  召回回复: {out[:200]}")
    if any(k in out for k in ("爬山", "户外", "运动")):
        print("[OK] 跨话题召回命中（回复提到爬山/户外/运动）")
    else:
        print("[FAIL] 跨话题召回未命中")
        return 1

    print("\n=== 验收通过 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
