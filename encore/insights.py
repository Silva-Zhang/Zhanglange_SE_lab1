"""Read models for review, inventory reconciliation and post-sale follow-up."""

from typing import Annotated

from fastapi import APIRouter, Query

from .accounts import Actor
from .db import allow, require
from .events import managed, owned
from .parameters import MAX_ID, EventId, PlanId, ShowId

router = APIRouter(tags=["运营查询"])


@router.get(
    "/manage/events/{eid}",
    summary="查看送审详情",
    description="查看演出的全部场次、票档与检票员。",
)
def review_detail(
    actor: Actor,
    eid: EventId,
):
    """Inspect the complete unpublished program before approval."""
    with actor.open("admin", "organizer", write=False) as tx:
        event = owned(tx, eid)
        shows = tx.rows(
            """SELECT s.*,v.name,v.city FROM shows s JOIN venues v ON v.id=s.venue
                         WHERE s.event=? ORDER BY s.start""",
            eid,
        )
        for show in shows:
            show["tiers"] = tx.rows(
                "SELECT * FROM tiers WHERE show=? ORDER BY price", show["id"]
            )
            show["checkers"] = tx.rows("SELECT uid FROM staff WHERE show=?", show["id"])
        event["shows"] = shows
        return event


@router.get(
    "/shows/{sid}/trends",
    summary="查看预约人数变化",
    description="按日志顺序返回每次变动人数及累计人数。",
)
def trends(
    actor: Actor,
    sid: ShowId,
    tier: Annotated[
        int, Query(description="该场次的票档编号", gt=0, le=MAX_ID, examples=[1])
    ],
):
    """Reconstruct changes to pre-sale interest in audit order, even within one second."""
    with actor.open("admin", "organizer", write=False) as tx:
        managed(tx, sid)
        require(
            tx.scalar("SELECT count(*) FROM tiers WHERE show=? AND id=?", sid, tier),
            "场次没有此票档",
            404,
        )
        changes = tx.rows(
            """WITH changes AS (
             SELECT id,stamp,action,target AS plan FROM audit WHERE action IN ('save_plan','cancel_plan','close_plan')
             UNION ALL
             SELECT a.id,a.stamp,a.action,o.plan FROM audit a JOIN orders o ON a.target=o.id
             WHERE a.action IN ('lock','allocate'))
             SELECT c.id,c.stamp,c.action,count(*) AS people
             FROM changes c JOIN preferences f ON c.plan=f.plan JOIN guests g ON g.plan=c.plan
             WHERE f.tier=? GROUP BY c.id ORDER BY c.id""",
            tier,
        )
        total = 0
        for change in changes:
            count = change.pop("people")
            delta = count if change["action"] == "save_plan" else -count
            total += delta
            change["delta"] = delta
            change["total"] = total
        return changes


def balance(tx, tier):
    """Reconstruct occupancy from individual claims, independently of the stock counter."""
    tid = tier["id"]
    counts = tx.rows(
        """SELECT o.state,count(*) AS n FROM items i JOIN orders o ON i.oid=o.id
                      WHERE o.tier=? AND i.refunded IS NULL AND o.state!='cancelled' GROUP BY o.state""",
        tid,
    )
    by_state = {row["state"]: row["n"] for row in counts}
    paid = by_state.get("paid", 0) + by_state.get("partial", 0)
    held = by_state.get("pending", 0)
    offered = by_state.get("offer", 0)
    accounted = paid + held + offered + tier["available"]
    tickets = tx.scalar(
        """SELECT count(*) FROM tickets t JOIN items i ON t.item=i.id
                         JOIN orders o ON o.id=i.oid WHERE o.tier=? AND t.state!='refunded'""",
        tid,
    )
    return {
        "tier": tid,
        "available": tier["available"],
        "held": held,
        "offered": offered,
        "paid": paid,
        "capacity": tier["capacity"],
        "stock_difference": tier["capacity"] - accounted,
        "ticket_difference": paid - tickets,
        "consistent": accounted == tier["capacity"] and paid == tickets,
    }


@router.get(
    "/shows/{sid}/balance",
    summary="核对库存与收款",
    description="从订单明细独立计算占用量，核对库存、出票和交易金额。",
)
def reconcile(
    actor: Actor,
    sid: ShowId,
):
    with actor.open("admin", "organizer", write=False) as tx:
        managed(tx, sid)
        tiers = tx.rows("SELECT * FROM tiers WHERE show=?", sid)
        summary = [balance(tx, t) for t in tiers]
        income = tx.scalar(
            """SELECT coalesce(sum(p.amount),0) FROM payments p JOIN orders o ON p.oid=o.id
                            JOIN tiers t ON t.id=o.tier WHERE t.show=?""",
            sid,
        )
        refunded = tx.scalar(
            """SELECT coalesce(sum(i.price),0) FROM items i JOIN orders o ON i.oid=o.id
                              JOIN tiers t ON t.id=o.tier WHERE t.show=? AND i.refunded IS NOT NULL""",
            sid,
        )
        mismatches = tx.rows(
            """SELECT o.id FROM orders o JOIN tiers t ON o.tier=t.id
                              LEFT JOIN payments p ON p.oid=o.id JOIN items i ON i.oid=o.id
                              WHERE t.show=? AND o.state IN ('paid','partial','refunded')
                              GROUP BY o.id HAVING p.amount IS NULL OR sum(i.price)<>p.amount""",
            sid,
        )
        return {
            "tiers": summary,
            "gross_fen": income,
            "refund_fen": refunded,
            "net_fen": income - refunded,
            "payment_errors": mismatches,
            "consistent": not mismatches and all(t["consistent"] for t in summary),
        }


@router.get(
    "/events/{eid}/refunds-due",
    summary="查询待退款明细",
    description="主办方或管理员查看取消演出后仍未退款的作废票。",
)
def outstanding(
    actor: Actor,
    eid: EventId,
):
    with actor.open("admin", "organizer", write=False) as tx:
        require(owned(tx, eid)["state"] == "cancelled", "仅查询已取消演出")
        return tx.rows(
            """SELECT s.id AS show,o.id AS oid,i.id AS item,i.price FROM shows s
                          JOIN tiers t ON t.show=s.id JOIN orders o ON o.tier=t.id
                          JOIN items i ON i.oid=o.id JOIN tickets k ON k.item=i.id
                          WHERE s.event=? AND k.state='void' ORDER BY s.id,o.id,i.id""",
            eid,
        )


@router.get(
    "/plans/{pid}/positions",
    summary="查看候补顺位",
    description="仅创建者能查看各票档的排队位置，1 表示队首。",
)
def positions(
    actor: Actor,
    pid: PlanId,
):
    with actor.open("viewer", write=False) as tx:
        p = tx.one("SELECT owner FROM plans WHERE id=?", pid, missing="找不到该预约")
        allow(p["owner"] == tx.uid)
        return tx.rows(
            """SELECT q.tier,q.joined,
                          (SELECT count(*)+1 FROM queue prior WHERE prior.tier=q.tier
                           AND prior.state='waiting' AND prior.id<q.id) AS position
                          FROM queue q WHERE q.plan=? AND q.state='waiting' ORDER BY q.id""",
            pid,
        )


@router.get(
    "/my/payments",
    summary="查看我的付款记录",
    description="按实际付款人查询交易金额与已退金额。",
)
def receipts(actor: Actor):
    """The actual payer can track refunded amounts without seeing guest details."""
    with actor.open("viewer", write=False) as tx:
        return tx.rows(
            """SELECT p.oid,p.paid,p.reference,p.amount,o.state,
                          sum(CASE WHEN i.refunded IS NULL THEN 0 ELSE i.price END) AS refunded
                          FROM payments p JOIN orders o ON o.id=p.oid JOIN items i ON i.oid=o.id
                          WHERE p.payer=? GROUP BY p.oid ORDER BY p.paid DESC,p.oid DESC""",
            tx.uid,
        )


@router.get(
    "/my/posts",
    summary="查看我的投稿",
    description="包含待审核、已发布、驳回和下架记录。",
)
def my_posts(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows(
            """SELECT id,category,body,show,venue,night,state,media IS NOT NULL AS attached
                          FROM posts WHERE owner=? ORDER BY id DESC""",
            tx.uid,
        )


@router.get(
    "/my/reports",
    summary="查看我的举报",
    description="查看本人提交的举报和管理员处理结果。",
)
def my_reports(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows("SELECT * FROM reports WHERE owner=? ORDER BY id DESC", tx.uid)


@router.get(
    "/my/checkpoints",
    summary="查看检票任务",
    description="列出当前检票员获授权且尚未结束的场次。",
)
def checkpoints(actor: Actor):
    with actor.open("checker", write=False) as tx:
        return tx.rows(
            """SELECT s.id,e.title,s.start,s.finish,v.city,v.name FROM staff f
                          JOIN shows s ON f.show=s.id JOIN events e ON e.id=s.event
                          JOIN venues v ON v.id=s.venue WHERE f.uid=? AND e.state='published'
                          AND s.finish>? ORDER BY s.start""",
            tx.uid,
            tx.now,
        )
