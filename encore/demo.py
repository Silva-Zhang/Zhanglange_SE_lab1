"""Run an isolated, pre-populated classroom server with python -m encore.demo."""

import asyncio
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import uvicorn
from fastapi.responses import HTMLResponse

from .accounts import Credentials, create_user
from .main import create_app

ROLES = {
    "alice": "viewer",
    "bob": "viewer",
    "carol": "viewer",
    "organizer": "organizer",
    "admin": "admin",
    "checker": "checker",
}


async def seed(app, password):
    """Use the actual application routes to build a repeatable practice session."""
    db = app.state.db
    headers = {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://demo"
    ) as client:

        async def call(name, path, body=None, method="POST"):
            response = await client.request(
                method, path, json=body, headers=headers.get(name, {})
            )
            response.raise_for_status()
            return response.json()

        for name, role in ROLES.items():
            credentials = Credentials(name=name, password=password)
            create_user(db, credentials, role)
            login = await call(name, "/login", credentials.model_dump())
            headers[name] = {"Authorization": "Bearer " + login["token"]}
        event = await call(
            "organizer", "/events", {"title": "安可·冬日专场", "kind": "音乐会"}
        )
        eid = event["id"]
        now = int(db.clock())
        show = await call(
            "organizer",
            f"/events/{eid}/shows",
            {
                "city": "南京",
                "venue": "示例音乐厅",
                "sale": now - 60,
                "start": now + 10 * 86400,
                "finish": now + 10 * 86400 + 7200,
                "numbering": "payment",
                "tiers": [
                    {"label": "A", "price": 48000, "capacity": 2},
                    {"label": "B", "price": 28000, "capacity": 1},
                ],
            },
        )
        await call("organizer", f"/events/{eid}/submit")
        await call("admin", f"/events/{eid}/review?approve=true")
        sid = show["id"]
        await call("organizer", f"/shows/{sid}/staff/6", method="PUT")
        for name, count in (("alice", 2), ("carol", 1)):
            guests = []
            for i in range(count):
                guest = await call(name, f"/attendees?name={name}-{i + 1}")
                guests.append(guest["id"])
            await call(
                name,
                "/plans",
                {"show": sid, "tiers": [show["tiers"][0]["id"]], "attendees": guests},
            )
        await call("alice", "/plans/1/helpers/2", method="PUT")
        for name in ROLES:
            await call(name, "/logout")


def guide():
    return HTMLResponse("""<!doctype html><html lang="zh"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>安可 · 购票练习</title>
    <style>
    body{max-width:760px;margin:7vh auto;padding:0 20px;color:#17384a;font:17px/1.8 system-ui}
    a{background:#08675e;color:white;padding:10px 18px;border-radius:6px;text-decoration:none}
    code{color:#075f59;background:#e6f4f0;padding:2px 5px}li{margin:14px 0}
    </style><h1>安可 · 购票练习</h1>
    <p>南京 · 冬日专场　A 区 2 张，每张 480 元。B 区 1 张，280 元。</p>
    <p>每次启动都会生成一组新数据。密码见启动终端，关闭进程后练习数据清空。</p>
    <p><a href="/docs" target="_blank">打开接口文档</a></p>
    <p>展开 POST /login，点击 Try it out，用下方账号名和终端密码登录。
    复制返回的 token 值，不含双引号。点击 Authorize 粘贴。切换用户时，先在 Authorize 中退出旧账号。</p>
    <ol>
    <li>用 <b>alice</b> 调用 <code>GET /plans/1</code> 查看两位观演人。预约后 A 区仍有两张。</li>
    <li>调用 <code>POST /plans/1/buy</code>，key 填 first。重复执行一次，比较两次返回的订单编号。
    也可以换成好友 <b>bob</b> 来锁票。</li>
    <li>在 5 分钟内调用 <code>POST /orders/1/pay</code>。用 alice 查看 <code>GET /tickets</code>，记下两张票的 item 和 code。</li>
    <li>用 <b>carol</b> 调用 <code>POST /plans/2/wait</code> 加入 A 区候补。</li>
    <li>切回 alice，调用 <code>POST /orders/1/refund/1</code>。查看票夹，第二张票仍有效。</li>
    <li>用 carol 查看 <code>GET /orders</code>，确认新订单为 offer。
    调用 <code>POST /orders/2/confirm</code>，再支付该订单。</li>
    <li>用 <b>checker</b> 调用 <code>POST /shows/1/check</code>，填入第二张票的 code。再次核销应被拒绝。</li>
    <li>用 <b>organizer</b> 查看 <code>GET /shows/1/balance</code> 核对库存。用 <b>admin</b> 查看 <code>GET /audit</code> 还原操作顺序。</li>
    </ol></html>""")


def practice(path):
    app = create_app(path)
    password = secrets.token_hex(6)
    asyncio.run(seed(app, password))
    app.get("/", include_in_schema=False)(guide)
    return app, password


def main():
    with TemporaryDirectory() as folder:
        app, password = practice(Path(folder) / "practice.db")
        print("Practice URL: http://127.0.0.1:8081/")
        print("Demo password:", password, flush=True)
        uvicorn.run(app, host="127.0.0.1", port=8081)


if __name__ == "__main__":
    main()
