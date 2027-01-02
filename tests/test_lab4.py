"""Regression cases shared with the HTTP integration suite."""

import pytest
from test_flow import plan, publish

from encore.calendar_feed import entry, utc_stamp
from encore.inventory import maintain

pytest_plugins = ["test_flow"]


def test_upper_calendar_bound():
    assert utc_stamp(253402300799) == "99991231T235959Z"
    row = {
        "state": "open",
        "sale": 253402300797,
        "start": 253402300798,
        "finish": 253402300799,
        "minutes": 0,
        "owner": 4,
        "id": 1,
        "title": "安可",
        "city": "南京",
        "venue": "剧院",
    }
    assert "DTEND:99991231T235959Z" in list(entry(row, 1))


@pytest.mark.anyio
async def test_no_alarm_after_expiry(api):
    await publish(api, delay=600)
    await plan(api, 4)
    api.clock[0] += 910001
    sent = []
    maintain(api.db, lambda msg: sent.append(msg["kind"]) or True)
    assert "alarm" not in sent
    assert not await api(4, "/messages", method="GET")


@pytest.mark.anyio
async def test_no_publication_after_last_start(api):
    await api(2, "/events", {"title": "安可", "kind": "音乐会"}, 201)
    now = api.clock[0]
    await api(
        2,
        "/events/1/shows",
        {
            "sale": now,
            "start": now + 1,
            "finish": now + 2,
            "city": "南京",
            "venue": "剧院",
            "tiers": [{"label": "甲", "price": 0, "capacity": 1}],
        },
        201,
    )
    await api(2, "/events/1/submit")
    api.clock[0] += 3
    await api(1, "/events/1/review?approve=true", status=409)
    assert (await api(1, "/manage/events/1", method="GET"))["state"] == "pending"
    assert (await api(1, "/events/1/review?approve=false"))["state"] == "draft"
