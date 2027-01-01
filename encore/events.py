"""Organizer editing, publication and discovery."""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field, StrictInt

from .accounts import Actor, Name
from .db import allow, require
from .inventory import cancel_order
from .notifications import reschedule, schedule, stop

router = APIRouter(tags=["演出"])


class Event(BaseModel):
    title: Name
    kind: Name


class Times(BaseModel):
    sale: StrictInt
    start: StrictInt
    finish: StrictInt


class Tier(BaseModel):
    label: Name
    price: StrictInt = Field(ge=0, le=1000000)
    capacity: StrictInt = Field(gt=0, le=1000000)


class Show(Times):
    city: Name
    venue: Name
    numbering: Literal["none", "payment", "random"] = "none"
    tiers: list[Tier] = Field(min_length=1, max_length=100)


def owned(tx, eid):
    event = tx.one("SELECT * FROM events WHERE id=?", eid)
    allow(event["owner"] == tx.uid or tx.role == "admin")
    return event


def managed(tx, sid):
    show = tx.one("SELECT * FROM shows WHERE id=?", sid)
    owned(tx, show["event"])
    return show


def valid_times(tx, times):
    require(
        0 <= times.sale < times.start < times.finish <= 253402300799
        and times.start > tx.now,
        "请检查开售、开演和结束时间",
        422,
    )


@router.post("/events", status_code=201)
def create_event(actor: Actor, data: Event):
    with actor.open("organizer") as tx:
        eid = tx.insert("events", owner=tx.uid, **data.model_dump())
        tx.log("create_event", eid)
        return owned(tx, eid)


@router.put("/events/{eid}")
def edit_event(actor: Actor, eid: int, data: Event):
    with actor.open("organizer") as tx:
        require(owned(tx, eid)["state"] == "draft")
        tx.run(
            "UPDATE events SET title=?,kind=? WHERE id=?", data.title, data.kind, eid
        )
        tx.log("edit_event", eid)
        return owned(tx, eid)


@router.post("/events/{eid}/shows", status_code=201)
def add_show(actor: Actor, eid: int, data: Show):
    with actor.open("organizer") as tx:
        require(owned(tx, eid)["state"] == "draft")
        valid_times(tx, data)
        tx.run(
            "INSERT OR IGNORE INTO venues(city,name) VALUES(?,?)", data.city, data.venue
        )
        venue = tx.scalar(
            "SELECT id FROM venues WHERE city=? AND name=?", data.city, data.venue
        )
        sid = tx.insert(
            "shows",
            event=eid,
            venue=venue,
            sale=data.sale,
            start=data.start,
            finish=data.finish,
            numbering=data.numbering,
        )
        for tier in data.tiers:
            tx.insert("tiers", show=sid, available=tier.capacity, **tier.model_dump())
        tx.log("add_show", sid)
        return {
            "id": sid,
            "venue": venue,
            "tiers": tx.rows("SELECT * FROM tiers WHERE show=?", sid),
        }


@router.put("/shows/{sid}/times")
def change_times(actor: Actor, sid: int, data: Times):
    with actor.open("organizer") as tx:
        show = managed(tx, sid)
        event = owned(tx, show["event"])
        require(event["state"] in ("draft", "published") and tx.now < show["start"])
        valid_times(tx, data)
        if tx.now >= show["sale"]:
            require(show["sale"] == data.sale, "开售后不能修改开售时间")
        tx.run(
            "UPDATE shows SET sale=?,start=?,finish=? WHERE id=?",
            data.sale,
            data.start,
            data.finish,
            sid,
        )
        tx.run(
            """UPDATE orders SET expires=min(expires,?) WHERE state IN ('offer','pending')
                  AND plan IN (SELECT id FROM plans WHERE show=?)""",
            data.start,
            sid,
        )
        reschedule(tx, sid, data.sale, data.start)
        tx.log("change_times", sid)
        return managed(tx, sid)


@router.post("/events/{eid}/submit")
def submit(actor: Actor, eid: int):
    with actor.open("organizer") as tx:
        require(owned(tx, eid)["state"] == "draft")
        require(
            tx.scalar(
                "SELECT count(*) FROM shows WHERE event=? AND start>?", eid, tx.now
            ),
            "请先创建未来场次",
        )
        tx.run("UPDATE events SET state='pending' WHERE id=?", eid)
        tx.log("submit", eid)
        return owned(tx, eid)


@router.post("/events/{eid}/review")
def review(actor: Actor, eid: int, approve: bool):
    with actor.open("admin") as tx:
        require(owned(tx, eid)["state"] == "pending")
        state = "published" if approve else "draft"
        tx.run("UPDATE events SET state=? WHERE id=?", state, eid)
        tx.log("review", eid, state)
        return owned(tx, eid)


@router.get("/manage/events")
def dashboard(actor: Actor):
    with actor.open("organizer", "admin", write=False) as tx:
        return tx.rows(
            "SELECT * FROM events WHERE owner=? OR ?='admin'", tx.uid, tx.role
        )


@router.put("/shows/{sid}/staff/{uid}")
def assign(actor: Actor, sid: int, uid: int):
    with actor.open("organizer") as tx:
        managed(tx, sid)
        require(
            tx.scalar("SELECT count(*) FROM users WHERE id=? AND role='checker'", uid),
            "请选择检票员",
        )
        tx.run("INSERT OR IGNORE INTO staff VALUES(?,?)", sid, uid)
        tx.log("assign_checker", sid, str(uid))
        return {"show": sid, "checker": uid}


@router.post("/events/{eid}/cancel")
def cancel_event(actor: Actor, eid: int):
    with actor.open("admin", "organizer") as tx:
        require(owned(tx, eid)["state"] == "published")
        # Close every queue before returning even the first seat.
        tx.run("UPDATE events SET state='cancelled' WHERE id=?", eid)
        plans = tx.rows(
            """SELECT p.id FROM plans p JOIN shows s ON p.show=s.id
                         WHERE s.event=? AND p.state IN ('open','locked','paid')""",
            eid,
        )
        for p in plans:
            tx.run(
                "UPDATE queue SET state='closed' WHERE plan=? AND state='waiting'",
                p["id"],
            )
            stop(tx, p["id"])
            schedule(tx, p["id"], "event_cancelled", tx.now)
        for p in plans:
            pid = p["id"]
            for order in tx.rows(
                "SELECT * FROM orders WHERE plan=? AND state IN ('offer','pending')",
                pid,
            ):
                cancel_order(tx, order, "cancel_by_event")
            closed = tx.run(
                "UPDATE plans SET state='cancelled' WHERE id=? AND state='open'", pid
            )
            if closed.rowcount:
                tx.log("close_plan", pid)
            tx.run(
                """UPDATE tickets SET state='void' WHERE state='valid' AND item IN
                      (SELECT i.id FROM items i JOIN orders o ON o.id=i.oid WHERE o.plan=?)""",
                pid,
            )
        tx.log("cancel_event", eid)
        return owned(tx, eid)


@router.get("/events")
def discover(
    actor: Actor,
    keyword: str = "",
    city: str | None = None,
    kind: str | None = None,
    max_price: int | None = None,
    available: bool = False,
):
    with actor.open(write=False) as tx:
        return tx.rows(
            """SELECT e.id AS event,e.title,e.kind,v.city,v.name AS venue,s.id AS show,
                          s.sale,s.start,s.finish,t.id AS tier,t.label,t.price,t.available
                          FROM events e JOIN shows s ON s.event=e.id JOIN venues v ON v.id=s.venue
                          JOIN tiers t ON t.show=s.id WHERE e.state='published' AND s.finish>?
                          AND instr(e.title,?)>0 AND (? IS NULL OR v.city=?) AND (? IS NULL OR e.kind=?)
                          AND (? IS NULL OR t.price<=?) AND (?=0 OR (t.available>0 AND s.sale<=? AND s.start>?))
                          ORDER BY s.start,t.id""",
            tx.now,
            keyword,
            city,
            city,
            kind,
            kind,
            max_price,
            max_price,
            available,
            tx.now,
            tx.now,
        )
