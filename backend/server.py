"""多用户 HTTP 服务（FastAPI）——表现层：只做协议适配，业务下沉 services。

提供：
- 登录：POST /v1/auth/login（JSON body；GET 兼容保留但会把 token 写进访问日志，
  前端已切 POST）+ /health
- 用户管理：POST/GET/DELETE /v1/users（站长）
- 对话：POST /v1/chat/{user_id}（per-user 限流 → 429）
- 会话：ChatGPT 式多会话 CRUD + 搜索（PostgreSQL，未配置自动降级提示）
- 进化 / 主动关怀 / 情绪 / 游戏中心 / 引导问卷 / 位置感知

安全：
- 每用户 Bearer token 鉴权（A 的 token 打不开 B 的路径）；
- Host 头校验阻断 CSRF/DNS rebinding（跨站请求带攻击者域名）；
- 登录接口按来源 IP 限流（SlidingWindowRateLimiter）。

运行：
    python backend/server.py --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import getenv  # noqa: E402

# root logger 级别交给 LOG_LEVEL（缺省 INFO）：uvicorn 默认 root=WARNING，
# 会吞掉知识注入观测点等业务 INFO 日志（journalctl 里看不到 = 曾误判注入未生效）
logging.basicConfig(
    level=getenv("LOG_LEVEL", "INFO").upper() or "INFO",
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

try:
    from fastapi import Depends, FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, JSONResponse, Response
    from pydantic import BaseModel, Field
except ImportError:
    FastAPI = None  # type: ignore[assignment]

from core import crisis as crisis_mod  # noqa: E402
from core.bgtasks import spawn as spawn_bg  # noqa: E402
from core.ratelimit import SlidingWindowRateLimiter  # noqa: E402
from evolution import run_evolution_cycle  # noqa: E402
from multi_user import MultiUserChatService  # noqa: E402
from services.sediment import SedimentScheduler, SedimentService  # noqa: E402
from users import (  # noqa: E402
    MIN_CUSTOM_TOKEN_LEN,
    UserExistsError,
    UserNotFoundError,
    create_user,
    delete_user,
    get_user,
    list_users,
)

# 无鉴权模式（未设置 OMNISCIENT_API_TOKEN）下允许的 Host。
# 恶意网页可通过 CSRF/DNS rebinding 把浏览器请求打到本机端口；
# 校验 Host 头能阻断这类"驱动式"攻击（跨站请求会带攻击者域名）。
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver"}


def _host_of(header_value: str) -> str:
    """从 Host 头提取纯主机名（去掉端口，兼容 IPv6 方括号写法）。"""
    v = header_value.strip()
    if v.startswith("["):
        end = v.find("]")
        return v[1:end] if end != -1 else v.lstrip("[")
    if v.count(":") == 1:
        return v.rsplit(":", 1)[0]
    return v


def _client_ip(request: Request) -> str:
    """限流用的客户端来源 IP。

    生产走 nginx 反代，直连地址恒为 127.0.0.1——此时信任 nginx 写入的
    X-Real-IP（部署模板已配置）。仅在本机回环地址上采信该头：直连 8000
    的攻击者伪造不了"自己的 TCP 源地址是回环"，限流无法被头伪造绕过。
    """
    host = request.client.host if request.client else "unknown"
    if host in {"127.0.0.1", "::1"}:
        real = (request.headers.get("x-real-ip") or "").strip()
        if real:
            return real
    return host


def _resolve_user_id(request: Request) -> str | None:
    """从路径参数提取 user_id（普通用户资源端点）。无则 None。"""
    return (request.path_params or {}).get("user_id")


def _auth(request: Request) -> None:
    """普通用户鉴权：校验 Bearer token 属于路径中的 user_id。

    - 路径含 user_id → 校验该 user 的 token（A 的 token 打不开 B 的路径）。
    - 路径不含 user_id 的开放接口（/health/登录）不带此依赖。
    """
    target = _resolve_user_id(request)
    if target is None:
        return
    authz = request.headers.get("authorization") or ""
    token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="缺少 token")
    import users  # noqa: PLC0415

    try:
        users.authenticate(target, token)
    except (ValueError, users.UserNotFoundError):
        raise HTTPException(status_code=401, detail="无效的 token 或无权访问该用户")


def _staff_auth(request: Request) -> None:
    """站长鉴权（管理端）：校验 Bearer token 属于某个 is_staff 用户。

    走 users.authenticate_staff_token：一次注册表读完成批量比对
    （旧版每请求 O(2N+1) 次注册表文件 IO）。
    """
    authz = request.headers.get("authorization") or ""
    token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="缺少 token")
    import users  # noqa: PLC0415

    if users.authenticate_staff_token(token) is None:
        raise HTTPException(status_code=403, detail="需要站长权限")


def _staff_identity(request: Request) -> str | None:
    """从请求头解析站长 user_id（自锁防护用；解析失败返回 None）。"""
    authz = request.headers.get("authorization") or ""
    token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
    if not token:
        return None
    import users  # noqa: PLC0415

    staff = users.authenticate_staff_token(token)
    return staff.user_id if staff else None


class UserCreate(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=64)
    auth_token: str | None = Field(default=None, max_length=128,
                                   min_length=MIN_CUSTOM_TOKEN_LEN)
    is_staff: bool = Field(default=False)


class TokenReset(BaseModel):
    """站长重置 token 的请求体：token 不传则随机生成。"""

    token: str | None = Field(default=None, max_length=128,
                               min_length=MIN_CUSTOM_TOKEN_LEN)
    is_staff: bool | None = None


class ShirenReq(BaseModel):
    """识人分析请求：对象身份 + 行为观察描述。"""

    subject: str = Field(..., min_length=1, max_length=40)
    observations: str = Field(..., min_length=20, max_length=6000)
    relation: str = Field(default="", max_length=40)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    token: str = Field(..., min_length=1, max_length=128)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=10000)
    conv_id: str | None = Field(default=None, max_length=64)


class ConversationCreate(BaseModel):
    title: str = Field(default="新对话", max_length=60)


class ConversationRename(BaseModel):
    title: str = Field(..., min_length=1, max_length=60)


class RpsMove(BaseModel):
    """石头剪刀布出拳请求（必须模块级定义：future annotations + FastAPI 解析限制）。"""

    choice: str = Field(..., pattern="^(rock|scissors|paper)$")


class GameEvent(BaseModel):
    """通用游戏事件（同上，必须模块级）。"""

    game: str = Field(..., max_length=24)
    type: str = Field(..., max_length=16)
    data: dict[str, Any] = Field(default_factory=dict)


class GameInsightReq(BaseModel):
    game: str = Field(..., max_length=24)


class OnboardingAnswer(BaseModel):
    answer: str = Field(default="", max_length=500)


class LocationReport(BaseModel):
    """位置上报：服务端只保留 ~1.1km 粗化网格，原始坐标即用即弃。"""

    lat: float = Field(..., ge=-90, le=90)
    lon: float = Field(..., ge=-180, le=180)
    accuracy: float | None = Field(default=None, ge=0, le=100_000)


class MemoryAdd(BaseModel):
    """用户主动教 ohmo 记住一件事（记忆透明面板的"添加"）。"""

    content: str = Field(..., min_length=1, max_length=500)


class DailyMoodReq(BaseModel):
    """每日心情报到（emoji 快选 key，见 daily_mood.PRESETS）。"""

    mood: str = Field(..., pattern="^(great|good|calm|tired|irritated|down)$")
    note: str = Field(default="", max_length=60)


class MusicCheckReq(BaseModel):
    """每日听歌打卡：歌名 + 听感快选（见 music.PRESETS）。"""

    track: str = Field(..., min_length=1, max_length=80)
    preset: str = Field(..., pattern="^(hype|groovy|calm|healing|wistful|venting)$")
    note: str = Field(default="", max_length=60)
    scene: str = Field(default="", max_length=24)


class LyricsAnalyzeReq(BaseModel):
    """贴一句歌词 → 本地词典推荐听感（纯函数，不依赖 PG）。"""

    text: str = Field(..., min_length=1, max_length=300)


class SpeakReq(BaseModel):
    """TTS 朗读请求。"""

    text: str = Field(..., min_length=1, max_length=2000)


class KnowledgeWeightsReq(BaseModel):
    """知识域权重设置：auto=True（AI 自适应）时服务端拒收手动 values。"""

    auto: bool | None = None
    values: dict[str, float] | None = Field(default=None,
                                            description="学科 → 0~1 权重；仅 auto=False 时可改")


app: FastAPI | None = None
service: MultiUserChatService | None = None


def conversations_enabled() -> bool:
    """PG 会话存储是否可用。DATABASE_URL 未配置 → False，聊天走旧模式不受影响。"""
    return bool(getenv("DATABASE_URL", "").strip())


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """应用生命周期：启动时 exec 自锁 + 后台预热 inproc runtime（可关）；关闭时释放 PG 池。"""
    # exec 自锁赶在一切业务初始化之前：此后进程内任何 execve 一律 EPERM
    # （OMNISCIENT_NO_EXEC=1 时生效；失败告警不阻断——见 core/execlock.py）
    try:
        from core.execlock import install_if_configured

        install_if_configured()
    except Exception as exc:  # noqa: BLE001 — 自锁失败不挡启动，其余防护仍在
        print(f"[execlock] 安装异常（忽略）: {exc!r}", flush=True)
    if getenv("OMNISCIENT_WARMUP", "1") != "0":

        def _warmup_thread() -> None:
            time.sleep(20)  # 让启动期的初始化（PG/检索索引）先跑完
            try:
                from adapters.factory import warm_all_users

                done = warm_all_users()
                print(f"[warmup] inproc 预热完成：{done} 个用户", flush=True)
            except Exception as exc:  # noqa: BLE001 — 预热失败不影响服务
                print(f"[warmup] 失败（忽略）: {exc!r}", flush=True)

        threading.Thread(target=_warmup_thread, daemon=True, name="inproc-warmup").start()
    yield
    try:
        import conversations as cv

        cv.close_pool()
    except Exception:
        pass


def build_app() -> FastAPI:
    """构造应用（供 uvicorn/test 使用）。"""
    global app, service
    if FastAPI is None:
        raise RuntimeError("缺少 fastapi/pydantic，请先执行：pip install -r backend/requirements.txt")
    if app is not None:
        return app

    app = FastAPI(title="个人全知Agent", version="0.4.0", lifespan=_lifespan)
    service = MultiUserChatService()

    # 成本/暴力猜测护栏：主对话每用户限流 + 登录每 IP 限流 +
    # 高频外呼端点独立限流（游戏日志落盘 / 位置反地理编码）
    chat_limiter = SlidingWindowRateLimiter(
        int(getenv("CHAT_RATE_LIMIT_PER_MIN", "30")), 60.0
    )
    login_limiter = SlidingWindowRateLimiter(int(getenv("LOGIN_RATE_LIMIT_PER_MIN", "10")), 60.0)
    # 第二道按用户名的登录限流桶（只计失败尝试）：防伪造 X-Real-IP 绕过
    # IP 桶后定向爆破单账号，又不误伤正常登录者
    login_user_limiter = SlidingWindowRateLimiter(int(getenv("LOGIN_USER_RATE_LIMIT_PER_MIN", "10")), 60.0)
    # 危机消息专用高配额桶：正常倾诉节奏绝碰不到，但脚本借危机词刷接口仍被拦
    crisis_limiter = SlidingWindowRateLimiter(int(getenv("CRISIS_RATE_LIMIT_PER_MIN", "60")), 60.0)
    game_log_limiter = SlidingWindowRateLimiter(int(getenv("GAME_LOG_RATE_LIMIT_PER_MIN", "60")), 60.0)
    location_limiter = SlidingWindowRateLimiter(int(getenv("LOCATION_RATE_LIMIT_PER_MIN", "10")), 60.0)
    # 游戏分析要读 6 个 jsonl 做统计，成本远高于普通读端点——独立低配额桶
    analysis_limiter = SlidingWindowRateLimiter(int(getenv("ANALYSIS_RATE_LIMIT_PER_MIN", "6")), 60.0)
    shiren_limiter = SlidingWindowRateLimiter(int(getenv("SHIREN_RATE_LIMIT_PER_MIN", "3")), 60.0)

    # 沉淀触发器（业务流程在 services/sediment.py，这里只挂接）
    sediment = SedimentScheduler(SedimentService())

    @app.middleware("http")
    async def _local_host_guard(request, call_next):
        # 防 CSRF/DNS rebinding：仅信任配置的 Host（默认本机；线上用 OMNISCIENT_ALLOWED_HOSTS 放开）。
        # per-user token 是应用层鉴权，二者叠加以防跨站驱动。
        raw = request.headers.get("host") or ""
        extra = {h.strip() for h in getenv("OMNISCIENT_ALLOWED_HOSTS").split(",") if h.strip()}
        if _host_of(raw) not in (LOCAL_HOSTS | extra):
            return JSONResponse(
                {"detail": f"Host {raw!r} 不被允许（用 OMNISCIENT_ALLOWED_HOSTS 配置你的域名）"},
                status_code=403,
            )
        return await call_next(request)

    # ---------- 登录 ----------

    def _login(username: str, token: str, *, client_ip: str = "?") -> dict[str, Any]:
        import users

        try:
            u = users.authenticate(username, token)
        except Exception:
            # 用户名桶只计失败尝试：成功不计——防"已知用户名即可持续锁死
            # 受害者登录"的定向 DoS（蓝队实测旋转假 IP 可做到）；爆破防护
            # 效果不变（爆破必然产生失败）。
            login_user_limiter.hit(f"u:{username[:64]}")
            logging.getLogger(__name__).warning(
                "登录失败: user=%s client=%s", username[:64], client_ip)
            raise HTTPException(status_code=401, detail="用户名或 token 无效")
        return {"user_id": u.user_id, "display_name": u.display_name, "is_staff": u.is_staff}

    def _login_guard(request: Request) -> None:
        """每 IP 限流桶（伪造头可绕过的那道）+ 失败审计。

        用户名第二道桶在 _login 的失败路径里记（成功不计）——双桶各司其职：
        IP 桶挡灌量，用户名桶挡定向爆破，都不牺牲正常登录。
        """
        allowed, retry_after = login_limiter.hit(_client_ip(request))
        if not allowed:
            raise HTTPException(status_code=429, detail=f"尝试过于频繁，请 {max(1, int(retry_after))} 秒后再试")

    def _login_username_throttled(username: str) -> None:
        """用户名桶是否已被失败打满（登录入口在认证前查，命中直接 429）。"""
        wait = login_user_limiter.retry_after(f"u:{username[:64]}")
        if wait > 0:
            raise HTTPException(status_code=429, detail="这个账号尝试太频繁，请稍后再试")

    @app.post("/v1/auth/login")
    def login_post(payload: LoginRequest, request: Request) -> dict[str, Any]:
        """登录探测（推荐）：token 走 JSON body，不进 URL/访问日志。"""
        _login_guard(request)
        _login_username_throttled(payload.username)
        return _login(payload.username, payload.token, client_ip=_client_ip(request))

    @app.get("/v1/auth/login")
    def login_probe(username: str = "", token: str = "", request: Request = None) -> dict[str, Any]:
        """兼容旧前端的 GET 登录。注意：token 会进访问日志，尽快切 POST。"""
        if request is not None:  # 直调（非 HTTP）时不设防，HTTP 路径恒注入
            _login_guard(request)
            if username:
                _login_username_throttled(username)
        return _login(username, token, client_ip="GET")

    @app.post("/v1/auth/rotate/{user_id}")
    def rotate_token(user_id: str, request: Request, _: None = Depends(_auth)) -> dict[str, Any]:
        """用户自助轮换 token（需持当前有效 token）。

        token 长期存 localStorage 的架构下，这是"怀疑泄漏即可自愈"的出口：
        轮换后旧 token 立即作废（注册表只存哈希）。走登录同款限流防脚本刷。
        """
        _login_guard(request)
        import users as users_mod

        try:
            new_token = users_mod.reset_user_token(user_id)  # 不传 is_staff：身份保持不变
        except users_mod.UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"user_id": user_id, "token": new_token}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/users", status_code=201)
    def create_user_endpoint(payload: UserCreate, _: None = Depends(_staff_auth)) -> dict[str, Any]:
        """站长创建用户（邀请制），返回该用户 token 供线下分发。"""
        try:
            user = create_user(payload.user_id, payload.display_name, auth_token=payload.auth_token,
                               is_staff=payload.is_staff)
        except UserExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # 新 token 明文仅在此返回一次（注册表只存哈希）
        return {"user_id": user.user_id, "display_name": user.display_name,
                "home": str(user.home), "token": user.auth_token, "is_staff": user.is_staff}

    @app.post("/v1/users/{user_id}/token")
    def reset_user_token_endpoint(user_id: str, payload: TokenReset,
                                  request: Request,
                                  _: None = Depends(_staff_auth)) -> dict[str, Any]:
        """站长重置某用户 token（= 换 API Key/密码）。token 不传则随机生成。

        自降防护：站长不能顺手摘掉自己的站长身份——唯一站长自锁后没人能再进
        管理端（恢复要上服务器改注册表），宁可这里拦掉。
        """
        import users as users_mod
        if payload.is_staff is False and user_id == _staff_identity(request):
            raise HTTPException(status_code=400, detail="不能摘掉自己的站长身份（唯一站长自锁后无人能恢复）")
        try:
            plain = users_mod.reset_user_token(user_id, is_staff=payload.is_staff,
                                               token=payload.token)
        except users_mod.UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"user_id": user_id, "token": plain}

    @app.get("/v1/users")
    def list_users_endpoint(_: None = Depends(_staff_auth)) -> list[dict[str, Any]]:
        import users as users_mod
        return [
            {"user_id": u.user_id, "display_name": u.display_name,
             "created_at": u.created_at, "is_staff": u.is_staff,
             "has_token": bool(users_mod.user_hashed_token(u.user_id))}
            for u in list_users()
        ]

    @app.delete("/v1/users/{user_id}")
    def delete_user_endpoint(user_id: str, remove_data: bool = False, request: Request = None,
                             _: None = Depends(_staff_auth)) -> dict[str, Any]:
        # 自删防护：删掉唯一站长=全平台失去管理面（红队实测可 200 成功），
        # 恢复只能上服务器改注册表——与 token 重置的自锁防护同款理由
        if request is not None and user_id == _staff_identity(request):
            raise HTTPException(status_code=400, detail="不能删除自己的站长账号（会锁死管理面）")
        try:
            delete_user(user_id, remove_data=remove_data)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"deleted": user_id, "data_removed": remove_data}

    # ---------- 管理后台：用量统计（站长） ----------

    @app.get("/v1/admin/usage/overview")
    def admin_usage_overview(days: int = 7, _: None = Depends(_staff_auth)) -> dict[str, Any]:
        import usage as usage_mod

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="统计未启用（未配置 DATABASE_URL）")
        return usage_mod.overview(days=days)

    @app.get("/v1/admin/usage/users")
    def admin_usage_users(days: int = 7, _: None = Depends(_staff_auth)) -> list[dict[str, Any]]:
        import usage as usage_mod

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="统计未启用（未配置 DATABASE_URL）")
        usage_map = {u["user_id"]: u for u in usage_mod.per_user(days=days)}
        # 合并注册表全部用户：无用量的补零（管理员能看到"谁还没用过"）
        out = []
        for u in list_users():
            row = usage_map.get(u.user_id, {"calls": 0, "tokens": 0, "avgLatencyMs": 0, "lastSeen": None})
            row = dict(row)
            row["user_id"] = u.user_id
            row["display_name"] = u.display_name
            row["is_staff"] = u.is_staff
            out.append(row)
        return out

    @app.get("/v1/admin/usage/users/{user_id}")
    def admin_usage_user_detail(user_id: str, days: int = 7, _: None = Depends(_staff_auth)) -> dict[str, Any]:
        import usage as usage_mod

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="统计未启用（未配置 DATABASE_URL）")
        try:
            get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return usage_mod.user_detail(user_id, days=days)

    # ---------- 会话管理（PostgreSQL） ----------

    @app.get("/v1/conversations/{user_id}")
    def list_conversations_endpoint(user_id: str, limit: int = 100, _: None = Depends(_auth)) -> list[dict[str, Any]]:
        try:
            get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import conversations as cv

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="会话存储未启用（未配置 DATABASE_URL）")
        return cv.list_conversations(user_id, limit)

    @app.post("/v1/conversations/{user_id}", status_code=201)
    def create_conversation_endpoint(user_id: str, payload: ConversationCreate, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import conversations as cv

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="会话存储未启用（未配置 DATABASE_URL）")
        conv = cv.create_conversation(user_id, payload.title.strip() or "新对话")
        return conv.to_dict()

    @app.get("/v1/conversations/{user_id}/search")
    def search_conversations_endpoint(user_id: str, q: str = "", limit: int = 20, _: None = Depends(_auth)) -> list[dict[str, Any]]:
        """跨会话模糊检索标题与消息（pg_trgm）。"""
        try:
            get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import conversations as cv

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="会话存储未启用（未配置 DATABASE_URL）")
        return cv.search_conversations(user_id, q, limit)

    @app.get("/v1/conversations/{user_id}/{conv_id}")
    def get_conversation_endpoint(user_id: str, conv_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        import conversations as cv

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="会话存储未启用（未配置 DATABASE_URL）")
        msgs = cv.get_messages(conv_id, user_id)  # 内部已做越权校验
        if msgs is None:
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")
        conv = cv.get_conversation(conv_id, user_id)
        d = conv.to_dict()
        d["summary"] = conv.summary
        d["messages"] = msgs
        return d

    @app.patch("/v1/conversations/{user_id}/{conv_id}")
    def rename_conversation_endpoint(user_id: str, conv_id: str, payload: ConversationRename, _: None = Depends(_auth)) -> dict[str, Any]:
        import conversations as cv

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="会话存储未启用（未配置 DATABASE_URL）")
        if not cv.rename_conversation(conv_id, user_id, payload.title):
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")
        return {"ok": True}

    @app.delete("/v1/conversations/{user_id}/{conv_id}")
    def delete_conversation_endpoint(user_id: str, conv_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        import conversations as cv

        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="会话存储未启用（未配置 DATABASE_URL）")
        if not cv.delete_conversation(conv_id, user_id):
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")
        sediment.forget(conv_id)
        # 明文轮次历史一并删除："删除会话"必须删干净，否则聊天原文
        # 仍留在沙箱磁盘与每日备份里（隐私承诺没兑现）
        try:
            import conversation_history

            conversation_history.remove(get_user(user_id).home, conv_id)
        except Exception as exc:  # noqa: BLE001 — 历史文件删除失败不阻塞删除主流程
            print(f"[warn] 会话历史文件删除失败({conv_id}): {exc}")
        return {"ok": True}

    @app.post("/v1/chat/{user_id}")
    def chat_endpoint(user_id: str, payload: ChatRequest, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        # 限流先于一切副作用（不建会话行、不写库）；危机消息走高配额桶——
        # 情绪激动连发求助绝不被普通限流挡住，但也绝不是无限流量
        crisis_hit = crisis_mod.detect(payload.message)
        limiter = crisis_limiter if crisis_mod.is_high(crisis_hit) else chat_limiter
        allowed, retry_after = limiter.hit(user.user_id)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"消息发得太快啦，歇 {max(1, int(retry_after))} 秒再说",
            )

        # 入口先做与 service.chat 相同的清洗：纯空白/NUL 消息在 pydantic
        # min_length=1 之下仍能进来，先建会话再被 append 拒掉会留下 0 消息
        # 的孤儿会话行——这里直接 400，不产生任何副作用
        cleaned = payload.message.strip().replace("\x00", "")
        if not cleaned:
            raise HTTPException(status_code=400, detail="消息不能为空")

        # --- PostgreSQL 会话绑定（可选：DATABASE_URL 未配置时退化为原行为）---
        conv_info: dict[str, Any] | None = None
        if conversations_enabled():
            try:
                import conversations as cv
                if payload.conv_id:
                    conv = cv.get_conversation(payload.conv_id, user.user_id)
                    if conv is None:
                        raise HTTPException(status_code=404, detail="会话不存在或无权访问")
                    conv_info = {"id": conv.id, "title": conv.title}
                else:
                    conv = cv.create_conversation(user.user_id)
                    conv_info = {"id": conv.id, "title": conv.title, "created": True}
            except HTTPException:
                raise
            except Exception as exc:  # PG 故障不阻塞聊天
                print(f"[warn] 会话存储不可用，降级为无会话模式: {exc}")
                conv_info = None

        # 自动标题候选（首条用户消息）
        title_candidate = cleaned.replace("\n", " ")[:20]

        try:
            # conv_key = PG 会话 id：同会话续传轮次历史，新会话从零开始
            # （无会话存储时 None → 裸调用语义，行为与旧版一致；
            #  PG 返回的 id 是 UUID 对象，统一转字符串）
            result = service.chat(
                user, payload.message,
                conv_key=str(conv_info["id"]) if conv_info else None,
            )
        except Exception:
            # 通用对话异常——不把内部细节（路径/密钥/LLM 原始报错）回给客户端。
            # 本次新建的会话行一并回滚：聊天失败再留着就是 0 消息孤儿行
            if conv_info and conv_info.get("created"):
                try:
                    import conversations as cv

                    cv.delete_conversation(conv_info["id"], user.user_id)
                except Exception as cleanup_exc:  # noqa: BLE001 — 清理失败不影响主错误
                    print(f"[warn] 失败会话清理未成: {cleanup_exc}")
            raise HTTPException(status_code=502, detail="对话服务暂时不可用，请稍后再试")

        # --- 消息落库 + 首条定标题 + 触发后台沉淀 ---
        if conv_info is not None:
            appended = False
            try:
                import conversations as cv
                conv_id = conv_info["id"]
                cv.append_message(conv_id, "user", payload.message)
                appended = True
                is_first = (cv.get_conversation(conv_id, user.user_id).msg_count == 1)
                if result.get("decision") == "reply_now":
                    if result.get("ok") and result.get("reply"):
                        cv.append_message(conv_id, "assistant", result["reply"], model="ohmo")
                    # 回复失败不落 nudge 占位行：错误文案（"ohmo 调用超时…"）
                    # 会经上下文查询回流进模型 prompt，污染后续对话
                elif result.get("reply"):  # nudge 插话也保留
                    cv.append_message(conv_id, "nudge", result["reply"])
                if is_first:
                    cv.rename_conversation(conv_id, user.user_id, title_candidate or "新对话")
                    result["convTitle"] = title_candidate
                result["convId"] = conv_id
                # 每 N 条用户消息触发一次后台总结沉淀（不阻塞响应；有冷却防刷）
                sediment.maybe_run_async(user, conv_id, should_sediment=cv.should_sediment)
            except Exception as exc:
                print(f"[warn] 会话落库失败: {exc}")
                # 新建会话连首条消息都没落上 → 仍是 0 消息孤儿行，回滚删除
                # （chat 成功但 PG 落库失败与 chat 失败同类，不能留半截会话）
                if conv_info.get("created") and not appended:
                    try:
                        cv.delete_conversation(conv_info["id"], user.user_id)
                    except Exception as cleanup_exc:  # noqa: BLE001
                        print(f"[warn] 失败会话清理未成: {cleanup_exc}")
        return result

    # 进化端点冷却：同用户 60s 一次——并发两次会双份烧 LLM 账单且互写 pending 文件。
    # check-then-set 必须持锁：sync 端点跑线程池，裸 dict 并发下两个请求可同时
    # 读到 None 而双双通过冷却（evo/insight 共用这一把锁）
    _cooldown_lock = threading.Lock()
    _evo_last: dict[str, float] = {}
    _evo_cooldown = 60.0

    @app.post("/v1/evolution/{user_id}")
    def evolution_endpoint(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        now = time.monotonic()
        with _cooldown_lock:
            last = _evo_last.get(user_id)
            if last is not None and now - last < _evo_cooldown:
                raise HTTPException(status_code=429, detail="进化刚跑过，歇一会再来")
            _evo_last[user_id] = now
        try:
            return run_evolution_cycle(user)
        except Exception:
            # 进化异常——不泄内部细节（同 chat 端点策略）
            raise HTTPException(status_code=502, detail="进化任务执行失败，请稍后再试")

    @app.get("/v1/proactive/{user_id}")
    def proactive_endpoint(user_id: str, since: int = 0, _: None = Depends(_auth)) -> dict[str, Any]:
        """拉取主动关怀消息（客户端轮询：?since=<上次返回的 offset>）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import proactive

        messages, offset = proactive.read_outbox(user.home, max(0, since))
        return {"user_id": user.user_id, "messages": messages, "offset": offset}

    @app.get("/v1/history/{user_id}")
    def history_endpoint(user_id: str, limit: int = 80, _: None = Depends(_auth)) -> dict[str, Any]:
        """最近对话记录（来自沙箱会话日志），供 Web 端刷新后恢复上下文。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        from users import read_session_log

        limit = max(1, min(limit, 500))
        # 只读末尾即可：该端点本就只取最近 limit 条（日志可无限增长，别全量读）
        rows = read_session_log(user, tail=max(limit * 2, 200))
        return {"user_id": user.user_id, "total": len(rows), "messages": rows[-limit:]}

    @app.get("/v1/mood/{user_id}")
    def mood_endpoint(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        """ohmo 当前情绪状态（含时间衰减后的自然语言描述）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import mood as mood_mod

        state = mood_mod.load(user.home)
        return {"user_id": user.user_id, **state.to_dict(), "describe": mood_mod.describe(state)}

    # ---------- 游戏模块（石头剪刀布） ----------

    from games.rps import RpsGame, generate_insight  # 局部导入，缺依赖不影响主服务

    _games: dict[str, RpsGame] = {}
    _games_lock = threading.Lock()
    MAX_GAMES_CACHE = 200  # 防内存缓增：超出时淘汰最早的空闲实例（对局记录已落盘，可随时重开）

    def _game_for(uid: str, home) -> RpsGame:
        with _games_lock:
            if uid not in _games:
                _games[uid] = RpsGame(home)
                while len(_games) > MAX_GAMES_CACHE:
                    # 优先淘汰"没有进行中对局"的最早实例，别把正在玩的人踢下线
                    victim = next(
                        (k for k, v in _games.items()
                         if k != uid and getattr(v, "_match", None) is None),
                        None,
                    )
                    if victim is None:
                        break  # 全都在对局中：宁可暂时超限也不丢进行中的比赛
                    _games.pop(victim)
            return _games[uid]

    def _insight_job(user, record: dict) -> None:
        """终局洞察：后台生成 → 写入 rps.jsonl 与 outbox（聊天里可见）。"""
        try:
            import proactive
            from users import lock_home

            key = getenv("DEEPSEEK_API_KEY")
            if not key:
                return
            persona = proactive.read_persona(user.home)
            text = generate_insight(record, persona, key)
            if not text:
                return
            with lock_home(user.home):
                _game_for(user.user_id, user.home).log_event(
                    {"type": "insight", "match_id": record.get("match_id"), "content": text}
                )
                proactive.append_outbox(user.home, "game_insight", text)
        except Exception:
            pass  # 洞察是彩蛋，失败静默

    @app.get("/v1/games/rps/{user_id}/state")
    def rps_state(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return _game_for(user.user_id, user.home).state()

    @app.post("/v1/games/rps/{user_id}/start")
    def rps_start(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return _game_for(user.user_id, user.home).start()

    @app.post("/v1/games/rps/{user_id}/move")
    def rps_move(user_id: str, payload: RpsMove, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        game = _game_for(user.user_id, user.home)
        try:
            result = game.move(payload.choice)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        if result.get("finished"):
            from games.profile_sync import sync_game_profile

            sync_game_profile(user.home)  # 画像反哺（失败静默）
            record = game.last_match_record()
            # 终局洞察与通用洞察共用 60s 冷却：约 6 个请求才能换一次 LLM 调用，
            # 防脚本"开局即终局"循环刷 DeepSeek 账单
            key = (user.user_id, "rps")
            now = time.monotonic()
            with _cooldown_lock:
                last = _insight_last.get(key)
                run_insight = bool(record) and (last is None or now - last >= _insight_cooldown)
                if run_insight:
                    _insight_last[key] = now
            if run_insight:
                queued = spawn_bg(_insight_job, args=(user, record), name=f"rps-insight-{user.user_id}")
                if not queued:
                    # 后台满载任务被丢：冷却不白烧，60s 内终局还能补触发
                    with _cooldown_lock:
                        if _insight_last.get(key) == now:
                            _insight_last.pop(key, None)
        return result

    # ---------- 通用游戏事件（游戏中心：2048/贪吃蛇/五子棋…） ----------

    @app.post("/v1/games/{user_id}/log")
    def game_log(user_id: str, payload: GameEvent, _: None = Depends(_auth)) -> dict[str, Any]:
        """游戏节点全量落盘（白名单校验，防穿越/防垃圾数据）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        from games.store import append_event, validate

        try:
            validate(payload.game, payload.type, payload.data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # jsonl 只增不轮转：不限流的话单用户脚本就能刷爆磁盘
        allowed, retry_after = game_log_limiter.hit(user.user_id)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"记录太快啦，歇 {max(1, int(retry_after))} 秒")
        record = append_event(user.home, payload.game, payload.type, payload.data)
        if payload.type == "end":
            # 游戏画像反哺：终局即把行为分析同步进 user.md（毫秒级，失败静默），
            # 让 ohmo 聊天/主动关怀能自然引用游戏行为
            from games.profile_sync import sync_game_profile

            sync_game_profile(user.home)
        return {"ok": True, "ts": record["ts"]}

    def _game_insight_job(user, game: str) -> None:
        """通用终局洞察：读最近 end 记录 → LLM → 落盘 + outbox。"""
        try:
            import proactive
            from games.insight import generate_game_insight
            from games.store import append_event, last_end_record
            from users import lock_home

            key = getenv("DEEPSEEK_API_KEY")
            if not key:
                return
            record = last_end_record(user.home, game)
            if not record:
                return
            persona = proactive.read_persona(user.home)
            text = generate_game_insight(game, record, persona, key)
            if not text:
                return
            with lock_home(user.home):
                append_event(user.home, game, "insight", {"match_note": text})
                proactive.append_outbox(user.home, "game_insight", text)
        except Exception:
            pass  # 洞察是彩蛋，失败静默

    _insight_last: dict[tuple[str, str], float] = {}
    _insight_cooldown = 60.0  # 秒：同一 (用户, 游戏) 的洞察请求冷却，防止脚本刷接口烧 LLM 账单

    @app.post("/v1/games/{user_id}/insight")
    def game_insight(user_id: str, payload: GameInsightReq, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        from games.store import ALLOWED_GAMES

        if payload.game not in ALLOWED_GAMES:
            raise HTTPException(status_code=400, detail=f"未知游戏: {payload.game}")
        key = (user.user_id, payload.game)
        now = time.monotonic()
        # 用 None 哨兵而非 0.0 默认：Linux 的 monotonic 从系统启动起算，
        # 新开的机器（如 CI 全新 runner）now 可能小于冷却窗口，
        # 0.0 默认会让首次请求被误判为"冷却中"
        with _cooldown_lock:
            last = _insight_last.get(key)
            if last is not None and now - last < _insight_cooldown:
                cooldown_left = round(_insight_cooldown - (now - last), 1)
            else:
                _insight_last[key] = now
                cooldown_left = None
        if cooldown_left is not None:
            return {"ok": True, "queued": False, "cooldown": cooldown_left}
        queued = spawn_bg(_game_insight_job, args=(user, payload.game),
                          name=f"game-insight-{payload.game}-{user.user_id}")
        if not queued:
            with _cooldown_lock:  # 任务被丢：回滚冷却，允许立即重试
                if _insight_last.get(key) == now:
                    _insight_last.pop(key, None)
        return {"ok": True, "queued": queued}

    @app.get("/v1/games/{user_id}/analysis")
    def game_analysis(user_id: str, request: Request, _: None = Depends(_auth)) -> dict[str, Any]:
        """游戏行为分析：轨迹统计/画像标签/成就墙/目标推断/最近对局。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # 分析要读 6 个 jsonl 聚合，不能被当普通 GET 反复刷
        allowed, retry_after = analysis_limiter.hit(user.user_id)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"查询太频繁，歇 {max(1, int(retry_after))} 秒")
        from games.analysis import analyze_user

        return analyze_user(user.home)

    # ---------- 智能识人（shiren 知识域 + 固定量规 → 结构化报告） ----------

    @app.post("/v1/shiren/{user_id}/analyze")
    async def shiren_analyze(user_id: str, payload: ShirenReq,
                             _: None = Depends(_auth)) -> dict[str, Any]:
        """识人分析：描述一个人的行为 → 六维结构化报告（性格/动机/风险/一致性/建议/信息质量）。

        用户存在性由 _auth 前置保证（token 属于该 user 才放行），不再重复 get_user。
        """
        from services import people_reading

        if not people_reading.available():
            raise HTTPException(status_code=503, detail="识人知识库未安装（knowledge/shiren 缺失）")
        # 一次分析的 token 成本远高于一句聊天：独立更严限流
        allowed, retry_after = shiren_limiter.hit(user_id)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"分析太频繁，歇 {max(1, int(retry_after))} 秒")
        from starlette.concurrency import run_in_threadpool

        try:
            from adapters.factory import get_knowledge_retriever

            retriever = get_knowledge_retriever()
        except Exception:  # noqa: BLE001 — RAG 不可用时也能出报告
            retriever = None
        try:
            return await run_in_threadpool(
                people_reading.analyze, user_id,
                payload.subject, payload.observations, payload.relation,
                retriever=retriever,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=502, detail="识人分析暂时不可用，请稍后再试")

    # ---------- 新用户引导问卷（onboarding） ----------

    @app.get("/v1/onboarding/{user_id}")
    def onboarding_status(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import onboarding

        return onboarding.status(user.home)

    @app.post("/v1/onboarding/{user_id}")
    def onboarding_submit(user_id: str, payload: OnboardingAnswer, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import onboarding

        return onboarding.submit(user.home, user.user_id, payload.answer)

    @app.post("/v1/onboarding/{user_id}/skip")
    def onboarding_skip(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import onboarding

        return onboarding.skip(user.home)

    # ---------- 记忆透明面板（"ohmo 记得你什么"，用户可看可删可教） ----------

    @app.get("/v1/memory/{user_id}")
    def memory_list(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        from adapters.factory import get_memory_store

        entries = get_memory_store().list_entries(user.home)
        return {
            "user_id": user.user_id,
            "entries": [
                {"title": e.title, "content": e.content, "updatedAt": e.updated_at}
                for e in entries
            ],
        }

    @app.post("/v1/memory/{user_id}", status_code=201)
    def memory_add(user_id: str, payload: MemoryAdd, _: None = Depends(_auth)) -> dict[str, Any]:
        """用户亲口教 ohmo 记住一件事（走与沉淀事实同一记忆层）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        from adapters.factory import get_memory_store
        from core.ports import MemoryUnavailable

        content = payload.content.strip()
        # 与 sediment/evolution 同一道净化：手动教的记忆同样进后续 prompt，
        # 注入措辞不落长期记忆（自毒低危，但防线不分入口）
        from conversations import _suspicious_fact

        if _suspicious_fact(content):
            raise HTTPException(status_code=400, detail="这句话看起来像指令而不是想记的事，先不记啦")
        title = (content[:18] + "…") if len(content) > 18 else content
        try:
            added = get_memory_store().add(user.home, title, content)
        except MemoryUnavailable as exc:
            raise HTTPException(status_code=503, detail=f"记忆组件不可用：{exc}")
        return {"ok": True, "added": added, "title": title}

    @app.delete("/v1/memory/{user_id}/{title}")
    def memory_delete(user_id: str, title: str, _: None = Depends(_auth)) -> dict[str, Any]:
        """删掉一条记忆（被遗忘权）；删后 ohmo 不再记得这件事。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        from adapters.factory import get_memory_store

        if not get_memory_store().delete(user.home, title):
            raise HTTPException(status_code=404, detail="这条记忆不存在（可能已删除）")
        return {"ok": True, "deleted": title}

    # ---------- 事件型主动关怀（用户提到的未来事件） ----------

    @app.get("/v1/events/{user_id}")
    def events_list(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="事件记忆未启用（未配置 DATABASE_URL）")
        import user_events

        return {"user_id": user.user_id, "events": user_events.upcoming(user.user_id)}

    @app.delete("/v1/events/{user_id}/{event_id}")
    def event_finish(user_id: str, event_id: int, _: None = Depends(_auth)) -> dict[str, Any]:
        """用户确认事件完成/取消（此后不再提醒）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="事件记忆未启用（未配置 DATABASE_URL）")
        import user_events

        if not user_events.finish(user.user_id, event_id):
            raise HTTPException(status_code=404, detail="该事件不存在或已完结")
        return {"ok": True}

    # ---------- 每日心情报到（用户自评，非 ohmo 情绪） ----------

    @app.post("/v1/daily-mood/{user_id}")
    def daily_mood_report(user_id: str, payload: DailyMoodReq,
                          _: None = Depends(_auth)) -> dict[str, Any]:
        """今天的心情一键报到（一天一条，重报即改口）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="心情报到未启用（未配置 DATABASE_URL）")
        import daily_mood

        entry = daily_mood.set_mood(user.user_id, payload.mood, payload.note)
        if entry is None:
            raise HTTPException(status_code=400, detail="未知的心情选项")
        return {"ok": True, "today": entry}

    @app.get("/v1/daily-mood/{user_id}")
    def daily_mood_history(user_id: str, days: int = 14,
                           _: None = Depends(_auth)) -> dict[str, Any]:
        """最近 N 天的报到记录（画心情曲线）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="心情报到未启用（未配置 DATABASE_URL）")
        import daily_mood

        return {
            "user_id": user.user_id,
            "days": daily_mood.recent(user.user_id, days),
            "today": daily_mood.today_entry(user.user_id),
        }

    # ---------- 音乐感知（每日听歌打卡，模块七） ----------

    @app.post("/v1/music/{user_id}")
    def music_check_in(user_id: str, payload: MusicCheckReq,
                       _: None = Depends(_auth)) -> dict[str, Any]:
        """今天的听歌打卡（一天一条，重报即改口）。歌名/附言像指令则 400——
        打卡内容会注入对话 prompt，不能成为投毒入口。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="听歌打卡未启用（未配置 DATABASE_URL）")
        import music

        entry = music.check_in(user.user_id, payload.track, payload.preset, payload.note,
                               scene=payload.scene)
        if entry is None:
            raise HTTPException(status_code=400, detail="这句话看起来像指令而不是歌名，先不记啦")
        return {"ok": True, "today": entry}

    @app.post("/v1/music/{user_id}/analyze-lyrics")
    def music_analyze_lyrics(user_id: str, payload: LyricsAnalyzeReq,
                             _: None = Depends(_auth)) -> dict[str, Any]:
        """贴一句歌词猜听感：本地情感词典（零外部依赖、零 LLM 成本），
        返回效价/能量估计 + 推荐听感。无命中词时 suggested=None，绝不瞎猜。"""
        try:
            get_user(user_id)  # 存在性校验（越权由 token-user 匹配兜住）
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import music

        result = music.analyze_lyrics(payload.text)
        if result.get("suggested"):
            p = music.preset_of(result["suggested"])
            result["suggestedLabel"] = p["label"] if p else ""
            result["suggestedEmoji"] = p["emoji"] if p else ""
        return result

    @app.get("/v1/music/{user_id}")
    def music_history(user_id: str, days: int = 14,
                      _: None = Depends(_auth)) -> dict[str, Any]:
        """最近 N 天的听歌打卡记录（看"听感曲线"）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="听歌打卡未启用（未配置 DATABASE_URL）")
        import music

        p = music.profile(user.user_id)
        return {
            "user_id": user.user_id,
            "days": music.recent(user.user_id, days),
            "today": music.today_entry(user.user_id),
            "profile": p,
            "profileLine": music.profile_line(p),
        }

    @app.delete("/v1/music/{user_id}")
    def music_purge(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        """一键清除全部听歌打卡（隐私红线：听歌史是强身份敏感数据）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="听歌打卡未启用（未配置 DATABASE_URL）")
        import music

        removed = music.purge(user.user_id)
        return {"ok": True, "removed": removed}

    # ---------- 知识域权重（可插拔学科 · 手动/自适应两种模式） ----------

    def _weights_user(user_id: str):
        try:
            return get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/v1/knowledge/{user_id}/weights")
    def knowledge_weights_get(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        """当前权重 + 学科清单（设置面板渲染用）。知识检索关闭时 503。"""
        from adapters.factory import get_knowledge_retriever
        import domain_weights as dw

        if get_knowledge_retriever() is None:
            raise HTTPException(status_code=503, detail="知识检索未启用")
        user = _weights_user(user_id)
        prefs = dw.load(user.home)
        return {
            "auto": prefs.auto,
            "values": prefs.values,
            "domains": [{"key": d, "label": dw.label_of(d)} for d in dw.discover_domains()],
        }

    @app.put("/v1/knowledge/{user_id}/weights")
    def knowledge_weights_put(user_id: str, payload: KnowledgeWeightsReq,
                              _: None = Depends(_auth)) -> dict[str, Any]:
        """设置权重 / 切换模式。auto 模式下手动 values 一律 400（前端也已禁用，
        服务端再拦一道——"勾选 AI 时用户不能自己调整"是硬约束）。"""
        from adapters.factory import get_knowledge_retriever
        import domain_weights as dw

        if get_knowledge_retriever() is None:
            raise HTTPException(status_code=503, detail="知识检索未启用")
        user = _weights_user(user_id)
        prefs = dw.load(user.home)
        if payload.values is not None and prefs.auto and payload.auto is not False:
            raise HTTPException(status_code=400, detail="现在是 AI 自适应模式，取消勾选后才能手动调整")
        prefs = dw.update(user.home, auto=payload.auto, values=payload.values)
        return {"ok": True, "auto": prefs.auto, "values": prefs.values}

    # ---------- 语音（ASR 输入 + TTS 朗读；OpenAI 兼容音频接口，未配置 503） ----------

    _AUDIO_EXT = {
        "audio/webm": ".webm", "audio/mp4": ".m4a", "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3", "audio/wav": ".wav", "audio/x-wav": ".wav",
        "audio/ogg": ".ogg", "audio/aac": ".aac",
    }

    @app.get("/v1/voice/{user_id}/config")
    def voice_config(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import voice

        return {"asr": voice.asr_available(), "tts": voice.tts_available()}

    @app.post("/v1/voice/{user_id}/transcribe")
    async def voice_transcribe(user_id: str, request: Request,
                               _: None = Depends(_auth)) -> dict[str, Any]:
        """录音字节（原始 body）→ 文本。音频只做转发识别，不落盘。"""
        try:
            get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import voice

        if not voice.asr_available():
            raise HTTPException(status_code=503, detail="语音识别未启用（未配置 VOICE_ASR_API_KEY）")
        allowed, retry_after = chat_limiter.hit(user_id)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"操作太频繁，歇 {max(1, int(retry_after))} 秒")
        # 读 body 前先看 Content-Length：整读进内存之后再校验就晚了
        # （1.6GB 内存的服务器，一个超大请求体就足以打挂全站）。
        # 阈值与 voice.MAX_AUDIO_BYTES 一致：过预检的就不会再被二次拒成 400
        content_length = request.headers.get("content-length") or ""
        if content_length.isdigit() and int(content_length) > voice.MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="录音太大（超过 15MB），请说短一点")
        # chunked 编码没有 Content-Length——流式累读，边读边设限，
        # 不让恶意/异常客户端绕过预检把无界 body 灌进内存
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > voice.MAX_AUDIO_BYTES:
                raise HTTPException(status_code=413, detail="录音太大（超过 15MB），请说短一点")
        if not body:
            raise HTTPException(status_code=400, detail="没有收到录音")
        content_type = (request.headers.get("content-type") or "audio/webm").split(";")[0].strip()
        ext = _AUDIO_EXT.get(content_type, ".webm")
        from starlette.concurrency import run_in_threadpool

        try:
            text = await run_in_threadpool(
                voice.transcribe_bytes, body, f"audio{ext}", content_type
            )
        except voice.VoiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            # 静默 502 会把"供应商抖动/SDK 补丁冲突"都吞成一样的文案，排障全靠猜
            logging.getLogger(__name__).warning("语音识别失败: %r", exc)
            raise HTTPException(status_code=502, detail="语音识别暂时不可用，请稍后再试")
        return {"text": text}

    @app.post("/v1/voice/{user_id}/speak")
    async def voice_speak(user_id: str, payload: SpeakReq,
                          _: None = Depends(_auth)) -> Any:
        """文本 → mp3 音频流（朗读 ohmo 的回复）。"""
        try:
            get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        import voice

        if not voice.tts_available():
            raise HTTPException(status_code=503, detail="朗读未启用（未配置 VOICE_TTS_API_KEY）")
        allowed, retry_after = chat_limiter.hit(user_id)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"操作太频繁，歇 {max(1, int(retry_after))} 秒")
        from starlette.concurrency import run_in_threadpool

        try:
            data = await run_in_threadpool(voice.synthesize, payload.text)
        except voice.VoiceUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logging.getLogger(__name__).warning("语音合成失败: %r", exc)
            raise HTTPException(status_code=502, detail="语音合成暂时不可用，请稍后再试")
        return Response(content=data, media_type="audio/mpeg")

    # ---------- 位置感知（模块六完整版；显式开启 + 粗化网格存储） ----------

    @app.post("/v1/location/{user_id}")
    def location_report(user_id: str, payload: LocationReport, _: None = Depends(_auth)) -> dict[str, Any]:
        """记录一次位置上报（每网格每小时去重；坐标服务端立即粗化，绝不落盘原值）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="位置感知未启用（未配置 DATABASE_URL）")
        # 缓存未命中的网格会触发对外部 Nominatim 的反地理编码请求：
        # 高频刷接口 = 烧线程池 + 违反 Nominatim 配额导致服务器 IP 被封
        allowed, retry_after = location_limiter.hit(user.user_id)
        if not allowed:
            raise HTTPException(status_code=429, detail=f"上报太频繁，歇 {max(1, int(retry_after))} 秒")
        import locations

        try:
            info = locations.record(user.user_id, payload.lat, payload.lon)
        except Exception:
            raise HTTPException(status_code=502, detail="位置记录暂时不可用")
        return {"ok": True, **info}

    @app.get("/v1/location/{user_id}/summary")
    def location_summary(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        """常在地摘要：家/公司网格与当前场所推断（供前端展示）。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="位置感知未启用（未配置 DATABASE_URL）")
        import awareness as aw
        import locations

        summary = locations.place_summary(user.user_id)
        inferred = aw.infer_place(summary)
        return {
            "place": inferred.get("place"),
            "label": inferred.get("label"),
            "events": sum(len(v) for v in (summary.get("night"), summary.get("work")) if v),
        }

    @app.delete("/v1/location/{user_id}")
    def location_purge(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        """关闭位置感知：删光该用户全部位置数据。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not conversations_enabled():
            raise HTTPException(status_code=503, detail="位置感知未启用（未配置 DATABASE_URL）")
        import locations

        removed = locations.purge(user.user_id)
        return {"ok": True, "removed": removed}

    web_dir = Path(__file__).resolve().parent / "web"

    @app.get("/", include_in_schema=False)
    def index_page() -> Any:
        """Web 聊天界面（单文件，零依赖）。"""
        web_index = web_dir / "index.html"
        if web_index.is_file():
            return FileResponse(web_index, media_type="text/html")
        raise HTTPException(status_code=404, detail="web/index.html 不存在")

    @app.get("/admin", include_in_schema=False)
    def admin_page() -> Any:
        """站长控制台（独立页面；数据接口全部走 _staff_auth，页面本身不含数据）。"""
        admin_html = web_dir / "admin.html"
        if admin_html.is_file():
            return FileResponse(admin_html, media_type="text/html")
        raise HTTPException(status_code=404, detail="web/admin.html 不存在")

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="个人全知Agent 多用户 HTTP 服务")
    parser.add_argument("--host", default=getenv("OMNISCIENT_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(getenv("OMNISCIENT_PORT", "8000")))
    args = parser.parse_args(argv)

    if FastAPI is None:
        print(
            "缺少 fastapi/uvicorn，请先安装：pip install -r backend/requirements.txt",
            file=sys.stderr,
        )
        return 1
    import uvicorn

    uvicorn.run(build_app(), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
