"""Exercise HTTP boundaries with disposable stores and a controllable clock."""

import asyncio

import httpx
import pytest

from encore.accounts import fingerprint
from encore.inventory import maintain
from encore.main import create_app, local_delivery


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def api(tmp_path, anyio_backend):
    clock = [1800000000]
    app = create_app(tmp_path / "tickets.db", lambda: clock[0])
    db = app.state.db
    with db.transaction() as tx:
        for uid, role in enumerate(
            ["admin", "organizer", "checker"] + ["viewer"] * 100, 1
        ):
            tx.insert("users", name=f"user{uid}", role=role, salt=b"", digest=b"")
            tx.insert(
                "tokens",
                digest=fingerprint(str(uid)),
                uid=uid,
                expires=clock[0] + 5000000,
            )
            tx.insert("attendees", owner=uid, name=f"guest{uid}")
        tx.insert("attendees", owner=4, name="second")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def call(user, path, data=None, status=200, method="POST", **kwargs):
            response = await client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {user}"},
                json=data,
                **kwargs,
            )
            assert response.status_code == status, (path, response.text)
            if "text/csv" in response.headers.get("content-type", ""):
                return response.text
            return response.json()

        call.clock = clock
        call.db = db
        yield call


async def publish(api, n=1, delay=0):
    now = api.clock[0]
    await api(2, "/events", {"title": "Encore", "kind": "concert"}, 201)
    show = {
        "sale": now + delay,
        "start": now + 900000,
        "finish": now + 910000,
        "city": "南京",
        "venue": "剧场",
        "numbering": "payment",
        "tiers": [
            {"label": label, "price": 48000, "capacity": n} for label in ["A", "B"]
        ],
    }
    await api(2, "/events/1/shows", show, 201)
    await api(2, "/events/1/submit")
    await api(1, "/events/1/review?approve=true")


async def plan(api, user, tiers=(1,), guests=None):
    data = {
        "show": 1,
        "tiers": list(tiers),
        "attendees": guests or [user],
        "minutes": 5,
    }
    return (await api(user, "/plans", data, 201))["id"]


@pytest.mark.anyio
async def test_collaborative_payment_and_partial_refund(api):
    await publish(api, 2)
    await plan(api, 4, guests=[4, 104])
    for uid in (5, 6):
        await api(4, f"/plans/1/helpers/{uid}", method="PUT")
    await api(5, "/plans/1/buy?key=first")
    await api(6, "/orders/1/pay", status=403)
    await api(6, "/orders/1", method="GET", status=403)
    assert not await api(4, "/tickets", method="GET")
    results = await asyncio.gather(*(api(u, "/orders/1/pay") for u in [4, 5]))
    assert results[0] == results[1] and results[0]["amount"] == 96000
    a, b = await api(4, "/tickets", method="GET")
    assert [a["number"], b["number"]] == [1, 2]
    for _ in range(2):
        assert (await api(4, "/orders/1/refund/1"))["state"] == "partial"
    assert (await api(2, "/shows/1/stats", method="GET"))[0]["available"] == 1
    await api(3, "/shows/1/check", {"code": b["code"]}, status=403)
    await api(2, "/shows/1/staff/3", method="PUT")
    await api(3, "/shows/1/check", {"code": a["code"]}, status=409)
    await api(3, "/shows/1/check", {"code": b["code"]})
    await api(3, "/shows/1/check", {"code": b["code"]}, status=409)
    await api(4, "/orders/1/refund/2", status=409)
    csv = await api(2, "/shows/1/roster.csv", method="GET")
    assert "second" in csv and "guest4" not in csv


@pytest.mark.anyio
async def test_cross_tier_and_event_cancellation(api):
    await publish(api)
    for u in (4, 5, 6, 7, 8):
        pid = await plan(api, u, (1, 2))
        result = await api(u, f"/plans/{pid}/buy?key=x")
        if u <= 5:
            await api(u, f"/orders/{result['id']}/pay")
        else:
            assert result["state"] == "sold_out"
            await api(u, f"/plans/{pid}/wait")
    await asyncio.gather(api(4, "/orders/1/refund/1"), api(5, "/orders/2/refund/2"))
    for uid in (6, 7):
        orders = await api(uid, "/orders", method="GET")
        assert len(orders) == 1 and orders[0]["state"] == "offer"
    await api(2, "/events/1/cancel")
    await api(6, "/orders/3/confirm", status=409)
    with api.db.transaction(False) as tx:
        assert tx.scalar("SELECT sum(available) FROM tiers") == 2
        assert not tx.scalar("SELECT count(*) FROM queue WHERE state='waiting'")
        assert not tx.scalar(
            "SELECT count(*) FROM messages WHERE kind='offer' AND state!='revoked'"
        )
        assert (
            tx.scalar("SELECT count(*) FROM messages WHERE kind='event_cancelled'") == 3
        )


@pytest.mark.anyio
async def test_timeout_and_deadline(api):
    await publish(api, delay=600)
    await plan(api, 4)
    await api(4, "/plans/1/buy?key=a", status=409)
    api.clock[0] += 600
    await api(4, "/plans/1/buy?key=a")
    for u in [5, 6]:
        pid = await plan(api, u)
        await api(u, f"/plans/{pid}/wait")
    api.clock[0] += 300
    await api(4, "/orders/1/pay", status=409)
    maintain(api.db, local_delivery)
    await api(5, "/orders/2/cancel")
    await api(6, "/orders/3/confirm")
    await api(6, "/orders/3/pay")
    api.clock[0] += 910000
    maintain(api.db, local_delivery)
    assert (await api(6, "/tickets", method="GET"))[0]["state"] == "absent"


@pytest.mark.anyio
async def test_duplicate_inputs_and_rollback(api):
    await publish(api)
    duplicate = await api(
        4, "/register", {"name": "user4", "password": "test-password"}, 409
    )
    assert "直接登录" in duplicate["detail"]
    data = {"show": 1, "tiers": [1], "attendees": [4]}
    for field, value, hint in [
        ("attendees", [4, 4], "观演人"),
        ("tiers", [1, 1], "票档"),
        ("tiers", [1, 99], "不属于"),
    ]:
        error = await api(4, "/plans", {**data, field: value}, 422)
        assert hint in error["detail"]
    for bad in (True, 2**63, 0):
        await api(4, "/plans", {**data, "show": bad}, 422)
    await api(4, f"/plans/{2**63}", method="GET", status=422)
    assert not await api(4, "/plans", method="GET")
    with api.db.transaction(False) as tx:
        assert tx.scalar("SELECT count(*) FROM preferences") == 0


@pytest.mark.anyio
async def test_manual_review_and_visibility(api):
    await publish(api)
    post = {"show": 1, "body": "https://example.org/ 代抢风险提示", "category": "tip"}
    await api(4, "/posts", post, 201)
    pending = await api(1, "/moderation", method="GET")
    assert "screening" not in pending["posts"][0]
    assert not await api(5, "/posts", method="GET")
    await api(1, "/posts/1/review?approve=false")
    await api(1, "/posts/1/review?approve=true", status=409)
    assert not await api(5, "/posts", method="GET")
    await api(4, "/posts", {**post, "body": "   "}, 422)


@pytest.mark.anyio
async def test_last_ten(api):
    await publish(api, 10)
    users = range(4, 104)
    plans = await asyncio.gather(*(plan(api, u) for u in users))

    async def attempt(u, p):
        return await api(u, f"/plans/{p}/buy?key=repeat")

    pairs = list(zip(users, plans))
    first = await asyncio.gather(*(attempt(*pair) for pair in pairs))
    retry = await asyncio.gather(*(attempt(*pair) for pair in pairs))
    assert first == retry
    assert len({r["id"] for r in first if r["state"] == "pending"}) == 10
    with api.db.transaction(False) as tx:
        assert tx.scalar("SELECT count(*) FROM orders") == 10
        assert tx.scalar("SELECT available FROM tiers WHERE id=1") == 0
        assert not tx.rows("PRAGMA foreign_key_check")
