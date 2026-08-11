"""任务调度：Dreaming 反思合并 + 后台 review 进化。

- 每夜定时（DREAMING_NIGHTLY_HOUR）跑一次 Dreaming
- 定时扫描：消息量达到阈值（DREAMING_MESSAGE_THRESHOLD）时即时触发
"""
import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import get_settings
from app.db import SessionLocal
from app.memory.dreaming import run_dreaming

logger = logging.getLogger(__name__)
settings = get_settings()

_scheduler: BackgroundScheduler | None = None


def _get_first_user_id() -> int | None:
    """一期单用户：取第一个用户 id。"""
    from app import models

    db = SessionLocal()
    try:
        user = db.query(models.User).order_by(models.User.id).first()
        return user.id if user else None
    finally:
        db.close()


def _run_dreaming_job() -> None:
    user_id = _get_first_user_id()
    if user_id is None:
        logger.info("scheduler: 尚无用户，Dreaming 跳过")
        return
    db = SessionLocal()
    try:
        run_dreaming(db, user_id)
    finally:
        db.close()


def _run_review_job() -> None:
    """后台 review 进化（任务 7 实现具体逻辑）。"""
    from app.agent.review import run_review

    user_id = _get_first_user_id()
    if user_id is None:
        return
    db = SessionLocal()
    try:
        run_review(db, user_id)
    finally:
        db.close()


def start_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        return

    _scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    _scheduler.add_job(
        _run_dreaming_job,
        CronTrigger(hour=settings.dreaming_nightly_hour, minute=0),
        id="dreaming_nightly",
        replace_existing=True,
    )
    # 消息量阈值：每 10 分钟检查一次（及时性 + 不频繁调用）
    _scheduler.add_job(
        _run_dreaming_job,
        IntervalTrigger(minutes=10),
        id="dreaming_threshold",
        replace_existing=True,
    )
    # 后台 review：每 30 分钟一次
    _scheduler.add_job(
        _run_review_job,
        IntervalTrigger(minutes=30),
        id="review_evolution",
        replace_existing=True,
    )
    _scheduler.start()
    logger.info("scheduler: 已启动（每夜 %02d:00 Dreaming + 每10分钟阈值检查 + 每30分钟 review）", settings.dreaming_nightly_hour)


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
