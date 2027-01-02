"""All stock transitions run inside the caller's write transaction."""

from collections import deque

from .db import require
from .notifications import dispatch, schedule, stop

LOCK_SECONDS = 300
OFFER_SECONDS = 300


def goal(tx, pid):
    return tx.one(
        """SELECT p.*,s.sale,s.start,e.state AS event_state FROM plans p
                     JOIN shows s ON s.id=p.show JOIN events e ON e.id=s.event WHERE p.id=?""",
        pid,
        missing="找不到该预约",
    )


def sale_open(tx, p):
    require(
        p["event_state"] == "published" and p["sale"] <= tx.now < p["start"],
        "不在售票时间内",
    )


def quantity(tx, pid):
    return tx.scalar("SELECT count(*) FROM guests WHERE plan=?", pid)


def reserve(tx, p, tier, locker, offer=False):
    pid = p["id"]
    qty = quantity(tx, pid)
    # 一条 UPDATE 同时检查余量和扣减整组人数，失败时不产生订单。
    changed = tx.run(
        """UPDATE tiers SET available=available-?
                      WHERE id=? AND show=? AND available>=?""",
        qty,
        tier,
        p["show"],
        qty,
    )
    if not changed.rowcount:
        return None
    state = "offer" if offer else "pending"
    ttl = OFFER_SECONDS if offer else LOCK_SECONDS
    oid = tx.insert(
        "orders",
        plan=pid,
        tier=tier,
        locker=locker,
        state=state,
        expires=min(p["start"], tx.now + ttl),
        created=tx.now,
    )
    tx.run(
        """INSERT INTO items(oid,attendee,price)
              SELECT ?,g.attendee,t.price FROM guests g JOIN tiers t ON t.id=? WHERE g.plan=?""",
        oid,
        tier,
        pid,
    )
    tx.run("UPDATE plans SET state='locked' WHERE id=?", pid)
    tx.run(
        """UPDATE queue SET state=CASE WHEN tier=? THEN 'allocated' ELSE 'closed' END
              WHERE plan=? AND state='waiting'""",
        tier,
        pid,
    )
    stop(tx, pid)
    if offer:
        schedule(tx, pid, "offer", tx.now, oid)
    tx.log("allocate" if offer else "lock", oid)
    return oid


def promote(tx, tier):
    # 同一预约在一个票档获配后，其他票档的队首也可能变化。用队列代替递归。
    work = deque([tier])
    while work:
        allocate_tier(tx, work.popleft(), work)


def allocate_tier(tx, tier, work):
    # 按登记编号先进先出。队首人数超过余票时不拆单，后面的预约不能插队。
    while True:
        head = tx.run(
            "SELECT plan FROM queue WHERE tier=? AND state='waiting' ORDER BY id LIMIT 1",
            tier,
        ).fetchone()
        if not head:
            return
        p = goal(tx, head[0])
        if (
            p["state"] != "open"
            or p["event_state"] != "published"
            or tx.now >= p["start"]
        ):
            tx.run(
                "UPDATE queue SET state='closed' WHERE plan=? AND state='waiting'",
                p["id"],
            )
            continue
        if tx.now < p["sale"]:
            return
        others = tx.rows(
            "SELECT tier FROM queue WHERE plan=? AND state='waiting' AND tier<>?",
            p["id"],
            tier,
        )
        if not reserve(tx, p, tier, p["owner"], True):
            return
        for other in others:
            work.append(other["tier"])


def release(tx, tier, qty):
    tx.run("UPDATE tiers SET available=available+? WHERE id=?", qty, tier)
    promote(tx, tier)


def cancel_order(tx, o, reason):
    require(
        o["state"] in ("pending", "offer"),
        "只能取消待支付订单或放弃候补名额，已付款请按明细退票",
    )
    tx.run("UPDATE orders SET state='cancelled' WHERE id=?", o["id"])
    tx.run("UPDATE plans SET state='cancelled' WHERE id=?", o["plan"])
    stop(tx, o["plan"])
    release(tx, o["tier"], quantity(tx, o["plan"]))
    tx.log(reason, o["id"])


def expire(tx):
    for order in tx.rows(
        "SELECT * FROM orders WHERE state IN ('pending','offer') AND expires<=? ORDER BY expires,id",
        tx.now,
    ):
        cancel_order(tx, order, "timeout")


def maintain(db, send):
    with db.transaction() as tx:
        expire(tx)
        for plan in tx.rows(
            """SELECT p.id FROM plans p JOIN shows s ON s.id=p.show
                              WHERE p.state='open' AND s.start<=?""",
            tx.now,
        ):
            tx.run("UPDATE plans SET state='expired' WHERE id=?", plan["id"])
            stop(tx, plan["id"])
            tx.log("close_plan", plan["id"])
        tx.run(
            """UPDATE queue SET state='closed' WHERE state='waiting' AND plan IN
                  (SELECT p.id FROM plans p JOIN shows s ON p.show=s.id WHERE s.start<=?)""",
            tx.now,
        )
        for ticket in tx.rows(
            """SELECT id FROM tickets WHERE state='valid' AND show IN
                                 (SELECT id FROM shows WHERE finish<=?)""",
            tx.now,
        ):
            tx.run("UPDATE tickets SET state='absent' WHERE id=?", ticket["id"])
            tx.log("absent", ticket["id"])
        dispatch(tx, send)
