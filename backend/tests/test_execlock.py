"""execlock 测试：子进程装锁 → 子进程内 subprocess 应得 PermissionError。

seccomp 过滤器一旦装上是不可逆的，绝不能在 pytest 进程里直接 install()
（会废掉整个测试运行器的 subprocess）——全部用子进程验证。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

_PROBE = """
import json, subprocess, sys
sys.path.insert(0, {backend!r})
from core import execlock
installed = execlock.install()
result = {{"installed": installed}}
try:
    subprocess.run(["true"], timeout=5)
    result["exec"] = "ALLOWED"
except PermissionError:
    result["exec"] = "EPERM"
except Exception as exc:
    result["exec"] = type(exc).__name__
# 读写不受影响（文件操作不在禁令内）
path = "/tmp/execlock_selftest"
open(path, "w").write("ok")
result["file_io"] = open(path).read()
print(json.dumps(result))
"""


def _run_probe() -> dict:
    r = subprocess.run(
        [sys.executable, "-c", _PROBE.format(backend=_BACKEND_DIR)],
        capture_output=True, text=True, timeout=30,
    )
    return json.loads(r.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(sys.platform != "linux", reason="seccomp 仅 Linux")
def test_install_blocks_exec_but_not_file_io() -> None:
    out = _run_probe()
    assert out["installed"] is True, out
    assert out["exec"] == "EPERM", out
    assert out["file_io"] == "ok", out


def test_filter_layout() -> None:
    """BPF 布局正确性：结构与跳转目标（不安装，纯构造校验）。"""
    from core import execlock as el

    execve, execveat = el._SYSCALL_NUMBERS[os.uname().machine][:2]
    f = el._build_filter(execve, execveat)
    assert len(f) == 5
    # [1] JEQ execve：命中跳 2 → 索引 4（EPERM）；未中落到 [2]
    assert f[1].jt == 2 and f[1].k == execve
    # [2] JEQ execveat：命中跳 1 → 索引 4；未中落到 [3]（ALLOW）
    assert f[2].jt == 1 and f[2].k == execveat
    assert f[3].k == el._SECCOMP_RET_ALLOW
    assert f[4].k == (el._SECCOMP_RET_ERRNO | el._EPERM)


def test_install_if_configured_gated_by_env() -> None:
    from core import execlock as el

    old = os.environ.pop("OMNISCIENT_NO_EXEC", None)
    try:
        with mock.patch.object(el, "install", return_value=False) as m:
            assert el.install_if_configured() is True   # 未配置=不启用≠失败
            m.assert_not_called()
        os.environ["OMNISCIENT_NO_EXEC"] = "1"
        with mock.patch.object(el, "install", return_value=False) as m:
            assert el.install_if_configured() is False
            m.assert_called_once()
    finally:
        # 还原纪律：old 为 None（原本未设置）时必须删掉，否则泄漏给后续
        # 测试文件（multi_user 会真的走无回退网关，假 ohmo 子进程路径失效）
        if old is not None:
            os.environ["OMNISCIENT_NO_EXEC"] = old
        else:
            os.environ.pop("OMNISCIENT_NO_EXEC", None)
