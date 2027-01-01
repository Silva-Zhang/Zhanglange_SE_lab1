"""A plan is both a saved preference list and a shared purchase goal."""

from fastapi import APIRouter
from pydantic import BaseModel, Field, PositiveInt

from .accounts import Actor, Name
from .db import allow, require
from .inventory import expire, goal, promote, reserve, sale_open
from .notifications import schedule, stop

router = APIRouter(tags=["预约与帮抢"])


class Plan(BaseModel):
    show: PositiveInt
    tiers: list[PositiveInt] = Field(min_length=1, max_length=100)
    attendees: list[PositiveInt] = Field(min_length=1, max_length=100)
    minutes: int | None = Field(default=None, ge=0, le=10080)


def owner(tx, pid):
    p = goal(tx, pid)
    allow(p["owner"] == tx.uid)
    return p


def member(tx, pid):
    p = goal(tx, pid)
    allow(
        p["owner"] == tx.uid
        or tx.scalar("SELECT count(*) FROM helpers WHERE plan=? AND uid=?", pid, tx.uid)
    )
    return p


def preferences(tx, pid):
    return tx.rows(
        """SELECT t.id,t.label,t.price,t.available FROM preferences f
                      JOIN tiers t ON t.id=f.tier WHERE f.plan=? ORDER BY f.rank""",
        pid,
    )


@router.post("/plans", status_code=201)
def save(actor: Actor, data: Plan):
    with actor.open("viewer") as tx:
        show = tx.one(
            """SELECT s.* FROM shows s JOIN events e ON s.event=e.id
                       WHERE s.id=? AND e.state='published'""",
            data.show,
        )
        require(tx.now < show["start"], "报名已截止")
        pid = tx.insert(
            "plans", owner=tx.uid, show=data.show, minutes=data.minutes, created=tx.now
        )
        for rank, tier in enumerate(data.tiers):
            require(
                tx.scalar(
                    "SELECT count(*) FROM tiers WHERE show=? AND id=?", data.show, tier
                ),
                "票档不属于该场次",
                422,
            )
            tx.insert("preferences", plan=pid, tier=tier, rank=rank)
        for guest in data.attendees:
            allow(
                tx.scalar(
                    "SELECT count(*) FROM attendees WHERE owner=? AND id=?",
                    tx.uid,
                    guest,
                )
            )
            tx.insert("guests", plan=pid, attendee=guest)
        if data.minutes is not None and show["sale"] > tx.now:
            schedule(tx, pid, "alarm", max(tx.now, show["sale"] - 60 * data.minutes))
        tx.log("save_plan", pid)
        return {"id": pid, "sale": show["sale"], "tiers": preferences(tx, pid)}


@router.get("/plans")
def plans(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows(
            """SELECT * FROM plans WHERE owner=? OR id IN
                          (SELECT plan FROM helpers WHERE uid=?) ORDER BY id DESC""",
            tx.uid,
            tx.uid,
        )


@router.get("/plans/{pid}")
def detail(actor: Actor, pid: int):
    with actor.open("viewer", write=False) as tx:
        p = member(tx, pid)
        p["tiers"] = preferences(tx, pid)
        p["waiting"] = tx.rows("SELECT tier,state,joined FROM queue WHERE plan=?", pid)
        if p["owner"] == tx.uid:
            p["guests"] = tx.rows("SELECT attendee FROM guests WHERE plan=?", pid)
            p["helpers"] = tx.rows("SELECT uid FROM helpers WHERE plan=?", pid)
        return p


@router.put("/plans/{pid}/helpers/{uid}")
def helper(actor: Actor, pid: int, uid: int, join: bool = True):
    with actor.open("viewer") as tx:
        require(owner(tx, pid)["state"] == "open")
        require(
            uid != tx.uid
            and tx.scalar(
                "SELECT count(*) FROM users WHERE id=? AND role='viewer'", uid
            ),
            "请选择其他观众",
        )
        if join:
            tx.run("INSERT OR IGNORE INTO helpers VALUES(?,?)", pid, uid)
        else:
            tx.run("DELETE FROM helpers WHERE plan=? AND uid=?", pid, uid)
        tx.log("invite" if join else "remove", pid, str(uid))
        return tx.rows("SELECT uid FROM helpers WHERE plan=?", pid)


@router.post("/plans/{pid}/cancel")
def cancel(actor: Actor, pid: int):
    with actor.open("viewer") as tx:
        require(owner(tx, pid)["state"] == "open")
        tx.run("UPDATE plans SET state='cancelled' WHERE id=?", pid)
        tx.run("UPDATE queue SET state='closed' WHERE plan=? AND state='waiting'", pid)
        stop(tx, pid)
        for tier in preferences(tx, pid):
            promote(tx, tier["id"])
        tx.log("cancel_plan", pid)
        return {"state": "cancelled"}


@router.post("/plans/{pid}/buy")
def buy(actor: Actor, pid: int, key: Name):
    with actor.open("viewer") as tx:
        expire(tx)
        p = member(tx, pid)
        prior = tx.run(
            """SELECT o.id,o.plan,o.state FROM requests r JOIN orders o ON o.id=r.oid
                        WHERE r.uid=? AND r.key=?""",
            tx.uid,
            key,
        ).fetchone()
        if prior:
            require(prior["plan"] == pid, "请求编号已用于另一预约")
            return dict(prior)
        require(p["state"] == "open", "该预约已锁票或已结束")
        sale_open(tx, p)
        for tier in preferences(tx, pid):
            tid = tier["id"]
            if tx.scalar(
                "SELECT count(*) FROM queue WHERE tier=? AND state='waiting'", tid
            ):
                continue
            oid = reserve(tx, p, tid, tx.uid)
            if oid:
                tx.insert("requests", uid=tx.uid, key=key, oid=oid)
                return {"id": oid, "plan": pid, "state": "pending"}
        # Return a normal business result so expiry work is committed.
        return {"state": "sold_out", "plan": pid}


@router.post("/plans/{pid}/wait")
def waitlist(actor: Actor, pid: int):
    with actor.open("viewer") as tx:
        expire(tx)
        p = owner(tx, pid)
        require(p["state"] == "open")
        sale_open(tx, p)
        for tier in preferences(tx, pid):
            tx.run(
                "INSERT OR IGNORE INTO queue(plan,tier,joined) VALUES(?,?,?)",
                pid,
                tier["id"],
                tx.now,
            )
        for tier in preferences(tx, pid):
            promote(tx, tier["id"])
        tx.log("wait", pid)
        return tx.rows("SELECT * FROM queue WHERE plan=?", pid)
