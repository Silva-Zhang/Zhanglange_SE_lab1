"""Local payment simulation, per-item refunds and independent admission."""

import secrets
from typing import Annotated

from fastapi import APIRouter, Body

from .accounts import Actor, Name
from .db import allow, require
from .inventory import LOCK_SECONDS, cancel_order, goal, release, sale_open
from .notifications import reminders

router = APIRouter(tags=["交易与检票"])


def access(tx, oid, owner_only=False):
    order = tx.one("SELECT * FROM orders WHERE id=?", oid)
    p = goal(tx, order["plan"])
    allow(p["owner"] == tx.uid or (not owner_only and tx.uid == order["locker"]))
    return order, p


def live(tx, o, p):
    sale_open(tx, p)
    require(tx.now < o["expires"], "锁票已过期")


@router.get("/orders")
def history(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows(
            """SELECT o.*,sum(i.price) AS amount FROM orders o JOIN plans p ON p.id=o.plan
                          JOIN items i ON i.oid=o.id WHERE p.owner=? OR o.locker=?
                          GROUP BY o.id ORDER BY o.id DESC""",
            tx.uid,
            tx.uid,
        )


@router.get("/orders/{oid}")
def order_detail(actor: Actor, oid: int):
    with actor.open("viewer", write=False) as tx:
        o, p = access(tx, oid)
        o["amount"] = tx.scalar("SELECT sum(price) FROM items WHERE oid=?", oid)
        if p["owner"] == tx.uid:
            o["items"] = tx.rows("SELECT * FROM items WHERE oid=?", oid)
        return o


@router.post("/orders/{oid}/confirm")
def confirm(actor: Actor, oid: int):
    with actor.open("viewer") as tx:
        o, p = access(tx, oid, True)
        require(o["state"] == "offer")
        live(tx, o, p)
        tx.run(
            "UPDATE orders SET state='pending',expires=? WHERE id=?",
            min(p["start"], tx.now + LOCK_SECONDS),
            oid,
        )
        tx.run("UPDATE messages SET state='revoked' WHERE oid=? AND kind='offer'", oid)
        tx.log("confirm", oid)
        return tx.one("SELECT * FROM orders WHERE id=?", oid)


@router.post("/orders/{oid}/cancel")
def cancel(actor: Actor, oid: int):
    with actor.open("viewer") as tx:
        o, _ = access(tx, oid, True)
        cancel_order(tx, o, "decline" if o["state"] == "offer" else "cancel_order")
        return {"state": "cancelled"}


def next_number(tx, sid, mode):
    if mode == "none":
        return None
    if mode == "payment":
        return tx.scalar(
            "SELECT coalesce(max(number),0)+1 FROM tickets WHERE show=?", sid
        )
    while True:
        number = secrets.randbelow(999999999) + 1
        if not tx.scalar(
            "SELECT count(*) FROM tickets WHERE show=? AND number=?", sid, number
        ):
            return number


def issue(tx, p, items):
    sid = p["show"]
    mode = tx.scalar("SELECT numbering FROM shows WHERE id=?", sid)
    for item in items:
        ticket = tx.insert(
            "tickets",
            item=item["id"],
            show=sid,
            code=secrets.token_urlsafe(24),
            number=next_number(tx, sid, mode),
        )
        reminders(tx, p["id"], ticket, p["start"])
        tx.log("issue", ticket)


@router.post("/orders/{oid}/pay")
def pay(actor: Actor, oid: int):
    with actor.open("viewer") as tx:
        o, p = access(tx, oid)
        if o["state"] in ("paid", "partial", "refunded"):
            return tx.one("SELECT * FROM payments WHERE oid=?", oid)
        require(o["state"] == "pending", "只有待支付订单可以付款")
        live(tx, o, p)
        items = tx.rows("SELECT * FROM items WHERE oid=? ORDER BY id", oid)
        tx.insert(
            "payments",
            oid=oid,
            payer=tx.uid,
            amount=sum(i["price"] for i in items),
            paid=tx.now,
            reference=secrets.token_hex(16),
        )
        tx.run("UPDATE orders SET state='paid' WHERE id=?", oid)
        tx.run("UPDATE plans SET state='paid' WHERE id=?", p["id"])
        issue(tx, p, items)
        tx.log("pay", oid)
        return tx.one("SELECT * FROM payments WHERE oid=?", oid)


@router.post("/orders/{oid}/refund/{item}")
def refund(actor: Actor, oid: int, item: int):
    with actor.open("viewer") as tx:
        o, p = access(tx, oid, True)
        row = tx.one("SELECT * FROM items WHERE id=? AND oid=?", item, oid)
        if row["refunded"] is not None:
            return {"state": o["state"], "amount": row["price"]}
        require(o["state"] in ("paid", "partial"))
        require(
            tx.now < p["start"] or p["event_state"] == "cancelled", "已过可退票时间"
        )
        ticket = tx.one("SELECT * FROM tickets WHERE item=?", item)
        require(ticket["state"] in ("valid", "void"), "该票不能退款")
        tx.run("UPDATE items SET refunded=? WHERE id=?", tx.now, item)
        tx.run("UPDATE tickets SET state='refunded' WHERE id=?", ticket["id"])
        tx.run("UPDATE messages SET state='revoked' WHERE ticket=?", ticket["id"])
        left = tx.scalar(
            "SELECT count(*) FROM items WHERE oid=? AND refunded IS NULL", oid
        )
        state = "partial" if left else "refunded"
        tx.run("UPDATE orders SET state=? WHERE id=?", state, oid)
        if not left:
            tx.run("UPDATE plans SET state='refunded' WHERE id=?", p["id"])
        release(tx, o["tier"], 1)
        tx.log("refund", item, state)
        return {"state": state, "amount": row["price"]}


@router.get("/tickets")
def wallet(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows(
            """SELECT t.id,t.item,t.show,t.state,i.attendee,i.oid,e.title,
                          CASE WHEN t.state='valid' THEN t.code END AS code,
                          CASE WHEN t.state IN ('valid','used') THEN t.number END AS number
                          FROM tickets t JOIN items i ON i.id=t.item JOIN orders o ON o.id=i.oid
                          JOIN plans p ON p.id=o.plan JOIN shows s ON s.id=p.show
                          JOIN events e ON e.id=s.event WHERE p.owner=? ORDER BY t.id""",
            tx.uid,
        )


@router.post("/shows/{sid}/check")
def check(actor: Actor, sid: int, code: Annotated[Name, Body(embed=True)]):
    with actor.open("checker") as tx:
        allow(
            tx.scalar("SELECT count(*) FROM staff WHERE uid=? AND show=?", tx.uid, sid)
        )
        ticket = tx.one(
            """SELECT t.*,s.finish,e.state AS event_state FROM tickets t
                         JOIN shows s ON s.id=t.show JOIN events e ON s.event=e.id
                         WHERE t.code=? AND t.show=?""",
            code,
            sid,
        )
        require(
            ticket["state"] == "valid"
            and ticket["event_state"] == "published"
            and tx.now < ticket["finish"],
            "票已失效或已核销",
        )
        tx.run("UPDATE tickets SET state='used' WHERE id=?", ticket["id"])
        tx.insert("checks", ticket=ticket["id"], operator=tx.uid, stamp=tx.now)
        tx.log("check", ticket["id"])
        return {"ticket": ticket["id"], "number": ticket["number"], "state": "used"}
