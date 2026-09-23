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

# 会话日志水位线文件（evolution 提炼进度；轮转 chat.jsonl 时联动扣减，见 append_session_log）
WATERMARK_FILE = "sessions/.watermark"

_REGISTRY_LOCK = threading.Lock()
# 注册表读缓存：键为 (mtime_ns, size)，未变化直接复用解析结果。
# 注册表是每个鉴权请求的必经之路，旧版每请求 3+ 次全量读+JSON 解析。
# 跨进程写入方（CLI/服务端）都走原子替换 → mtime/size 必变，缓存不会读到旧值。
_REGISTRY_CACHE: tuple[tuple[str, int, int], dict] | None = None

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
    global _REGISTRY_CACHE
    if not REGISTRY_PATH.exists():
        return {}
    try:
        stat = REGISTRY_PATH.stat()
        key = (str(REGISTRY_PATH), stat.st_mtime_ns, stat.st_size)
        if _REGISTRY_CACHE is not None and _REGISTRY_CACHE[0] == key:
            return _REGISTRY_CACHE[1]
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
        _REGISTRY_CACHE = (key, data)
        return data
    except (json.JSONDecodeError, OSError):
        return {}


def _write_registry_unlocked(reg: dict) -> None:
    global _REGISTRY_CACHE
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY_PATH.with_name(REGISTRY_PATH.name + ".tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, REGISTRY_PATH)
    _REGISTRY_CACHE = None  # 主动失效：读方不必依赖 mtime 变化检测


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
        if auth_token is not None:
            assert_acceptable_custom_token(plain)   # 与重置同一套熵检查，单点策略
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


def _user_from_entry(user_id: str, entry: dict) -> User:
    """注册表条目 → User（含 home 防篡改回落，get_user 与 staff 批量比对共用）。"""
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


def get_user(user_id: str) -> User:
    user_id = validate_user_id(user_id)
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        entry = reg.get(user_id)
    if entry is None:
        raise UserNotFoundError(f"用户 {user_id} 不存在，请先创建")
    return _user_from_entry(user_id, entry)


def _get_user_entry(user_id: str) -> dict | None:
    """一次注册表读，同时拿 entry（含 token_hash）——鉴权路径专用。"""
    user_id = validate_user_id(user_id)
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        return reg.get(user_id)


def user_hashed_token(user_id: str) -> str:
    """取某用户注册表里的 token 哈希（不存在返回空）。"""
    entry = _get_user_entry(user_id)
    return str(entry.get("token_hash", "")) if entry else ""


def authenticate(user_id: str, token: str) -> User:
    """登录校验：user_id + 明文 token，比对注册表哈希（常量时间）。

    成功返回该用户（不含明文 token）；失败抛 ValueError。
    单次注册表读完成（旧版 get_user + user_hashed_token 各读一次）。
    """
    entry = _get_user_entry(user_id)
    if entry is None:
        # 不存在也做一次哈希比对，避免"用户不存在/密码错误"可区分
        secrets.compare_digest(hash_token(token), hash_token(token))
        raise ValueError("无效的 token")
    want = hash_token(token)
    stored = str(entry.get("token_hash", ""))
    if not stored or not secrets.compare_digest(want, stored):
        raise ValueError("无效的 token")
    return _user_from_entry(user_id, entry)


def authenticate_staff_token(token: str) -> User | None:
    """站长 token 批量校验：一次注册表读，对全部 is_staff 用户比对哈希。

    比对仍走常量时间 secrets.compare_digest（旧版循环内逐个
    user_hashed_token/get_user 又各读一次注册表 = O(2N) 次文件 IO）。
    """
    if not token:
        return None
    want = hash_token(token)
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        staff = [(uid, e) for uid, e in reg.items() if e.get("is_staff")]
    for uid, entry in staff:
        stored = str(entry.get("token_hash", ""))
        if stored and secrets.compare_digest(want, stored):
            return _user_from_entry(uid, entry)
    return None


MIN_CUSTOM_TOKEN_LEN = 12   # 自定义 token 下限（控制台设密码用；随机 token 43 位不受影响）

# 弱口令黑名单片段：红队实测 12 位纯弱组合（admin12345678）能过长度检查。
# ASCII 片段要求边界（"Badminton" 不含独立的 "admin"，不误杀）
_BANNED_TOKEN_SUBSTRINGS = ("admin", "password", "passwd", "123456", "111111",
                            "000000", "qwerty", "abc123")
_BANNED_ASCII_RE = re.compile(
    r"(^|[^a-z])(" + "|".join(_BANNED_TOKEN_SUBSTRINGS) + r")",
    re.IGNORECASE,
)
# 纯数字串单独拦（生日/手机号形状，两类字符检查的前置）
_PURE_DIGITS_RE = re.compile(r"^\d+$")


def assert_acceptable_custom_token(plain: str) -> None:
    """自定义 token 的熵检查：长度 + 禁用弱口令片段 + 至少两类字符。

    随机生成的 token 不走此检查（43 位 base64url 天然满足）。
    """
    if not isinstance(plain, str) or len(plain) < MIN_CUSTOM_TOKEN_LEN:
        raise ValueError(f"自定义 token 至少 {MIN_CUSTOM_TOKEN_LEN} 位（防弱口令批量碰撞）")
    low = plain.lower()
    if any(b in low for b in _BANNED_TOKEN_SUBSTRINGS if not b.isascii()) \
            or _BANNED_ASCII_RE.search(low):
        raise ValueError("密码含常见弱口令片段（admin/密码/连续数字），请换一个")
    if _PURE_DIGITS_RE.match(low):
        raise ValueError("纯数字密码太弱（生日/手机号形状），请混入字母")
    classes = sum(bool(re.search(p, plain)) for p in
                  (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^a-zA-Z0-9]"))
    if classes < 2:
        raise ValueError("密码至少混用两类字符（大写/小写/数字/符号）")


def reset_user_token(user_id: str, *, is_staff: bool | None = None,
                     token: str | None = None) -> str:
    """重置某用户 token（返回全新明文，仅此次可见）。可顺带改 is_staff。

    token 传自定义明文（≥12 位、过熵检查）时用它作新 token——控制台给账号
    设密码用；弱口令在这里统一拦掉，不依赖调用方自觉。
    """
    user_id = validate_user_id(user_id)
    plain = token if token is not None else _make_token()
    if token is not None:
        assert_acceptable_custom_token(plain)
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
    """全部用户，一次注册表读构建（旧版逐个 get_user = N 次读）。"""
    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
    return [_user_from_entry(uid, entry) for uid, entry in sorted(reg.items())]


def delete_user(user_id: str, *, remove_data: bool = False) -> None:
    """从注册表移除用户。remove_data=True 时同时删除沙箱数据（不可恢复）。

    "删数据"必须删干净：沙箱之外，PG 里的会话/消息/事件/用量也一并清
    （conversations.purge_user_data）——否则同 user_id 重建后新用户直接
    看到前任全部记录。PG 清理失败不吞：宁可删除失败重试，不可谎报已删。

    顺序约束：**先清 PG/沙箱，最后才删注册表**。旧版先删注册表——PG 清理
    一旦失败，用户已不存在、重试直接 UserNotFoundError，数据永远删不掉。
    现在失败时用户仍在注册表里，重试可达。
    """
    user_id = validate_user_id(user_id)

    def _purge_external(home: Path, home_ok: bool) -> None:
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

    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        if user_id not in reg:
            raise UserNotFoundError(f"用户 {user_id} 不存在")
        entry = reg[user_id]
        home = Path(entry["home"]).expanduser()
        # 身份快照：阶段 3 删除前比对，防两阶段之间同名 user_id 被并发重建后
        # 误删**新用户**的注册表条目/清掉新用户的数据
        identity = (entry.get("created_at"), entry.get("token_hash"))
        # 防御性校验：注册表里的 home 若被篡改指向沙箱外，拒绝递归删除，
        # 只允许删除 OMNISCIENT_ROOT/users/<user_id> 这个标准位置
        expected = (OMNISCIENT_ROOT / "users" / user_id).resolve()
        try:
            home_ok = home.resolve() == expected
        except OSError:
            home_ok = False

    if remove_data:
        _purge_external(home, home_ok)  # PG/沙箱清干净之前，注册表条目保持可重试

    with _REGISTRY_LOCK:
        reg = _read_registry_unlocked()
        cur = reg.get(user_id)
        if cur is not None and (cur.get("created_at"), cur.get("token_hash")) == identity:
            del reg[user_id]
            _write_registry_unlocked(reg)
        # 身份不一致 = 并发期间被删除并重建过：新用户的条目，不动它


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

CHAT_LOG_MAX_BYTES = 5 * 1024 * 1024   # chat.jsonl 轮转阈值
CHAT_LOG_KEEP_LINES = 4000             # 轮转后保留的尾部行数


def _rotate_chat_log(path: Path, watermark_path: Path) -> None:
    """chat.jsonl 超 5MB 轮转只留尾部 CHAT_LOG_KEEP_LINES 行。

    evolution 的水位线按物理行号对齐，轮转删掉前段行后必须同步扣减，
    否则水位线悬在新文件之外，新消息全部被误判"已处理"（静默丢提炼）。
    本函数持 user_lock 调用（与 append/evolution 读写同一把锁串行）。
    与 evolution 的 _watermark 读写格式一致：纯整数字符串。
    """
    lines = tail_lines(path, max_lines=CHAT_LOG_KEEP_LINES, max_bytes=CHAT_LOG_MAX_BYTES)
    if not lines:
        return
    old_total = 0
    try:
        with path.open("rb") as fh:
            old_total = sum(1 for _ in fh)
    except OSError:
        return
    removed = old_total - len(lines)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    if removed > 0 and watermark_path.exists():
        try:
            wm = int(watermark_path.read_text(encoding="utf-8").strip() or "0")
        except (OSError, ValueError):
            wm = 0
        if wm > 0:
            # 无论 wm 是否落在被删段内都要写：wm <= removed 时新值是 0，
            # 不写会保留旧值（悬在新文件之外）→ 新文件前 wm 行被误判"已处理"
            wm_tmp = watermark_path.with_name(f"{watermark_path.name}.{os.getpid()}.tmp")
            wm_tmp.write_text(str(max(0, wm - removed)), encoding="utf-8")
            os.replace(wm_tmp, watermark_path)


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
    watermark_path = user.home / WATERMARK_FILE
    with user_lock(user):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        # 轮转：outbox/游戏日志/conversation_history 都有轮转，唯独这份
        # evolution 全量读的日志曾无限增长（内存/CPU 随历史线性涨）
        try:
            if path.stat().st_size > CHAT_LOG_MAX_BYTES:
                _rotate_chat_log(path, watermark_path)
        except OSError:
            pass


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
