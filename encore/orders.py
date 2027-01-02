"""Local payment simulation, per-item refunds and independent admission."""

import secrets
from typing import Annotated

from fastapi import APIRouter, Body

from .accounts import Actor, Name
from .db import allow, require
from .inventory import LOCK_SECONDS, cancel_order, goal, release, sale_open
from .notifications import reminders
from .parameters import ItemId, OrderId, ShowId

router = APIRouter(tags=["交易与检票"])


def access(tx, oid, owner_only=False):
    order = tx.one("SELECT * FROM orders WHERE id=?", oid, missing="找不到该订单")
    p = goal(tx, order["plan"])
    # 参与帮抢不等于拥有订单。实际锁票者可付款，确认、取消和退款仅限创建者。
    allow(p["owner"] == tx.uid or (not owner_only and tx.uid == order["locker"]))
    return order, p


def live(tx, o, p):
    sale_open(tx, p)
    require(tx.now < o["expires"], "锁票已过期")


@router.get(
    "/orders",
    summary="查看订单列表",
    description="列出本人创建或实际帮抢成功的订单，金额单位为分。",
)
def history(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows(
            """SELECT o.*,sum(i.price) AS amount FROM orders o JOIN plans p ON p.id=o.plan
                          JOIN items i ON i.oid=o.id WHERE p.owner=? OR o.locker=?
                          GROUP BY o.id ORDER BY o.id DESC""",
            tx.uid,
            tx.uid,
        )


@router.get(
    "/orders/{oid}",
    summary="查看订单详情",
    description="创建者可查看订单明细。实际锁票的好友只能看订单和金额。",
)
def order_detail(
    actor: Actor,
    oid: OrderId,
):
    with actor.open("viewer", write=False) as tx:
        o, p = access(tx, oid)
        o["amount"] = tx.scalar("SELECT sum(price) FROM items WHERE oid=?", oid)
        if p["owner"] == tx.uid:
            o["items"] = tx.rows("SELECT * FROM items WHERE oid=?", oid)
        return o


@router.post(
    "/orders/{oid}/confirm",
    summary="确认候补名额",
    description="创建者在保留期内确认 offer，再调用支付接口。",
)
def confirm(
    actor: Actor,
    oid: OrderId,
):
    with actor.open("viewer") as tx:
        o, p = access(tx, oid, True)
        require(o["state"] == "offer", "只有待确认的候补名额可以确认")
        live(tx, o, p)
        tx.run(
            "UPDATE orders SET state='pending',expires=? WHERE id=?",
            min(p["start"], tx.now + LOCK_SECONDS),
            oid,
        )
        tx.run("UPDATE messages SET state='revoked' WHERE oid=? AND kind='offer'", oid)
        tx.log("confirm", oid)
        return tx.one("SELECT * FROM orders WHERE id=?", oid)


@router.post(
    "/orders/{oid}/cancel",
    summary="取消订单或放弃候补",
    description="创建者释放尚未付款的名额，系统优先分配给队首。",
)
def cancel(
    actor: Actor,
    oid: OrderId,
):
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


@router.post(
    "/orders/{oid}/pay",
    summary="模拟付款",
    description="仅创建者和实际锁票者可付。重复请求返回原交易，不会再次出票。",
)
def pay(
    actor: Actor,
    oid: OrderId,
):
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


@router.post(
    "/orders/{oid}/refund/{item}",
    summary="按明细退款",
    description="创建者填写订单编号和明细编号。开演前未核销的票可退，退一张只释放一个名额。",
)
def refund(
    actor: Actor,
    oid: OrderId,
    item: ItemId,
):
    with actor.open("viewer") as tx:
        o, p = access(tx, oid, True)
        row = tx.one(
            "SELECT * FROM items WHERE id=? AND oid=?",
            item,
            oid,
            missing="订单中没有这条明细，请使用票夹中的 item",
        )
        # 退款重试直接返回已记录的结果，避免对同一张票重复释放库存。
        if row["refunded"] is not None:
            return {"state": o["state"], "amount": row["price"]}
        require(o["state"] in ("paid", "partial"), "订单尚未支付或已取消，无法退款")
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


@router.get(
    "/tickets",
    summary="查看我的电子票",
    description="查看票码、入场序号和明细编号。退款用 item，检票用 code。",
)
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


@router.post(
    "/shows/{sid}/check",
    summary="核销电子票",
    description="仅授权检票员可核销本场有效票，每张限一次。",
)
def check(
    actor: Actor,
    sid: ShowId,
    code: Annotated[
        Name,
        Body(
            embed=True, description="票夹中的有效票码", examples=["替换为电子票的code"]
        ),
    ],
):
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
            missing="该场次没有对应的电子票",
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
