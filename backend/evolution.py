"""每用户自主进化：从沙箱会话日志提炼持久记忆（memory_extract）。

设计：
- 每个用户的会话日志位于 <沙箱>/sessions/chat.jsonl；
- 进化循环读取"水位线"（sessions/.watermark）之后的新消息，交给 OpenHarness
  memory_extract 提炼记忆，写回该用户的记忆目录；
- 提炼在子进程内执行，并通过 user_env 注入用户沙箱环境，保证多用户数据隔离，
  不会互相污染进程级环境变量；
- 同一用户由文件锁串行化，避免与对话写操作并发冲突。

用法：
    python backend/evolution.py --user alice --cycle      # 跑一次该用户进化
    python backend/evolution.py --daemon --interval 3600  # 后台守护（缺省 1 小时）
    python backend/evolution.py --once                    # 所有用户各跑一次后退出
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import getenv, ohmo_bin, ohmo_python, require_env  # noqa: E402
from users import User, env_swap_lock, list_users, user_env, user_lock  # noqa: E402

WATERMARK_FILE = "sessions/.watermark"
PENDING_FILE = "sessions/.pending_messages.json"
MAX_MESSAGES_PER_CYCLE = 20


def _watermark(user: User) -> int:
    path = user.home / WATERMARK_FILE
    if not path.exists():
        return 0
    try:
        return int(path.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        return 0


def _set_watermark(user: User, value: int) -> None:
    path = user.home / WATERMARK_FILE
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(str(value), encoding="utf-8")
    os.replace(tmp, path)  # 原子替换：半截的水位线会被读成 0 → 整段重提炼


def _atomic_write_json(path: Path, payload: list[str]) -> None:
    """并发写同一文件时唯一的自保手段：唯一临时名 + 原子替换。"""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def extract_memories(user: User, messages: list[str]) -> dict[str, Any]:
    """在用户沙箱子进程中执行 memory_extract，返回 {count, skipped, reason}。"""
    pending = user.home / PENDING_FILE
    _atomic_write_json(pending, messages)
    cmd = [
        ohmo_python(),
        str(Path(__file__).resolve()),
        "--user", user.user_id,
        "--extract-from", str(pending),
    ]
    # env 构造与 inproc 的整窗环境交换互斥（跨用户沙箱泄漏的同一道闸）
    with env_swap_lock:
        env = user_env(user)
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300,
            cwd=str(user.home),
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "count": 0, "skipped": False, "reason": "memory_extract 子进程超时（300 秒）"}
    except OSError as exc:
        return {"ok": False, "count": 0, "skipped": False, "reason": f"无法启动子进程: {exc}"}
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()
        return {"ok": False, "count": 0, "skipped": False, "reason": f"memory_extract 失败（exit {r.returncode}）：{detail[-300:]}"}
    try:
        result = json.loads(r.stdout.strip().splitlines()[-1])
        return {
            "ok": bool(result.get("ok", True)),
            "count": int(result.get("count", 0)),
            "skipped": bool(result.get("skipped", False)),
            "reason": str(result.get("reason") or ""),
        }
    except (json.JSONDecodeError, IndexError, ValueError) as exc:
        return {"ok": False, "count": 0, "skipped": False, "reason": f"解析提炼结果失败: {exc}"}


def run_evolution_cycle(user: User) -> dict[str, Any]:
    """对单个用户跑一次进化循环。

    水位线语义 = chat.jsonl 的**物理行数**（而非"可解析记录数"）：
    旧版按解析成功的条数索引，一行截断/坏日志就会让所有后续索引前移，
    水位线错位后静默永久跳过待提炼消息（或重复提炼）。物理行号与文件
    内容一一对应，坏行只影响该行本身的消息提取，不影响对齐。
    """
    path = user.home / "sessions" / "chat.jsonl"
    with user_lock(user):
        raw_lines = _read_physical_lines(path)
        watermark = _watermark(user)
        new_lines = raw_lines[watermark:]
        if not new_lines:
            return {"user": user.user_id, "status": "no_new_sessions", "count": 0, "reason": ""}
        messages: list[str] = []
        for raw in new_lines:
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                continue  # 坏行：跳过其内容，但物理行号已被计数，对齐不受影响
            if row.get("role") == "user" and row.get("content"):
                messages.append(row["content"])
        messages = messages[-MAX_MESSAGES_PER_CYCLE:]
        # 水位线只推进到本次快照末尾：提炼期间（子进程最长 300 秒）新追加的消息
        # 留给下一轮，绝不能被误标为"已处理"（否则永久丢失）
        target_watermark = len(raw_lines)
        if not messages:
            _set_watermark(user, target_watermark)
            return {"user": user.user_id, "status": "skipped_no_user_msgs", "count": 0, "reason": ""}

    result = extract_memories(user, messages)
    with user_lock(user):
        if not result.get("ok", False):
            # 提炼失败不推进水位线，下个周期重试
            return {"user": user.user_id, "status": "failed", **result}
        _set_watermark(user, max(_watermark(user), target_watermark))
    return {"user": user.user_id, "status": "ok", **result}


def _read_physical_lines(path: Path) -> list[str]:
    """读会话日志的物理行（保留空/坏行占位，供行号对齐）。"""
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def run_daemon(interval_seconds: float) -> None:
    print(f"[evolution] 守护启动，间隔 {int(interval_seconds)} 秒（Ctrl+C 退出）")
    while True:
        for user in list_users():
            try:
                summary = run_evolution_cycle(user)
                if summary.get("status") != "no_new_sessions":
                    print(f"[evolution] {summary}", flush=True)
            except Exception as exc:  # 单个用户失败不影响守护
                print(f"[evolution] 用户 {user.user_id} 进化异常: {exc}", file=sys.stderr, flush=True)
        try:
            time.sleep(interval_seconds)
        except KeyboardInterrupt:
            print("\n[evolution] 守护退出")
            break


def _suspicious(text: str) -> bool:
    """复用 sediment 的记忆投毒过滤（conversations._suspicious_fact）。

    evolution 是第二条"对话 → 长期记忆"管线，此前没挂这道过滤——
    注入措辞一旦被提炼成"事实"写入 .ohmo/memory，会被后续每轮聊天的
    系统提示词反复读回。与 sediment 走同一判定，防线不分路径。
    """
    try:
        from conversations import _suspicious_fact
    except Exception:  # conversations 不可用时宁可保守全拦（宁可少记，不可记毒）
        return True
    return _suspicious_fact(text)


def _worker_extract(user_id: str, messages_file: str) -> int:
    """子进程模式：在已隔离的环境里执行提炼并打印 JSON 结果。"""
    from users import get_user

    user = get_user(user_id)
    messages = json.loads(Path(messages_file).read_text(encoding="utf-8"))
    # 提炼前先净化源消息：注入措辞根本不进提炼器
    dropped = len(messages)
    messages = [m for m in messages if isinstance(m, str) and not _suspicious(m)]
    dropped -= len(messages)

    try:
        from config import ensure_openharness_importable

        ensure_openharness_importable()
        from openharness.api.openai_client import OpenAICompatibleClient
        from openharness.engine.messages import ConversationMessage
        from openharness.services.memory_extract import extract_memories_from_turn
        # ohmo 工作区记忆工具（memory_dir = <workspace>/.ohmo/memory）
        _openharness_root = str(Path(ohmo_bin()).resolve().parent.parent.parent)
        if _openharness_root not in sys.path:
            sys.path.insert(0, _openharness_root)
        from ohmo.memory import add_memory_entry
    except Exception as exc:
        print(json.dumps({"ok": False, "count": 0, "skipped": False, "reason": f"OpenHarness 不可用: {exc}"}))
        return 1

    import asyncio

    key = require_env("DEEPSEEK_API_KEY", hint="参考 backend/.env.example")
    base_url = getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    model = getenv("CHAT_MODEL", "deepseek-v4-flash")

    async def _extract() -> dict[str, Any]:
        client = OpenAICompatibleClient(api_key=key, base_url=base_url)
        try:
            msgs = [ConversationMessage.from_user_text(m) for m in messages]
            result = await extract_memories_from_turn(
                cwd=str(user.home / ".ohmo"),
                api_client=client,
                model=model,
                messages=msgs,
                max_records=3,
            )
            records = getattr(result, "records", ())
            synced = 0
            sync_errors: list[str] = []
            skipped_poison = 0
            for rec in records:
                # 写入前二次净化：提炼器本身也可能把注入措辞带进 title/body
                if _suspicious(rec.title) or _suspicious(getattr(rec, "body", "")):
                    skipped_poison += 1
                    continue
                try:
                    add_memory_entry(
                        workspace=str(user.home / ".ohmo"),
                        title=rec.title,
                        content=rec.body,
                    )
                    synced += 1
                except Exception as exc:  # 单条失败不阻断整体
                    sync_errors.append(f"{rec.title}: {exc}")
            return {
                "ok": True,
                "count": len(records),
                "synced": synced,
                "sync_errors": sync_errors[:5],
                "skipped": bool(getattr(result, "skipped", False)),
                "reason": str(getattr(result, "reason", "") or ""),
                "dropped_source": dropped,
                "skipped_poison": skipped_poison,
            }
        finally:
            await client.close()

    print(json.dumps(asyncio.run(_extract()), ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="每用户自主进化")
    parser.add_argument("--user", help="目标用户 ID")
    parser.add_argument("--cycle", action="store_true", help="对 --user 跑一次进化循环")
    parser.add_argument("--extract-from", metavar="FILE", help="子进程模式：从文件读取消息并提炼")
    parser.add_argument("--daemon", action="store_true", help="后台守护，遍历所有用户")
    parser.add_argument("--once", action="store_true", help="所有用户各跑一次后退出")
    parser.add_argument("--interval", type=float, default=3600.0, help="守护间隔秒数（缺省 3600）")
    args = parser.parse_args(argv)

    if args.extract_from:
        return _worker_extract(args.user, args.extract_from)

    if args.daemon:
        run_daemon(args.interval)
        return 0

    if args.cycle:
        if not args.user:
            print("--cycle 需要 --user", file=sys.stderr)
            return 2
        from users import get_user

        user = get_user(args.user)
        print(json.dumps(run_evolution_cycle(user), ensure_ascii=False))
        return 0

    if args.once:
        for user in list_users():
            try:
                print(json.dumps(run_evolution_cycle(user), ensure_ascii=False), flush=True)
            except Exception as exc:
                print(f"[evolution] 用户 {user.user_id} 进化异常: {exc}", file=sys.stderr)
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
