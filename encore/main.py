"""Run with python -m encore.main."""

import asyncio
import logging
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler

from . import (
    accounts,
    calendar_feed,
    community,
    events,
    insights,
    management,
    notifications,
    orders,
    plans,
)
from .db import Database
from .inventory import maintain

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "data" / "encore.db"


def local_delivery(message):
    """Simulation: delivery means the message is available in the inbox."""
    return True


async def worker(db, send):
    while True:
        try:
            await asyncio.to_thread(maintain, db, send)
        except Exception:
            logging.getLogger(__name__).exception("后台任务失败，将在下一轮重试")
        await asyncio.sleep(1)


async def rejected(request: Request, exc: HTTPException):
    # 业务事务已回滚，单独记录操作类型和对象编号，不保存密码或票码。
    uid = getattr(request.state, "uid", None)
    if uid and request.method in ("POST", "PUT", "DELETE"):
        route = request.scope["route"]
        target = next(reversed(request.path_params.values()), None)

        def record():
            with request.app.state.db.transaction() as tx:
                tx.uid = uid
                tx.log("rejected_" + route.name, target, str(exc.status_code))

        # 审计写入失败时保留原有业务错误，避免覆盖用户需要的提示。
        try:
            await asyncio.to_thread(record)
        except (sqlite3.Error, HTTPException):
            logging.getLogger(__name__).exception("未能记录被拒绝的请求")
    return await http_exception_handler(request, exc)


def create_app(path=DEFAULT_PATH, clock=time.time, send=local_delivery):
    db = Database(path, clock)

    @asynccontextmanager
    async def lifespan(app):
        maintain(db, send)
        task = asyncio.create_task(worker(db, send))
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    app = FastAPI(
        title="Encore · 安可",
        lifespan=lifespan,
        description="时间使用 Unix 秒，价格使用分。登录后在 Authorize 粘贴 token。支付与通知为本地模拟。",
    )
    app.state.db = db

    app.add_exception_handler(HTTPException, rejected)

    for module in (
        accounts,
        calendar_feed,
        events,
        plans,
        orders,
        management,
        insights,
        notifications,
        community,
    ):
        app.include_router(module.router)

    @app.get("/health", summary="检查服务状态", description="检查数据库连接是否可用。")
    def health():
        with db.transaction(False) as tx:
            return {"ready": tx.scalar("SELECT 1") == 1}

    return app


if __name__ == "__main__":
    uvicorn.run(create_app(), host="127.0.0.1", port=8081)
