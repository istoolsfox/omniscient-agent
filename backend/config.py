"""集中配置：.env 加载、环境变量读取、路径解析。

同时支持两类运行环境：
- WSL（项目最初环境）：通过 OHMO_BIN / OPENHARNESS_SRC / OHMO_RUN_DIR
  指到 /mnt/c/... 下的 OpenHarness 安装；
- macOS 本地开发（当前机器）：缺省从 PATH 找 ohmo，运行目录用 ~/.openharness，
  无需改代码。

约定：所有路径和环境变量都有默认值，代码里不再出现硬编码的机器路径。
"""

from __future__ import annotations

import os
import shutil
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILES = (REPO_ROOT / ".env", REPO_ROOT / "backend" / ".env")


def load_env_file(path: str | os.PathLike[str] | None = None) -> None:
    """加载 .env（已存在的环境变量优先，不覆盖）。

    支持简单语法：KEY=VALUE、# 注释、空行、单/双引号包裹的值。
    """
    paths = [Path(path)] if path else list(DEFAULT_ENV_FILES)
    for env_path in paths:
        if not env_path.is_file():
            continue
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


def getenv(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def require_env(name: str, hint: str = "") -> str:
    value = getenv(name)
    if not value:
        raise RuntimeError(f"缺少环境变量 {name}。{hint}")
    return value


def local_tz() -> ZoneInfo:
    """业务时区（时间窗/日界都按这里算）：LOCAL_TZ > Asia/Shanghai。

    服务器系统时区多是 UTC，直接 datetime.now() 会让"午餐问候"在
    北京时间 19:30 触发——所有面向用户的时间语义统一走这里。
    """
    name = getenv("LOCAL_TZ") or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def now_local() -> datetime:
    """业务时区的当前时刻（aware：.hour / .date() 即用户视角的本地时间）。"""
    return datetime.now(local_tz())


def today_local() -> date:
    """业务时区的"今天"（日界判断的唯一入口）。"""
    return now_local().date()


def knowledge_root() -> Path:
    """知识语料根（backend/knowledge/）：检索器、权重模块、建索引 CLI 共用。"""
    return Path(__file__).resolve().parent / "knowledge"


def ohmo_bin() -> str:
    """定位 ohmo 可执行文件：OHMO_BIN > PATH 中的 ohmo > 常见安装位置。"""
    override = getenv("OHMO_BIN")
    if override:
        return override
    found = shutil.which("ohmo")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "ohmo",
        Path.home() / "OpenHarness" / ".venv" / "bin" / "ohmo",
        REPO_ROOT / "OpenHarness" / ".venv" / "bin" / "ohmo",
    ):
        if candidate.is_file():
            return str(candidate)
    return "ohmo"


def openharness_src() -> str | None:
    """OpenHarness Python 包源码目录：OPENHARNESS_SRC > 由 ohmo 所在 venv 推导。"""
    override = getenv("OPENHARNESS_SRC")
    if override:
        return override
    bin_path = Path(ohmo_bin()).resolve()
    venv_src = bin_path.parent.parent / "src"
    if venv_src.is_dir():
        return str(venv_src)
    return None


def openharness_root() -> Path | None:
    """OpenHarness 仓库根（含 ohmo/ 且含 src/ 或 pyproject.toml 的目录）。

    全仓库唯一实现：ohmo_gateway 的 sys.path 注入、memory_store 的 ohmo 包
    探测、evolution 的记忆工具导入共用——旧版三处各自从 ohmo_bin 反推
    （其中 evolution 用固定三级 parent，venv 布局一变就错），漂移风险高。
    """
    try:
        bin_path = Path(ohmo_bin()).resolve()
    except OSError:
        return None
    for parent in bin_path.parents:
        if (parent / "ohmo").is_dir() and (
            (parent / "src").is_dir() or (parent / "pyproject.toml").is_file()
        ):
            return parent
    return None


def ohmo_python() -> str:
    """OpenHarness venv 的 Python 解释器：OHMO_PYTHON > ohmo 同目录 python > 当前解释器。"""
    override = getenv("OHMO_PYTHON")
    if override:
        return override
    sibling = Path(ohmo_bin()).resolve().parent / "python"
    if sibling.is_file():
        return str(sibling)
    return sys.executable


def ensure_openharness_importable() -> None:
    """让 `import openharness` 可用：当前环境没有时，把 OpenHarness/src 加进 sys.path。"""
    try:
        import openharness  # noqa: F401
    except ImportError:
        src = openharness_src()
        if src and src not in sys.path:
            sys.path.insert(0, src)


def run_cwd() -> Path:
    """ohmo 运行目录（其下会生成 .openharness 配置）：OHMO_RUN_DIR > ~/.openharness。"""
    override = getenv("OHMO_RUN_DIR")
    path = Path(override).expanduser() if override else Path.home() / ".openharness"
    path.mkdir(parents=True, exist_ok=True)
    return path


def memory_root() -> Path:
    """OpenHarness 核心记忆根目录：OPENHARNESS_MEMORY_DIR > ~/.openharness/data/memory。"""
    override = getenv("OPENHARNESS_MEMORY_DIR")
    return Path(override).expanduser() if override else Path.home() / ".openharness" / "data" / "memory"


load_env_file()  # 模块导入即加载 .env（不覆盖已有环境变量）
