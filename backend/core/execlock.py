"""execve 自锁——服务启动后由进程自己关闭"执行命令"的系统调用（seccomp）。

为什么不用 systemd 的 SystemCallFilter=~execve：NoNewPrivileges=yes 下
systemd 在 exec 启动命令**之前**就装好过滤器，静态禁 execve 会把
ExecStart 自己拦死（实测 SIGSYS core-dump / 203/EXEC，2026-09-24）。
进程内自锁是 Chrome 渲染进程同款手法：起完再锁，锁死的是"未来"。

机制（纯 ctypes，零新依赖）：
1. prctl(PR_SET_NO_NEW_PRIVS, 1)——seccomp 非特权安装的前提；
2. seccomp(2) 带 SECCOMP_FILTER_FLAG_TSYNC 安装 BPF 过滤器：
   execve / execveat → 返回 EPERM（不杀进程，调用方拿到 PermissionError，
   既有代码的 OSError 降级路径全部可用）；其余系统调用放行。
   TSYNC 使过滤器同步到**已存在的全部线程**，之后新建的线程自动继承。

触发条件：OMNISCIENT_NO_EXEC=1（沙箱部署 unit 设置；本地开发不锁）。
安装失败只告警不阻断启动——锁定失败最多回到"无 exec 防护"的旧状态，
不能让服务起不来（文件系统/内核面防护仍由 unit 层承担）。

自测：tests/test_execlock.py 用子进程装锁后 subprocess 应得 PermissionError。
"""

from __future__ import annotations

import ctypes
import logging
import platform

logger = logging.getLogger(__name__)

_PR_SET_NO_NEW_PRIVS = 38
_SECCOMP_SET_MODE_FILTER = 1
_SECCOMP_FILTER_FLAG_TSYNC = 1  # 同步到所有线程

_SECCOMP_RET_ALLOW = 0x7FFF0000
_SECCOMP_RET_ERRNO = 0x00050000
_EPERM = 1

# seccomp_data.nr 的偏移（struct seccomp_data { int nr; __u32 arch; ... }）
_SECCOMP_DATA_NR_OFFSET = 0

_SYSCALL_NUMBERS = {
    # arch: (execve, execveat, seccomp)；arm64 是 macOS 对 aarch64 的叫法
    "x86_64": (59, 322, 317),
    "aarch64": (221, 281, 277),
    "arm64": (221, 281, 277),
}


class _SockFilter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8),
                ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32)]


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_uint16), ("filter", ctypes.POINTER(_SockFilter))]


def _build_filter(execve_nr: int, execveat_nr: int) -> list[_SockFilter]:
    """构造 BPF：nr==execve/execveat → ERRNO|EPERM，其余 ALLOW。纯函数可单测。

    布局（BPF 跳转语义：jt/jf = 真/假时向后跳过的指令数，0=落到下一条）：
        [0] LD  W ABS nr        A = 系统调用号
        [1] JEQ execve   jt=2   命中 → [4] EPERM；未中 → [2]
        [2] JEQ execveat jt=1   命中 → [4] EPERM；未中 → [3]
        [3] RET ALLOW
        [4] RET ERRNO|EPERM
    """
    BPF_LD_W_ABS = 0x00 | 0x00 | 0x20        # BPF_LD | BPF_W | BPF_ABS
    BPF_JEQ_K = 0x05 | 0x10 | 0x00           # BPF_JMP | BPF_JEQ | BPF_K
    BPF_RET_K = 0x06 | 0x00 | 0x00           # BPF_RET | BPF_K
    return [
        _SockFilter(BPF_LD_W_ABS, 0, 0, _SECCOMP_DATA_NR_OFFSET),
        _SockFilter(BPF_JEQ_K, 2, 0, execve_nr),
        _SockFilter(BPF_JEQ_K, 1, 0, execveat_nr),
        _SockFilter(BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW),
        _SockFilter(BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | _EPERM),
    ]


def install() -> bool:
    """安装 execve/execveat 禁令（幂等：重复安装返回 True）。失败返回 False。"""
    arch = platform.machine()
    nums = _SYSCALL_NUMBERS.get(arch)
    if nums is None:
        logger.warning("[execlock] 未知架构 %r，跳过 exec 禁令", arch)
        return False
    execve_nr, execveat_nr, seccomp_nr = nums

    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError as exc:
        logger.warning("[execlock] libc 加载失败，跳过 exec 禁令: %s", exc)
        return False

    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        logger.warning("[execlock] PR_SET_NO_NEW_PRIVS 失败 errno=%s，跳过",
                       ctypes.get_errno())
        return False

    filters = _build_filter(execve_nr, execveat_nr)
    array_type = _SockFilter * len(filters)
    prog = _SockFprog(len(filters), array_type(*filters))
    ret = libc.syscall(ctypes.c_long(seccomp_nr),
                       ctypes.c_long(_SECCOMP_SET_MODE_FILTER),
                       ctypes.c_long(_SECCOMP_FILTER_FLAG_TSYNC),
                       ctypes.byref(prog))
    if ret != 0:
        # TSYNC 部分同步失败返回正数（未同步线程数）；0=全成功
        logger.warning("[execlock] seccomp 安装返回 %r errno=%s，exec 禁令未完全生效",
                       ret, ctypes.get_errno())
        return False
    logger.info("[execlock] execve/execveat 已禁（arch=%s, TSYNC）", arch)
    return True


def install_if_configured() -> bool:
    """OMNISCIENT_NO_EXEC=1 时安装；其余环境直接返回 True（未启用不算失败）。"""
    from config import getenv

    if getenv("OMNISCIENT_NO_EXEC", "").strip() != "1":
        return True
    return install()
