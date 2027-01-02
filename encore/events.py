"""Organizer editing, publication and discovery."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field, StrictInt

from .accounts import Actor, Name
from .db import allow, require
from .inventory import cancel_order
from .notifications import reschedule, schedule, stop
from .parameters import MAX_ID, CheckerId, EventId, ShowId

router = APIRouter(tags=["演出"])


class Event(BaseModel):
    title: Name = Field(description="演出名称", examples=["安可冬日专场"])
    kind: Name = Field(description="演出类型", examples=["音乐会"])


class Times(BaseModel):
    sale: StrictInt = Field(description="开售时间，Unix 秒", examples=[1893456000])
    start: StrictInt = Field(description="开演时间，Unix 秒", examples=[1893542400])
    finish: StrictInt = Field(description="结束时间，Unix 秒", examples=[1893549600])


class Tier(BaseModel):
    label: Name = Field(description="本场唯一的票档名称", examples=["A 区"])
    price: StrictInt = Field(
        ge=0, le=1000000, description="单价，单位分", examples=[48000]
    )
    capacity: StrictInt = Field(
        gt=0, le=1000000, description="可售总张数", examples=[100]
    )


class Show(Times):
    city: Name = Field(description="城市", examples=["南京"])
    venue: Name = Field(description="场馆名称", examples=["示例音乐厅"])
    numbering: Literal["none", "payment", "random"] = Field(
        default="none",
        description="入场序号按付款顺序、随机或不编号",
        examples=["payment"],
    )
    tiers: list[Tier] = Field(
        min_length=1,
        max_length=100,
        description="至少一个票档",
        examples=[[{"label": "A 区", "price": 48000, "capacity": 100}]],
    )


def owned(tx, eid):
    event = tx.one("SELECT * FROM events WHERE id=?", eid, missing="找不到该演出")
    allow(event["owner"] == tx.uid or tx.role == "admin")
    return event


def require_state(tx, eid, state):
    event = owned(tx, eid)
    names = {
        "draft": "草稿",
        "pending": "待审核",
        "published": "已发布",
        "cancelled": "已取消",
    }
    require(
        event["state"] == state,
        f"演出当前为{names[event['state']]}，此操作要求演出为{names[state]}",
    )
    return event


def managed(tx, sid):
    show = tx.one("SELECT * FROM shows WHERE id=?", sid, missing="找不到该场次")
    owned(tx, show["event"])
    return show


def valid_times(tx, times):
    require(
        0 <= times.sale < times.start < times.finish <= 253402300799
        and times.start > tx.now,
        "请检查开售、开演和结束时间",
        422,
    )


@router.post(
    "/events",
    status_code=201,
    summary="创建演出草稿",
    description="主办方填写演出名称与类型，再给演出添加场次。",
)
def create_event(actor: Actor, data: Event):
    with actor.open("organizer") as tx:
        eid = tx.insert("events", owner=tx.uid, **data.model_dump())
        tx.log("create_event", eid)
        return owned(tx, eid)


@router.put(
    "/events/{eid}",
    summary="编辑演出",
    description="主办方只能修改草稿，审核驳回后可以重提。",
)
def edit_event(
    actor: Actor,
    eid: EventId,
    data: Event,
):
    with actor.open("organizer") as tx:
        require_state(tx, eid, "draft")
        tx.run(
            "UPDATE events SET title=?,kind=? WHERE id=?", data.title, data.kind, eid
        )
        tx.log("edit_event", eid)
        return owned(tx, eid)


@router.post(
    "/events/{eid}/shows",
    status_code=201,
    summary="新增场次与票档",
    description="主办方为草稿添加场次。时间用 Unix 秒，价格用分，票档名称必须唯一。",
)
def add_show(
    actor: Actor,
    eid: EventId,
    data: Show,
):
    with actor.open("organizer") as tx:
        require_state(tx, eid, "draft")
        valid_times(tx, data)
        require(
            len({tier.label for tier in data.tiers}) == len(data.tiers),
            "同一场次的票档名称不能重复",
            422,
        )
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


@router.put(
    "/shows/{sid}/times",
    summary="调整场次时间",
    description="主办方可在开演前调整时间。开售后不能更改开售时间，相关待发提醒会重新安排。",
)
def change_times(
    actor: Actor,
    sid: ShowId,
    data: Times,
):
    with actor.open("organizer") as tx:
        show = managed(tx, sid)
        event = owned(tx, show["event"])
        require(
            event["state"] in ("draft", "published") and tx.now < show["start"],
            "只允许调整未开演的草稿或已发布场次",
        )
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


@router.post(
    "/events/{eid}/submit",
    summary="提交演出审核",
    description="至少需要一个未来场次，提交后等待管理员审核。",
)
def submit(
    actor: Actor,
    eid: EventId,
):
    with actor.open("organizer") as tx:
        require_state(tx, eid, "draft")
        require(
            tx.scalar(
                "SELECT count(*) FROM shows WHERE event=? AND start>?", eid, tx.now
            ),
            "请先创建未来场次",
        )
        tx.run("UPDATE events SET state='pending' WHERE id=?", eid)
        tx.log("submit", eid)
        return owned(tx, eid)


@router.post(
    "/events/{eid}/review",
    summary="审核演出",
    description="管理员批准后公开演出，驳回后退回草稿。",
)
def review(
    actor: Actor,
    eid: EventId,
    approve: Annotated[
        bool, Query(description="true 表示通过，false 表示驳回", examples=[True])
    ],
):
    with actor.open("admin") as tx:
        require_state(tx, eid, "pending")
        # 送审和批准之间可能隔了数天，批准时重新检查场次，仍允许驳回。
        if approve:
            require(
                tx.scalar(
                    "SELECT count(*) FROM shows WHERE event=? AND start>?", eid, tx.now
                ),
                "所有场次均已开演，请驳回后重新安排场次",
            )
        state = "published" if approve else "draft"
        tx.run("UPDATE events SET state=? WHERE id=?", state, eid)
        tx.log("review", eid, state)
        return owned(tx, eid)


@router.get(
    "/manage/events",
    summary="查看管理范围内的演出",
    description="主办方查看自有演出，管理员可查看所有状态的演出。",
)
def dashboard(actor: Actor):
    with actor.open("organizer", "admin", write=False) as tx:
        return tx.rows(
            "SELECT * FROM events WHERE owner=? OR ?='admin'", tx.uid, tx.role
        )


@router.put(
    "/shows/{sid}/staff/{uid}",
    summary="授权检票员",
    description="主办方将检票员账号绑定到指定场次。",
)
def assign(
    actor: Actor,
    sid: ShowId,
    uid: CheckerId,
):
    with actor.open("organizer") as tx:
        managed(tx, sid)
        require(
            tx.scalar("SELECT count(*) FROM users WHERE id=? AND role='checker'", uid),
            "请选择检票员",
        )
        tx.run("INSERT OR IGNORE INTO staff VALUES(?,?)", sid, uid)
        tx.log("assign_checker", sid, str(uid))
        return {"show": sid, "checker": uid}


@router.post(
    "/events/{eid}/cancel",
    summary="取消演出",
    description="主办方或管理员关闭候补、释放未付款名额并作废未用票。已付款项另行退款。",
)
def cancel_event(
    actor: Actor,
    eid: EventId,
):
    with actor.open("admin", "organizer") as tx:
        require_state(tx, eid, "published")
        # 先关闭所有队列，再释放锁票。否则退票可能触发已取消演出的候补递补。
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
            close_plan(tx, p["id"])
        tx.log("cancel_event", eid)
        return owned(tx, eid)


def close_plan(tx, pid):
    # 已付款订单保留交易记录，先作废未核销票，再由购票人逐张退款。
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


@router.get(
    "/events",
    summary="搜索演出和余票",
    description="按票档返回已发布且尚未结束的演出。筛选条件可组合使用，留空表示不限。",
)
def discover(
    actor: Actor,
    keyword: Annotated[
        str, Query(description="演出名称包含的文字", examples=["冬日"])
    ] = "",
    city: Annotated[
        str | None, Query(description="场馆所在城市", examples=["南京"])
    ] = None,
    kind: Annotated[
        str | None, Query(description="演出类型", examples=["音乐会"])
    ] = None,
    max_price: Annotated[
        int | None,
        Query(
            description="最高票价，单位分，48000 对应 480 元",
            examples=[48000],
            ge=0,
            le=MAX_ID,
        ),
    ] = None,
    available: Annotated[
        bool, Query(description="只显示正在售票且有余票的票档", examples=[True])
    ] = False,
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
