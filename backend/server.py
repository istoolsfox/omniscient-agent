"""多用户 HTTP 服务（FastAPI）。

提供：
- 用户管理：POST/GET/DELETE /v1/users
- 对话：POST /v1/chat/{user_id}
- 自主进化：POST /v1/evolution/{user_id}

安全：
- 若设置了 OMNISCIENT_API_TOKEN，所有接口要求 `Authorization: Bearer <token>`；
- 用户沙箱按 users.py 隔离，不同用户数据互不可见。

运行：
    python backend/server.py --host 127.0.0.1 --port 8000
"""

from __future__ import annotations

import argparse
import re
import secrets
import sys
from contextlib import asynccontextmanager
import threading
import time
from pathlib import Path
from typing import Any

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import getenv  # noqa: E402

try:
    from fastapi import Depends, FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
    from pydantic import BaseModel, Field
except ImportError:
    FastAPI = None  # type: ignore[assignment]

from evolution import run_evolution_cycle  # noqa: E402
from multi_user import MultiUserChatService  # noqa: E402
from users import (  # noqa: E402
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
    """站长鉴权（管理端）：校验 Bearer token 属于某个 is_staff 用户。"""
    authz = request.headers.get("authorization") or ""
    token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="缺少 token")
    import users  # noqa: PLC0415

    try:
        for u in users.list_users():
            if not u.is_staff:
                continue
            try:
                users.authenticate(u.user_id, token)
                return
            except ValueError:
                continue
    except Exception:
        pass
    raise HTTPException(status_code=403, detail="需要站长权限")


class UserCreate(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=64)
    auth_token: str | None = Field(default=None, max_length=128)
    is_staff: bool = Field(default=False)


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


app: FastAPI | None = None
service: MultiUserChatService | None = None


def conversations_enabled() -> bool:
    """PG 会话存储是否可用。DATABASE_URL 未配置 → False，聊天走旧模式不受影响。"""
    return bool(getenv("DATABASE_URL", "").strip())


def run_sediment(user, conv_id: str) -> dict[str, Any]:
    """滚动摘要 + 事实提取（沉淀管线核心）。在后台线程执行。

    - 摘要：旧半段消息（除最近 12 条）与已有摘要合并压缩为 ≤200 字。
    - 事实：从本次沉淀窗口的新消息里提取稳定事实 → 记忆层候选。
    LLM 用 DeepSeek（决策器同源）；无 key 时静默跳过。
    """
    import conversations as cv

    conv = cv.get_conversation(conv_id, user.user_id)
    if conv is None:
        return {"ok": False, "reason": "conversation gone"}

    api_key = getenv("DEEPSEEK_API_KEY", "")
    result: dict[str, Any] = {"ok": True, "facts": [], "summaryUpdated": False}
    if not api_key:
        return {"ok": False, "reason": "no api key"}

    from openai import OpenAI
    base = getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
    model = getenv("CHAT_MODEL", "deepseek-chat")
    client = OpenAI(api_key=api_key, base_url=base)

    recent_n = int(getenv("CONTEXT_RECENT_MESSAGES", "12"))

    def _chat(prompt_sys: str, body: str, max_tokens: int = 500) -> str:
        import time as _t
        _t0 = _t.monotonic()
        r = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": prompt_sys},
                      {"role": "user", "content": body}],
            max_tokens=max_tokens,
            temperature=0.3,
        )
        try:
            import usage as usage_mod
            _u = getattr(r, "usage", None)
            usage_mod.record_usage(
                user.user_id, "sediment", model=model,
                prompt_tokens=int(getattr(_u, "prompt_tokens", 0) or 0),
                completion_tokens=int(getattr(_u, "completion_tokens", 0) or 0),
                latency_ms=int((_t.monotonic() - _t0) * 1000),
                detail="rolling-summary-or-fact-extract",
            )
        except Exception:
            pass
        return (r.choices[0].message.content or "").strip()

    # ---- 滚动摘要：取最近 recent_n 条之前的所有旧消息 ----
    with cv.pool().connection() as conn:
        old_rows = conn.execute(
            """SELECT role, content FROM (
                     SELECT id, role, content FROM messages
                      WHERE conversation_id=%s ORDER BY id DESC OFFSET %s
               ) old ORDER BY old.id ASC""",
            (conv_id, recent_n),
        ).fetchall()
    old_text = "\n".join(f"{r['role']}: {str(r['content'])[:300]}" for r in old_rows)[:8000]

    if old_text:
        existing = f"已有摘要：\n{conv.summary}\n\n" if conv.summary else ""
        try:
            summary = _chat(
                "你是会话摘要助手。把对话压缩为不超过200字的中文摘要，"
                "保留关键事实、结论和未尽事项。直接输出摘要正文，不要任何前缀。",
                f"{existing}新增对话：\n{old_text}",
                max_tokens=400,
            )
            if summary:
                cv.update_summary(conv_id, summary)
                result["summaryUpdated"] = True
        except Exception as exc:
            print(f"[warn] 摘要生成失败: {exc}")

    # ---- 事实提取：本轮沉淀窗口 = 距上次沉淀阈值点以来的新消息 ----
    every_n = max(1, int(getenv("SEDIMENT_EVERY_USER_MSGS", "4")))
    window_start = max(0, (cv.user_message_count(conv_id) // every_n) - 1) * every_n * 2 + 1
    with cv.pool().connection() as conn:
        win_rows = conn.execute(
            """SELECT role, content FROM messages
                WHERE conversation_id=%s AND id >= %s AND role IN ('user','assistant')
                ORDER BY id ASC LIMIT 24""",
            (conv_id, window_start),
        ).fetchall()
    win_text = "\n".join(f"{r['role']}: {str(r['content'])[:300]}" for r in win_rows)[:6000]
    if win_text:
        try:
            raw = _chat(
                "从对话中提取关于用户的稳定事实（喜好/职业/项目/习惯/关系等），"
                '只输出 JSON 数组（最多3条字符串），没有则输出 []。'
                '例：["用户在做全栈项目","用户偏好暗色界面"]',
                win_text,
                max_tokens=200,
            )
            import json as _json
            m = re.search(r"\[[\s\S]*\]", raw)
            if m:
                facts = [str(x).strip() for x in _json.loads(m.group(0)) if str(x).strip()][:3]
                added = cv.remember_facts(user.user_id, facts)
                result["facts"] = added
        except Exception as exc:
            print(f"[warn] 事实提取失败: {exc}")
    return result


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """应用生命周期：启动时无特殊动作；关闭时释放 PostgreSQL 连接池（若已创建）。"""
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

    app = FastAPI(title="个人全知Agent", version="0.3.0", lifespan=_lifespan)
    service = MultiUserChatService()
    security = HTTPBearer(auto_error=False)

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

    @app.get("/v1/auth/login")
    def login_probe(username: str = "", token: str = "") -> dict[str, Any]:
        """登录探测：username + token 校验，成功返回用户身份（供前端进入）。"""
        import users
        try:
            u = users.authenticate(username, token)
        except Exception:
            raise HTTPException(status_code=401, detail="用户名或 token 无效")
        return {"user_id": u.user_id, "display_name": u.display_name, "is_staff": u.is_staff}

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
    def reset_user_token_endpoint(user_id: str, is_staff: bool | None = None,
                                  _: None = Depends(_staff_auth)) -> dict[str, Any]:
        """站长重置某用户 token（返回新明文）。"""
        import users as users_mod
        try:
            plain = users_mod.reset_user_token(user_id, is_staff=is_staff)
        except UserNotFoundError as exc:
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
    def delete_user_endpoint(user_id: str, remove_data: bool = False, _: None = Depends(_staff_auth)) -> dict[str, Any]:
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

    _sediment_state: dict[str, float] = {}
    _sediment_lock = threading.Lock()
    SEDIMENT_COOLDOWN = 60.0  # 秒；与 insight 端点同策略，防刷 LLM

    def _maybe_sediment_async(user, conv_id: str) -> None:
        """每 N 条用户消息且冷却已过 → 后台线程跑滚动摘要+事实提取。"""
        try:
            import conversations as cv
            if not cv.should_sediment(conv_id):
                return
        except Exception:
            return
        now = time.monotonic()
        with _sediment_lock:
            last = _sediment_state.get(conv_id, 0.0)
            if now - last < SEDIMENT_COOLDOWN:
                return
            _sediment_state[conv_id] = now

        def _job() -> None:
            try:
                run_sediment(user, conv_id)
            except Exception as exc:
                print(f"[warn] 沉淀任务失败(conv={conv_id}): {exc}")

        threading.Thread(target=_job, daemon=True, name=f"sediment-{conv_id[:8]}").start()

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

        if not cv.rename_conversation(conv_id, user_id, payload.title):
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")
        return {"ok": True}

    @app.delete("/v1/conversations/{user_id}/{conv_id}")
    def delete_conversation_endpoint(user_id: str, conv_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        import conversations as cv

        if not cv.delete_conversation(conv_id, user_id):
            raise HTTPException(status_code=404, detail="会话不存在或无权访问")
        with _sediment_lock:
            _sediment_state.pop(conv_id, None)
        return {"ok": True}

    @app.post("/v1/chat/{user_id}")
    def chat_endpoint(user_id: str, payload: ChatRequest, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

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
        title_candidate = payload.message.strip().replace("\n", " ")[:20]

        try:
            result = service.chat(user, payload.message)
        except Exception:
            # 通用对话异常——不把内部细节（路径/密钥/LLM 原始报错）回给客户端
            raise HTTPException(status_code=502, detail="对话服务暂时不可用，请稍后再试")

        # --- 消息落库 + 首条定标题 + 触发后台沉淀 ---
        if conv_info is not None:
            try:
                import conversations as cv
                conv_id = conv_info["id"]
                cv.append_message(conv_id, "user", payload.message)
                is_first = (cv.get_conversation(conv_id, user.user_id).msg_count == 1)
                if result.get("decision") == "reply_now":
                    if result.get("ok") and result.get("reply"):
                        cv.append_message(conv_id, "assistant", result["reply"], model="ohmo")
                    else:
                        cv.append_message(conv_id, "nudge", str(result.get("reply") or "(回复失败)"))
                elif result.get("reply"):  # nudge 插话也保留
                    cv.append_message(conv_id, "nudge", result["reply"])
                if is_first:
                    cv.rename_conversation(conv_id, user.user_id, title_candidate or "新对话")
                    result["convTitle"] = title_candidate
                result["convId"] = conv_id
                # 每 N 条用户消息触发一次后台总结沉淀（不阻塞响应；有冷却防刷）
                _maybe_sediment_async(user, conv_id)
            except Exception as exc:
                print(f"[warn] 会话落库失败: {exc}")
        return result

    @app.post("/v1/evolution/{user_id}")
    def evolution_endpoint(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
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
        rows = read_session_log(user)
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
            from users import user_lock

            key = getenv("DEEPSEEK_API_KEY")
            if not key:
                return
            persona = proactive.read_persona(user.home)
            text = generate_insight(record, persona, key)
            if not text:
                return
            with user_lock(user):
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
            if record:
                threading.Thread(target=_insight_job, args=(user, record), daemon=True).start()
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
            from users import user_lock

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
            with user_lock(user):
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
        last = _insight_last.get(key)
        if last is not None and now - last < _insight_cooldown:
            return {"ok": True, "queued": False, "cooldown": round(_insight_cooldown - (now - last), 1)}
        _insight_last[key] = now
        threading.Thread(
            target=_game_insight_job, args=(user, payload.game), daemon=True
        ).start()
        return {"ok": True, "queued": True}

    @app.get("/v1/games/{user_id}/analysis")
    def game_analysis(user_id: str, _: None = Depends(_auth)) -> dict[str, Any]:
        """游戏行为分析：轨迹统计/画像标签/成就墙/目标推断/最近对局。"""
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        from games.analysis import analyze_user

        return analyze_user(user.home)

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

    web_index = Path(__file__).resolve().parent / "web" / "index.html"

    @app.get("/", include_in_schema=False)
    def index_page() -> Any:
        """Web 聊天界面（单文件，零依赖）。"""
        if web_index.is_file():
            return FileResponse(web_index, media_type="text/html")
        raise HTTPException(status_code=404, detail="web/index.html 不存在")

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
