"""FastAPI 入口。"""
import logging

from fastapi import FastAPI

from app.api.routes import router
from app.scheduler import start_scheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

app = FastAPI(title="个人全知Agent", version="0.1.0")
app.include_router(router)


@app.on_event("startup")
def on_startup() -> None:
    start_scheduler()


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
