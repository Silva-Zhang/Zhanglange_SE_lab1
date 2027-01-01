"""Cross-module acceptance checks."""

import httpx
import pytest

from encore.calendar_feed import calendar
from encore.demo import seed
from encore.inventory import maintain
from encore.main import create_app, local_delivery


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_calendar():
    row = {
        "state": "open",
        "sale": 1800000000,
        "owner": 4,
        "id": 3,
        "minutes": 5,
        "title": "南京" * 30 + "\r\nEND:VEVENT",
        "city": "南京",
        "venue": "A,B",
    }
    data = calendar([row], 1799990000)
    assert "TRIGGER:-PT5M" in data
    assert data.count("\r\nEND:VEVENT\r\n") == 1
    assert all(len(line.encode()) <= 75 for line in data.split("\r\n"))
    assert "南京" * 30 in data.replace("\r\n ", "")


@pytest.mark.anyio
async def test_demo_survives_restart_and_checks_permissions(tmp_path):
    path = tmp_path / "demo.db"
    app = create_app(path)
    password = "test-password"
    await seed(app, password)
    app = create_app(path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://demo"
    ) as c:

        async def login(name):
            result = await c.post("/login", json={"name": name, "password": password})
            c.headers["Authorization"] = "Bearer " + result.json()["token"]

        await login("bob")
        assert "guests" not in (await c.get("/plans/1")).json()
        assert (await c.post("/plans/1/buy?key=one")).json()["id"] == 1
        await login("carol")
        assert (await c.post("/orders/1/pay")).status_code == 403
        assert (await c.post("/plans/2/wait")).json()[0]["state"] == "waiting"
        assert (await c.get("/plans/2/positions")).json()[0]["position"] == 1
        await login("alice")
        assert (await c.post("/orders/1/pay")).json()["amount"] == 96000
        assert "BEGIN:VEVENT" in (await c.get("/my/calendar.ics")).text
        assert (await c.post("/orders/1/refund/1")).json()["state"] == "partial"
        await login("organizer")
        assert (await c.get("/shows/1/trends?tier=1")).json()[-1]["total"] == 0
        summary = (await c.get("/shows/1/balance")).json()
        assert summary["consistent"] and summary["net_fen"] == 48000
        assert summary["tiers"][0]["offered"] == 1
        assert (await c.post("/events/1/cancel")).is_success
        assert (await c.get("/events/1/refunds-due")).json()[0]["item"] == 2
        await login("alice")
        assert (await c.post("/orders/1/refund/2")).json()["state"] == "refunded"
        await login("admin")
        assert (await c.get("/events/1/refunds-due")).json() == []
        assert (await c.get("/audit?action=rejected_pay")).json()[0]["result"] == "403"
        assert (await c.get("/shows/1/balance")).json()["consistent"]


@pytest.mark.anyio
async def test_community_and_sessions(tmp_path):
    app = create_app(tmp_path / "demo.db")
    password = "test-password"
    await seed(app, password)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://demo"
    ) as c:

        async def headers(name):
            login = await c.post("/login", json={"name": name, "password": password})
            return {"Authorization": "Bearer " + login.json()["token"]}

        user = await headers("alice")
        admin = await headers("admin")
        data = {"show": 1, "body": "剧场旁边", "category": "food", "night": "24h"}
        assert (await c.post("/posts", json=data, headers=user)).status_code == 201
        assert (await c.get("/posts", headers=user)).json() == []
        assert (
            await c.post("/posts/1/review?approve=true", headers=user)
        ).status_code == 403
        assert (await c.post("/posts/1/review?approve=true", headers=admin)).is_success
        assert len((await c.get("/posts?night=night", headers=user)).json()) == 1
        assert (await c.post("/posts/1/report?reason=test", headers=user)).is_success
        assert (
            await c.post("/reports/1/resolve?remove=true", headers=admin)
        ).is_success
        assert not (await c.get("/posts", headers=user)).json()
        assert (await c.post("/logout", headers=user)).is_success
        assert (await c.get("/posts", headers=user)).status_code == 401


def test_retry(tmp_path):
    now = [10000000]
    db = create_app(tmp_path / "msg.db", lambda: now[0]).state.db
    with db.transaction() as tx:
        tx.insert("users", name="demo", role="viewer", salt=b"", digest=b"")
        tx.insert("messages", uid=1, kind="sms", due=tx.now)
    maintain(db, lambda msg: False)
    with db.transaction(False) as tx:
        assert tx.scalar("SELECT due FROM messages") == now[0] + 60
    now[0] += 60
    maintain(db, local_delivery)
    with db.transaction(False) as tx:
        assert tx.scalar("SELECT state FROM messages") == "delivered"
        assert tx.scalar("SELECT attempts FROM messages") == 2
