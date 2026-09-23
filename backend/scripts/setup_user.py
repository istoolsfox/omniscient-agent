"""每用户 ohmo 工作区初始化脚本。

流程：
1. 创建/获取用户沙箱（backend/users.py，含 soul.md / user.md 模板）；
2. `ohmo init --workspace <沙箱>/.ohmo --no-interactive`
   （只在文件缺失时写模板，不会覆盖已预置的 soul/user）；
3. 若 DEEPSEEK_API_KEY 可用：`oh provider add deepseek`（openai-compatible），
   provider 配置写入该用户沙箱 .openharness/settings.json；
4. 写 .ohmo/gateway.json 指定 provider_profile=deepseek；
5. `ohmo doctor --workspace` 验证。

用法：
    python backend/scripts/setup_user.py --user alice --display-name Alice
    python backend/scripts/setup_user.py --user alice --provider-only

API key 从 backend/.env 或环境变量 DEEPSEEK_API_KEY 读取；
也可用 --api-key 临时传入（不推荐，会留在 shell 历史里）。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import getenv, ohmo_bin, require_env  # noqa: E402
from users import UserExistsError, UserNotFoundError, ensure_user, get_user, user_env  # noqa: E402

PROVIDER_NAME = "deepseek"


def _bin_dir() -> Path:
    return Path(ohmo_bin()).resolve().parent


def _ohmo() -> str:
    return str(_bin_dir() / "ohmo")


def _oh() -> str:
    return str(_bin_dir() / "oh")


def _run(cmd: list[str], user, *, timeout: int = 120) -> tuple[int, str, str]:
    r = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(user.home),
        env=user_env(user),
    )
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def _init_workspace(user) -> bool:
    print(f"[1/4] ohmo init（workspace: {user.home / '.ohmo'}）")
    code, out, err = _run([_ohmo(), "init", "--workspace", str(user.home / ".ohmo"), "--no-interactive"], user)
    print(out or err or f"(exit {code})")
    return code == 0


def _configure_provider(user, api_key: str) -> bool:
    base_url = getenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")
    model = getenv("CHAT_MODEL", "deepseek-ai/DeepSeek-V4-Flash")
    print(f"[2/4] 配置 {PROVIDER_NAME} provider（openai-compatible → {base_url}）")
    cmd = [
        _oh(), "provider", "add", PROVIDER_NAME,
        "--label", "SiliconFlow (DeepSeek)",
        "--provider", "openai-compatible",
        "--api-format", "openai",
        "--auth-source", "openai_api_key",
        "--model", model,
        "--base-url", base_url,
        "--api-key", api_key,
    ]
    code, out, err = _run(cmd, user)
    print(out or err or f"(exit {code})")
    return code == 0


def _write_gateway(user) -> None:
    print("[3/4] 写 gateway.json（provider_profile=deepseek）")
    path = user.home / ".ohmo" / "gateway.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    config = {
        "provider_profile": PROVIDER_NAME,
        "enabled_channels": [],
        "session_routing": "chat-thread",
        "send_progress": True,
        "send_tool_hints": True,
        "permission_mode": "default",
        "sandbox_enabled": False,
        "allow_remote_admin_commands": False,
        "allowed_remote_admin_commands": [],
        "log_level": "INFO",
        "channel_configs": {},
    }
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"    已写入 {path}")


def _doctor(user) -> bool:
    print("[4/4] ohmo doctor 验证")
    code, out, err = _run([_ohmo(), "doctor", "--workspace", str(user.home / ".ohmo")], user, timeout=180)
    print(out or err or f"(exit {code})")
    return code == 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="每用户 ohmo 工作区初始化")
    parser.add_argument("--user", required=True, help="用户 ID")
    parser.add_argument("--display-name", default="", help="显示名（缺省同 user_id）")
    parser.add_argument("--api-key", default="", help="LLM API key（优先于环境变量）")
    parser.add_argument("--provider-only", action="store_true", help="只重配 provider + gateway，跳过 init")
    args = parser.parse_args(argv)

    try:
        if args.provider_only:
            user = get_user(args.user)
        else:
            user = ensure_user(args.user, args.display_name)
    except UserNotFoundError:
        print(f"[错误] 用户 {args.user} 不存在；先创建："
              f"python backend/scripts/setup_user.py --user {args.user}", file=sys.stderr)
        return 1
    except UserExistsError as exc:  # ensure_user 的并发兜底
        print(f"[错误] {exc}", file=sys.stderr)
        return 1

    ok = True
    if not args.provider_only:
        ok = _init_workspace(user) and ok

    api_key = args.api_key or os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if api_key:
        ok = _configure_provider(user, api_key) and ok
        _write_gateway(user)
    else:
        print("[2/4] 未配置 DEEPSEEK_API_KEY，跳过 provider 配置")
        print("     请在 backend/.env 填入 DEEPSEEK_API_KEY 后重跑：")
        print(f"     python backend/scripts/setup_user.py --user {user.user_id} --provider-only")
        _write_gateway(user)

    ok = _doctor(user) and ok
    print(f"\n用户 {user.user_id} 工作区: {user.home}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
