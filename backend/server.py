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
import sys
from pathlib import Path
from typing import Any

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import getenv  # noqa: E402

try:
    from fastapi import Depends, FastAPI, HTTPException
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


class UserCreate(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=64)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=10000)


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

    def _auth(cred: HTTPAuthorizationCredentials | None = Depends(security)) -> None:
        token = getenv("OMNISCIENT_API_TOKEN")
        if token and (cred is None or cred.credentials != token):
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
