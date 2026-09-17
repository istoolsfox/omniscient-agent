# -*- coding: utf-8 -*-
"""服务健康巡检 + 飞书告警（cron 每 5 分钟跑一次）。

检查项：ohmo-agent / ohmo-proactive systemd 状态 + /health HTTP 探活。
告警通道：FEISHU_WEBHOOK_URL（backend/.env，飞书群自定义机器人的 webhook）；
未配置时只写日志（不阻塞，配好 URL 即生效）。

防骚扰策略：状态翻转必告警；持续异常每 30 分钟重发一次；恢复正常发一条
恢复通知。状态存 backend/.health_state（JSON）。

用法（服务器 crontab，与 backup.sh 同风格）：
    */5 * * * * cd ~/omniscient-agent/backend && set -a && . ./.env && \
        set +a && .venv/bin/python scripts/health_alert.py >> .health_alert.log 2>&1
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
STATE_PATH = BACKEND_DIR / ".health_state"
BASE = os.environ.get("HEALTH_BASE_URL", "http://127.0.0.1:8000")
WEBHOOK = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
UNITS = ("ohmo-agent", "ohmo-proactive")
REPEAT_SECS = 30 * 60  # 持续异常的重发间隔


def _load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"ok": True, "since": time.time(), "last_alert": 0.0}


def _save_state(st: dict) -> None:
    try:
        STATE_PATH.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _check() -> tuple[bool, str]:
    problems: list[str] = []
    for unit in UNITS:
        r = subprocess.run(
            ["systemctl", "is-active", unit], capture_output=True, text=True, timeout=10
        )
        if r.stdout.strip() != "active":
            problems.append(f"{unit}={r.stdout.strip() or 'unknown'}")
    try:
        with urllib.request.urlopen(f"{BASE}/health", timeout=8) as resp:
            if resp.status != 200:
                problems.append(f"/health HTTP {resp.status}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"/health 不可达: {type(exc).__name__}")
    return (not problems), ("；".join(problems) if problems else "全部正常")


def _notify(text: str) -> None:
    print(f"[health_alert] {text}", flush=True)
    if not WEBHOOK:
        return
    payload = json.dumps({"msg_type": "text", "content": {"text": f"[omniscient] {text}"}}).encode()
    req = urllib.request.Request(
        WEBHOOK, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        urllib.request.urlopen(req, timeout=8)
    except Exception as exc:  # noqa: BLE001 — 告警失败只记日志
        print(f"[health_alert] 飞书推送失败: {exc}", flush=True)


def main() -> int:
    ok, detail = _check()
    st = _load_state()
    now = time.time()

    if ok:
        if not st.get("ok", True):
            _notify(f"服务已恢复 ✅（此前异常始于 {time.strftime('%m-%d %H:%M', time.localtime(st.get('since', now)))}）")
        _save_state({"ok": True, "since": now, "last_alert": 0.0})
        return 0

    # 异常：翻转必报；持续异常按间隔重发
    if st.get("ok", True) or now - st.get("last_alert", 0.0) >= REPEAT_SECS:
        _notify(f"服务异常 ❌：{detail}")
        if st.get("ok", True):
            st["since"] = now
        st["ok"] = False
        st["last_alert"] = now
        _save_state(st)
    return 1


if __name__ == "__main__":
    sys.exit(main())
