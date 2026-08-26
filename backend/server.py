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
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import getenv  # noqa: E402

try:
    from fastapi import Depends, FastAPI, HTTPException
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
    validate_user_id,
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


class UserCreate(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=64)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=10000)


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


app: FastAPI | None = None
service: MultiUserChatService | None = None


def build_app() -> FastAPI:
    """构造应用（供 uvicorn/test 使用）。"""
    global app, service
    if FastAPI is None:
        raise RuntimeError("缺少 fastapi/pydantic，请先执行：pip install -r backend/requirements.txt")
    if app is not None:
        return app

    app = FastAPI(title="个人全知Agent", version="0.3.0")
    service = MultiUserChatService()
    security = HTTPBearer(auto_error=False)

    @app.middleware("http")
    async def _local_host_guard(request, call_next):
        # 仅在"无鉴权模式"（未配置 token）下启用：本机开发服务只接受本机 Host，
        # 防止恶意网页通过 DNS rebinding / 跨站请求驱动这些无鉴权接口。
        if not getenv("OMNISCIENT_API_TOKEN"):
            raw = request.headers.get("host") or ""
            extra = {h.strip() for h in getenv("OMNISCIENT_ALLOWED_HOSTS").split(",") if h.strip()}
            if _host_of(raw) not in (LOCAL_HOSTS | extra):
                return JSONResponse(
                    {"detail": f"Host {raw!r} 不被允许（未配置 OMNISCIENT_API_TOKEN 时仅限本机访问）"},
                    status_code=403,
                )
        return await call_next(request)

    def _auth(cred: HTTPAuthorizationCredentials | None = Depends(security)) -> None:
        token = getenv("OMNISCIENT_API_TOKEN")
        if token and (
            cred is None
            or not secrets.compare_digest(str(cred.credentials), str(token))
        ):
            raise HTTPException(status_code=401, detail="无效或缺失的 token")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/users", status_code=201)
    def create_user_endpoint(payload: UserCreate, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = create_user(payload.user_id, payload.display_name)
        except UserExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"user_id": user.user_id, "display_name": user.display_name, "home": str(user.home)}

    @app.get("/v1/users")
    def list_users_endpoint(_: None = Depends(_auth)) -> list[dict[str, str]]:
        return [
            {"user_id": u.user_id, "display_name": u.display_name, "created_at": u.created_at}
            for u in list_users()
        ]

    @app.delete("/v1/users/{user_id}")
    def delete_user_endpoint(user_id: str, remove_data: bool = False, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            delete_user(user_id, remove_data=remove_data)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"deleted": user_id, "data_removed": remove_data}

    @app.post("/v1/chat/{user_id}")
    def chat_endpoint(user_id: str, payload: ChatRequest, _: None = Depends(_auth)) -> dict[str, Any]:
        try:
            user = get_user(user_id)
        except UserNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            return service.chat(user, payload.message)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"对话服务异常: {exc}")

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
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"进化任务异常: {exc}")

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
