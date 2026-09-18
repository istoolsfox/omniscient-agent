"""多用户数据隔离层。

每个用户一个独立沙箱目录：

    <OMNISCIENT_ROOT>/users/<user_id>/
        .openharness/       ohmo 运行目录（配置、数据）
        .ohmo/              ohmo 应用层工作区（soul.md / user.md / memory/）
        sessions/           会话日志（自主进化的输入）
        logs/               运行日志
        .lock               并发锁文件

隔离原则：
1. 所有路径只能从 user_id 推导，user_id 经过严格校验，杜绝路径穿越；
2. ohmo 子进程通过环境变量（HOME / OHMO_RUN_DIR / OPENHARNESS_MEMORY_DIR）
   锁定在沙箱内，不同用户之间不可见；
3. 每用户文件锁串行化 ohmo 写操作，防止记忆/会话文件并发写坏；
4. 注册表写入用原子替换，避免半写状态。

OMNISCIENT_ROOT 可用环境变量覆盖（默认 ~/.omniscient），便于测试与部署。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, UTC
from pathlib import Path
from collections.abc import Iterator
from secrets import token_urlsafe
from hashlib import sha256

try:
    import fcntl
except ImportError:  # Windows 等无 fcntl 的平台
    fcntl = None  # type: ignore[assignment]

from config import REPO_ROOT, getenv, openharness_src

OMNISCIENT_ROOT = Path(getenv("OMNISCIENT_ROOT") or str(Path.home() / ".omniscient")).expanduser()
REGISTRY_PATH = OMNISCIENT_ROOT / "users.json"
USER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_REGISTRY_LOCK = threading.Lock()

# 进程级环境交换互斥：inproc 网关整窗换 os.environ（sandbox_env）期间，
# 任何"读进程环境构造子进程 env"的代码（user_env 调用方）都必须持此锁，
# 否则会拼出混入他人沙箱 HOME 的环境（跨用户读写记忆）。锁放在最下层共享：
# adapters.ohmo_gateway 与 evolution.py 共用同一把。
env_swap_lock = threading.Lock()
_DEFAULT_SOUL = """# SOUL.md - Who You Are

你是"个人全知Agent"，一个自主进化、多用户隔离的个人智能体。请根据每位用户的
`user.md` 画像与记忆去理解他，并用高情商、有性格、懂时机的方式陪伴。
"""
_DEFAULT_USER = """# user.md - About Your Human

（新用户占位画像，请在使用中持续更新）
"""


class UserError(Exception):
    """用户管理通用错误。"""


class UserNotFoundError(UserError):
    """用户不存在。"""


class UserExistsError(UserError):
    """用户已存在。"""


@dataclass(frozen=True)
class User:
    user_id: str
    display_name: str
    home: Path
    created_at: str
    # 每用户独立访问 token（邀请制登录）；is_staff 标记站长（可进管理后台）
    auth_token: str = ""
    is_staff: bool = False

    def token_ref(self) -> str:
        """token 的 sha256 引用（注册表不存明文,便于常量时间比对）。"""
        return sha256(self.auth_token.encode("utf-8")).hexdigest() if self.auth_token else ""


def _make_token() -> str:
    """生成安全随机的用户访问 token（43 字符 base64url）。"""
    return token_urlsafe(32)


def hash_token(token: str) -> str:
    """明文 token → 注册表存储引用（不可逆）。"""
    return sha256(token.encode("utf-8")).hexdigest()


def validate_user_id(user_id: str) -> str:
    """校验 user_id 并返回规范化值；非法输入直接抛错，杜绝路径穿越。"""
    user_id = user_id.strip()
    if not USER_ID_RE.match(user_id):
        raise ValueError(
            "user_id 只能由小写字母/数字/下划线/连字符组成，"
            "以字母或数字开头，长度 1-64（当前输入会被用于拼路径）"
        )
    return user_id


def user_dir(user_id: str) -> Path:
    """由 user_id 推导沙箱路径（已校验，安全）。"""
    return OMNISCIENT_ROOT / "users" / validate_user_id(user_id)


# ---------- 注册表 ----------

def _read_registry_unlocked() -> dict:
    if not REGISTRY_PATH.exists():
        return {}
    try:
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _write_registry_unlocked(reg: dict) -> None:
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_PATH.with_name(REGISTRY_PATH.name + ".tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, REGISTRY_PATH)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _provision_home(home: Path, soul_text: str | None, user_text: str | None) -> None:
    for sub in (".openharness", ".ohmo", ".ohmo/memory", "sessions", "logs"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    (home / ".lock").touch(exist_ok=True)
    if soul_text is None:
        template = REPO_ROOT / "docs" / "soul.template.md"
        soul_text = template.read_text(encoding="utf-8") if template.is_file() else _DEFAULT_SOUL
    if user_text is None:
        template = REPO_ROOT / "docs" / "user.template.md"
        user_text = template.read_text(encoding="utf-8") if template.is_file() else _DEFAULT_USER
    soul_path = home / ".ohmo" / "soul.md"
    if not soul_path.exists():
        soul_path.write_text(soul_text, encoding="utf-8")
    user_path = home / ".ohmo" / "user.md"
    if not user_path.exists():
        user_path.write_text(user_text, encoding="utf-8")


def create_user(user_id: str, display_name: str = "", *, soul_text: str | None = None,
                user_text: str | None = None, auth_token: str | None = None,
                is_staff: bool = False) -> User:
    """创建用户并初始化沙箱。重复创建抛 UserExistsError。

    auth_token 不传则自动生成；传入明文则存其哈希（注册表不落明文）。
    """
    user_id = validate_user_id(user_id)
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        if user_id in reg:
            raise UserExistsError(f"用户 {user_id} 已存在")
        home = OMNISCIENT_ROOT / "users" / user_id
        _provision_home(home, soul_text, user_text)
        created_at = _now()
        plain = auth_token or _make_token()
        reg[user_id] = {
            "display_name": display_name or user_id,
            "created_at": created_at,
            "home": str(home),
            "token_hash": hash_token(plain),
            "is_staff": bool(is_staff),
        }
        _write_registry_unlocked(reg)
    return User(user_id=user_id, display_name=display_name or user_id, home=home,
                created_at=created_at, auth_token=plain, is_staff=bool(is_staff))


def get_user(user_id: str) -> User:
    user_id = validate_user_id(user_id)
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        entry = reg.get(user_id)
    if entry is None:
        raise UserNotFoundError(f"用户 {user_id} 不存在，请先创建")
    # 防御性校验：注册表里的 home 若被篡改指向沙箱外，一律回落到标准位置，
    # 避免聊天日志/情绪/outbox 被重定向写到任意路径（与 delete_user 的防护对齐）
    expected = (OMNISCIENT_ROOT / "users" / user_id).resolve()
    raw_home = entry.get("home") or str(user_dir(user_id))
    try:
        if Path(raw_home).expanduser().resolve() != expected:
            print(
                f"[安全] 用户 {user_id} 注册表 home={raw_home!r} 不在预期沙箱内，"
                f"已回落到 {expected}",
                file=sys.stderr,
            )
            raw_home = str(expected)
    except OSError:
        raw_home = str(expected)
    return User(
        user_id=user_id,
        display_name=entry.get("display_name") or user_id,
        home=Path(raw_home),
        created_at=entry.get("created_at") or "",
        is_staff=bool(entry.get("is_staff", False)),
    )


def authenticate(user_id: str, token: str) -> User:
    """登录校验：user_id + 明文 token，比对注册表哈希（常量时间）。

    成功返回该用户（不含明文 token）；失败抛 ValueError。
    """
    user = get_user(user_id)
    want = hash_token(token)
    stored = user_hashed_token(user_id)
    if not stored or not secrets.compare_digest(want, stored):
        raise ValueError("无效的 token")
    return user


def user_hashed_token(user_id: str) -> str:
    """取某用户注册表里的 token 哈希（不存在返回空）。"""
    user_id = validate_user_id(user_id)
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        entry = reg.get(user_id)
    return str(entry.get("token_hash", "")) if entry else ""


def authenticate_staff_token(token: str) -> User | None:
    """站长 token 批量校验：一次注册表读，对全部 is_staff 用户比对哈希。

    旧版 _staff_auth 每请求 list_users（逐个 get_user 各读一次注册表）再
    逐个 user_hashed_token（又各读一次）= O(2N+1) 次文件 IO；管理端点
    多了以后这是白付的。比对仍走常量时间 secrets.compare_digest。
    """
    if not token:
        return None
    want = hash_token(token)
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        staff_ids = [uid for uid, e in reg.items() if e.get("is_staff")]
    for uid in staff_ids:
        stored = user_hashed_token(uid)
        if stored and secrets.compare_digest(want, stored):
            return get_user(uid)
    return None


def reset_user_token(user_id: str, *, is_staff: bool | None = None) -> str:
    """重置某用户 token（返回全新明文，仅此次可见）。可顺带改 is_staff。"""
    user_id = validate_user_id(user_id)
    plain = _make_token()
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        if user_id not in reg:
            raise UserNotFoundError(f"用户 {user_id} 不存在")
        reg[user_id]["token_hash"] = hash_token(plain)
        if is_staff is not None:
            reg[user_id]["is_staff"] = bool(is_staff)
        _write_registry_unlocked(reg)
    return plain


def ensure_user(user_id: str, display_name: str = "") -> User:
    """取用户，不存在则自动创建（供 CLI 默认用户等场景使用）。"""
    try:
        return get_user(user_id)
    except UserNotFoundError:
        return create_user(user_id, display_name)


def list_users() -> list[User]:
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
    return [
        get_user(uid)
        for uid in sorted(reg)
    ]


def delete_user(user_id: str, *, remove_data: bool = False) -> None:
    """从注册表移除用户。remove_data=True 时同时删除沙箱数据（不可恢复）。

    "删数据"必须删干净：沙箱之外，PG 里的会话/消息/事件/用量也一并清
    （conversations.purge_user_data）——否则同 user_id 重建后新用户直接
    看到前任全部记录。PG 清理失败不吞：宁可删除失败重试，不可谎报已删。
    """
    user_id = validate_user_id(user_id)
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        if user_id not in reg:
            raise UserNotFoundError(f"用户 {user_id} 不存在")
        home = Path(reg[user_id]["home"]).expanduser()
        # 防御性校验：注册表里的 home 若被篡改指向沙箱外，拒绝递归删除，
        # 只允许删除 OMNISCIENT_ROOT/users/<user_id> 这个标准位置
        expected = (OMNISCIENT_ROOT / "users" / user_id).resolve()
        try:
            home_ok = home.resolve() == expected
        except OSError:
            home_ok = False
        del reg[user_id]
        _write_registry_unlocked(reg)
    if remove_data:
        if (os.environ.get("DATABASE_URL") or "").strip():
            import conversations  # 延迟导入避免循环（conversations 引用本模块）

            conversations.purge_user_data(user_id)
        if home.exists():
            if not home_ok:
                print(
                    f"[安全] 用户 {user_id} 的 home 路径 {home} 不在预期沙箱内，"
                    "跳过数据删除（注册表记录可能被篡改）",
                    file=sys.stderr,
                )
                return
            for child in sorted(home.iterdir(), key=lambda p: len(str(p)), reverse=True):
                if child.is_dir() and not child.is_symlink():
                    child.rmdir() if not any(child.iterdir()) else _remove_tree(child)
                else:
                    child.unlink(missing_ok=True)
            try:
                home.rmdir()
            except OSError:
                pass


def _remove_tree(path: Path) -> None:
    for child in sorted(path.iterdir(), key=lambda p: len(str(p)), reverse=True):
        if child.is_dir() and not child.is_symlink():
            _remove_tree(child)
        else:
            child.unlink(missing_ok=True)
    path.rmdir()


# ---------- 环境隔离 ----------

def user_env(user: User, base: dict | None = None) -> dict:
    """构造 ohmo 子进程环境：把用户相关路径全部指向沙箱。

    显式设置 HOME / OHMO_RUN_DIR / OPENHARNESS_MEMORY_DIR / OMNISCIENT_USER，
    并让 OpenHarness 的配置/数据/日志目录（OPENHARNESS_CONFIG_DIR 等）
    全部落在沙箱内；其余继承 base（默认 os.environ）。
    """
    env = dict(os.environ if base is None else base)
    env["HOME"] = str(user.home)
    env["OMNISCIENT_USER"] = user.user_id
    # 子进程里 HOME 被指向沙箱，必须显式透传真实沙箱根，否则 users.py 默认值会解析错
    env["OMNISCIENT_ROOT"] = str(OMNISCIENT_ROOT)
    env["OHMO_RUN_DIR"] = str(user.home / ".openharness")
    env["OPENHARNESS_CONFIG_DIR"] = str(user.home / ".openharness")
    env["OPENHARNESS_DATA_DIR"] = str(user.home / ".openharness" / "data")
    env["OPENHARNESS_LOGS_DIR"] = str(user.home / ".openharness" / "logs")
    env["OPENHARNESS_MEMORY_DIR"] = str(user.home / ".openharness" / "data" / "memory")
    # 让 ohmo/oh 子进程能 import 本仓库内的 openharness / ohmo 源码包。
    # 二者是源码目录（非 site-packages 可编辑包），离开 OpenHarness 根即解析不到，
    # 不注入 PYTHONPATH 会导致 `ohmo init` / `oh provider add` 等子命令 ImportError。
    # 优先 `REPO_ROOT/OpenHarness`（macOS 本机），否则回退到 openharness_src() 探测（Linux 部署：
    # OpenHarness 克隆在 ~/OpenHarness，不在仓库内）。
    _oh_root = REPO_ROOT / "OpenHarness"
    if not _oh_root.is_dir():
        if _src := openharness_src():
            _oh_root = Path(_src).parent
    _py_paths = []
    if (_oh_root / "ohmo").is_dir():
        _py_paths.append(str(_oh_root))
    if (_oh_root / "src").is_dir():
        _py_paths.append(str(_oh_root / "src"))
    if _py_paths:
        if _existing_py := env.get("PYTHONPATH"):
            _py_paths.append(_existing_py)
        env["PYTHONPATH"] = os.pathsep.join(_py_paths)
    # DeepSeek 走 openai 兼容接口：新版 ohmo CLI（--print）只认 OPENAI_API_KEY 环境变量，
    # 不会读 credentials.json，故在此注入（值取自 DEEPSEEK_API_KEY）。
    if api_key := getenv("DEEPSEEK_API_KEY"):
        env["OPENAI_API_KEY"] = api_key
    return env


@contextmanager
def lock_home(home: Path, *, blocking: bool = True) -> Iterator[None]:
    """基于沙箱路径的跨进程文件锁（串行化该沙箱内所有写操作）。

    这是唯一实现；users.user_lock / proactive / onboarding / profile_sync
    都经由它加锁，杜绝旧版"每处自己实现一把锁"的重复与漂移。
    """
    lock_path = home / ".lock"
    if fcntl is None:
        yield
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(fd, flags)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def user_lock(user: User, *, blocking: bool = True) -> Iterator[None]:
    """串行化同一用户的 ohmo/记忆写操作（跨进程文件锁）。"""
    with lock_home(user.home, blocking=blocking):
        yield


def tail_lines(path: Path, *, max_lines: int = 500, max_bytes: int = 262144) -> list[str]:
    """只读文件末尾若干行（大文件友好）。

    chat.jsonl / outbox.jsonl 会无限增长，旧版每次全量读取导致
    调度轮询/history 随历史变慢；这里按块从尾部回扫 max_bytes 字节，
    最多返回 max_lines 行（不足则全量）。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return []
    read_len = min(size, max_bytes)
    try:
        with path.open("rb") as fh:
            if read_len < size:
                fh.seek(-read_len, os.SEEK_END)
                fh.readline()  # 丢弃半个首行
            data = fh.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    return [ln for ln in lines[-max_lines:] if ln.strip()]


# ---------- 会话日志（自主进化的原始输入）----------

def append_session_log(user: User, role: str, content: str) -> None:
    """追加一条 JSONL 会话记录到用户沙箱 sessions/chat.jsonl。"""
    if role not in ("user", "assistant"):
        raise ValueError(f"非法 role: {role!r}")
    line = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "role": role,
        "content": content,
    }
    path = user.home / "sessions" / "chat.jsonl"
    with user_lock(user):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")


def read_session_log(user: User, *, tail: int | None = None) -> list[dict]:
    """读取会话日志 JSONL，返回解析后的记录（时间正序）。

    tail=N 时只解析末尾 N 行（history 端点等"只要最近"的场景用，
    避免 chat.jsonl 无限增长后每次全量读）；None = 全量
    （evolution 需要按水位线索引全量，勿传 tail）。
    """
    path = user.home / "sessions" / "chat.jsonl"
    if not path.exists():
        return []
    if tail is not None and tail > 0:
        raw_lines = tail_lines(path, max_lines=tail)
    else:
        try:
            raw_lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
    rows: list[dict] = []
    for raw in raw_lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rows.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return rows
