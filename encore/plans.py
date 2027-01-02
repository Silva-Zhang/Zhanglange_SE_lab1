"""A plan is both a saved preference list and a shared purchase goal."""

from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from .accounts import Actor, Name
from .db import allow, require
from .inventory import expire, goal, promote, reserve, sale_open
from .notifications import schedule, stop
from .parameters import BodyId, PlanId, UserId

router = APIRouter(tags=["预约与帮抢"])


class Plan(BaseModel):
    show: BodyId = Field(description="场次编号", examples=[1])
    tiers: list[BodyId] = Field(
        description="同场票档编号，按偏好从高到低排列",
        examples=[[1, 2]],
        min_length=1,
        max_length=100,
    )
    attendees: list[BodyId] = Field(
        description="本人名下的观演人编号，每人一张票",
        examples=[[1]],
        min_length=1,
        max_length=100,
    )
    minutes: int | None = Field(
        default=None,
        ge=0,
        le=10080,
        description="开售前多少分钟提醒，留空不提醒",
        examples=[5],
    )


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


@router.post(
    "/plans",
    status_code=201,
    summary="保存抢票预约",
    description="按顺序尝试票档，所有观演人整组购票。保存预约不会扣减库存。",
)
def save(actor: Actor, data: Plan):
    with actor.open("viewer") as tx:
        show = tx.one(
            """SELECT s.* FROM shows s JOIN events e ON s.event=e.id
                       WHERE s.id=? AND e.state='published'""",
            data.show,
            missing="该场次不存在或演出尚未发布",
        )
        require(tx.now < show["start"], "报名已截止")
        require(
            len(set(data.tiers)) == len(data.tiers), "同一预约不能重复选择票档", 422
        )
        require(
            len(set(data.attendees)) == len(data.attendees),
            "同一预约不能重复添加观演人",
            422,
        )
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


@router.get(
    "/plans", summary="查看预约列表", description="包括自己创建和受邀帮抢的预约。"
)
def plans(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows(
            """SELECT * FROM plans WHERE owner=? OR id IN
                          (SELECT plan FROM helpers WHERE uid=?) ORDER BY id DESC""",
            tx.uid,
            tx.uid,
        )


@router.get(
    "/plans/{pid}",
    summary="查看预约详情",
    description="成员可看偏好和余票，只有创建者能看观演人及帮抢名单。",
)
def detail(
    actor: Actor,
    pid: PlanId,
):
    with actor.open("viewer", write=False) as tx:
        p = member(tx, pid)
        p["tiers"] = preferences(tx, pid)
        p["waiting"] = tx.rows("SELECT tier,state,joined FROM queue WHERE plan=?", pid)
        if p["owner"] == tx.uid:
            p["guests"] = tx.rows("SELECT attendee FROM guests WHERE plan=?", pid)
            p["helpers"] = tx.rows("SELECT uid FROM helpers WHERE plan=?", pid)
        return p


@router.put(
    "/plans/{pid}/helpers/{uid}",
    summary="管理帮抢好友",
    description="创建者可在锁票前添加或移除其他观众。演示中 Bob 的编号是 2。",
)
def helper(
    actor: Actor,
    pid: PlanId,
    uid: UserId,
    join: Annotated[
        bool, Query(description="true 添加好友，false 移除好友", examples=[True])
    ] = True,
):
    with actor.open("viewer") as tx:
        require(
            owner(tx, pid)["state"] == "open", "只有未锁票且未结束的预约可以修改或取消"
        )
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


@router.post(
    "/plans/{pid}/cancel",
    summary="取消预约",
    description="创建者停止提醒并退出候补。已经锁票时请改用取消订单接口。",
)
def cancel(
    actor: Actor,
    pid: PlanId,
):
    with actor.open("viewer") as tx:
        require(
            owner(tx, pid)["state"] == "open", "只有未锁票且未结束的预约可以修改或取消"
        )
        tx.run("UPDATE plans SET state='cancelled' WHERE id=?", pid)
        tx.run("UPDATE queue SET state='closed' WHERE plan=? AND state='waiting'", pid)
        stop(tx, pid)
        for tier in preferences(tx, pid):
            promote(tx, tier["id"])
        tx.log("cancel_plan", pid)
        return {"state": "cancelled"}


@router.post(
    "/plans/{pid}/buy",
    summary="按偏好抢票",
    description="创建者或好友可提交。pending 表示已锁票，须在 5 分钟内付款。sold_out 表示未锁到，可申请候补。",
)
def buy(
    actor: Actor,
    pid: PlanId,
    key: Annotated[
        Name,
        Query(
            description="本次请求的唯一编号。重试沿用原值，新预约换一个值",
            examples=["first"],
        ),
    ],
):
    with actor.open("viewer") as tx:
        expire(tx)
        p = member(tx, pid)
        # 先查成功请求，再查预约状态。网络重试时预约已锁定，仍应返回原订单。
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
        return try_preferences(tx, p, pid, key)


def try_preferences(tx, p, pid, key):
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
    # 售罄是正常业务结果，保留本次处理的超时释放。
    return {"state": "sold_out", "plan": pid}


@router.post(
    "/plans/{pid}/wait",
    summary="加入候补",
    description="仅创建者可登记。按票档排队，任一档获配后自动关闭其余候补。",
)
def waitlist(
    actor: Actor,
    pid: PlanId,
):
    with actor.open("viewer") as tx:
        expire(tx)
        p = owner(tx, pid)
        require(p["state"] == "open", "该预约已锁票或已结束，无法加入候补")
        sale_open(tx, p)
        tiers = preferences(tx, pid)
        for tier in tiers:
            tx.run(
                "INSERT OR IGNORE INTO queue(plan,tier,joined) VALUES(?,?,?)",
                pid,
                tier["id"],
                tx.now,
            )
        for tier in tiers:
            promote(tx, tier["id"])
        tx.log("wait", pid)
        return tx.rows("SELECT * FROM queue WHERE plan=?", pid)
