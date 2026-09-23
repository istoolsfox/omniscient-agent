"""新用户引导问卷（onboarding）——"先让 AI 对你有一个基础印象"。

《项目说明.md》模块一：用户进来先回答 AI 几个问题，形成基础印象。
本模块维护每用户 5 个固定问题的状态机，答案做两件事：
1. 以标记段落写入沙箱 .ohmo/user.md（ohmo 每轮对话都读）；
2. 调 conversations.remember_facts 沉淀进记忆层（无 PG 时降级 pending_facts）。

状态存沙箱 .ohmo/onboarding.json；跳过 = 标记完成但不写入任何印象。
全程不依赖 LLM，问题固定、确定性通过。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

START = "<!-- onboarding:start -->"
END = "<!-- onboarding:end -->"
_MAX_ANSWER = 300

# (key, 问题, 输入提示)
QUESTIONS: list[tuple[str, str, str]] = [
    ("称呼", "怎么称呼你好？", "昵称或名字"),
    ("日常", "平时主要在忙什么？", "工作 / 学业 / 项目，一句话就好"),
    ("爱好", "最近有什么爱好，或常玩的游戏？", "随便聊，比如：打羽毛球、玩 2048"),
    ("陪伴偏好", "希望我更偏向哪种陪伴方式？", "多倾听 / 多给建议 / 陪你闲聊"),
    ("作息", "作息上你是夜猫子还是早起型？", "比如：一点睡、七点起"),
]
SECTION_TITLE = "## 基础印象（注册引导问卷）"


def _state_path(user_home: Path) -> Path:
    return user_home / ".ohmo" / "onboarding.json"


def _load_state(user_home: Path) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(user_home).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_state(user_home: Path, state: dict[str, Any]) -> None:
    """原子写（唯一临时名防并发交错截断）。调用方（submit/skip）持沙箱锁，
    整个 load→modify→save 串行化——锁不能放这里：与 _write_user_md_section
    的 lock_home 嵌套会因 flock 同进程不同 fd 自锁死。"""
    path = _state_path(user_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _write_user_md_section(user_home: Path, answers: dict[str, str]) -> None:
    """把答案写进 user.md 标记段落（幂等，整体替换）。

    调用方（submit）持沙箱锁：user.md 同时会被游戏画像同步（profile_sync）
    和 ohmo 运行时读写，read-modify-write 必须互斥，否则整段更新会被并发
    写覆盖丢失。（锁由 submit 统一持有，避免与 lock_home 嵌套自锁死。）
    答案进系统提示词前先过 _suspicious_fact——与 memory_add / sediment /
    evolution 同一道净化防线，注入措辞不落 user.md。
    """
    import re

    from conversations import _suspicious_fact

    clean = {k: v for k, v in answers.items() if not _suspicious_fact(f"用户{k}：{v}")}

    md_path = user_home / ".ohmo" / "user.md"
    if not clean:
        return  # 全部答案可疑：宁可不写印象，不写毒
    section = "\n".join(
        [START, SECTION_TITLE]
        + [f"- {k}：{v}" for k, v in clean.items()]
        + [END]
    )
    pattern = re.compile(re.escape(START) + r"[\s\S]*?" + re.escape(END))
    try:
        base = md_path.read_text(encoding="utf-8")
    except OSError:
        base = ""
    if pattern.search(base):
        new = pattern.sub(section, base)
    else:
        stripped = base.rstrip("\n")
        new = (stripped + "\n\n" if stripped else "") + section + "\n"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = md_path.with_name(f".user.md.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, md_path)


def _remember(user_id: str, answers: dict[str, str]) -> None:
    """答案沉淀进记忆层；无 PG / 无 OpenHarness 时静默跳过。"""
    try:
        from conversations import remember_facts

        remember_facts(
            user_id,
            [f"用户{key}：{val}" for key, val in answers.items()],
        )
    except Exception:
        pass


def status(user_home: Path) -> dict[str, Any]:
    """当前引导进度；done 后 question 为 None。"""
    state = _load_state(user_home)
    if state.get("done"):
        return {"done": True, "step": len(QUESTIONS), "total": len(QUESTIONS), "question": None}
    step = min(int(state.get("step", 0)), len(QUESTIONS))
    done = step >= len(QUESTIONS)
    return {
        "done": done,
        "step": step,
        "total": len(QUESTIONS),
        "question": None if done else QUESTIONS[step][1],
        "hint": None if done else QUESTIONS[step][2],
    }


def submit(user_home: Path, user_id: str, answer: str) -> dict[str, Any]:
    """提交当前题的答案并推进；最后一题提交后写入 user.md + 记忆层。

    整个 load→modify→save 持沙箱锁（防并发双击丢答案/交错写）；
    step 做与 status() 一致的钳制——旧版状态文件残留 step=5 且无 done
    标记时 QUESTIONS[step] 直接 IndexError（负数还会回绕）。
    """
    from users import lock_home

    answer = (answer or "").strip()[:_MAX_ANSWER]
    with lock_home(user_home):
        state = _load_state(user_home)
        if state.get("done"):
            return status(user_home)
        step = _clamp_step(state)
        key, _, _ = QUESTIONS[step]
        answers = dict(state.get("answers") or {})
        if answer:
            answers[key] = answer
        state.update({"step": step + 1, "answers": answers})
        if step + 1 >= len(QUESTIONS):
            state["done"] = True
            _save_state(user_home, state)
            if answers:
                _write_user_md_section(user_home, answers)
        else:
            _save_state(user_home, state)
    # 记忆层写入放锁外：remember_facts 有自己的存储与降级路径
    if state.get("done") and answers:
        _remember(user_id, answers)
    return status(user_home)


def skip(user_home: Path) -> dict[str, Any]:
    """跳过引导：标记完成，不写入任何印象。"""
    from users import lock_home

    with lock_home(user_home):
        state = _load_state(user_home)
        state["done"] = True
        _save_state(user_home, state)
    return status(user_home)


def _clamp_step(state: dict[str, Any]) -> int:
    """step 钳制到 [0, len(QUESTIONS))；越界视为已完成语义（由调用方 done 判断兜底）。"""
    try:
        step = int(state.get("step", 0))
    except (TypeError, ValueError):
        return 0
    return max(0, min(step, len(QUESTIONS) - 1))
