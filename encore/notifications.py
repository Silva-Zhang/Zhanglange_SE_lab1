"""Scheduling and local inbox. The transport can be replaced in tests."""

from fastapi import APIRouter

from .accounts import Actor

router = APIRouter(tags=["通知"])


def schedule(tx, plan, kind, due, oid=None, ticket=None):
    uid = tx.scalar("SELECT owner FROM plans WHERE id=?", plan)
    tx.insert(
        "messages", uid=uid, plan=plan, kind=kind, due=due, oid=oid, ticket=ticket
    )


def stop(tx, plan):
    tx.run(
        """UPDATE messages SET state='revoked' WHERE plan=? AND kind IN ('alarm','offer','sms')
              AND state IN ('scheduled','delivered')""",
        plan,
    )


def reminders(tx, plan, ticket, start):
    for days in (7, 3):
        due = start - days * 86400
        if due > tx.now:
            schedule(tx, plan, "sms", due, ticket=ticket)


def reschedule(tx, show, sale, start):
    tx.run(
        """UPDATE messages SET state='revoked' WHERE state='scheduled'
              AND kind IN ('alarm','sms') AND plan IN (SELECT id FROM plans WHERE show=?)""",
        show,
    )
    for row in tx.rows(
        "SELECT id,minutes FROM plans WHERE show=? AND state='open' AND minutes IS NOT NULL",
        show,
    ):
        if sale > tx.now:
            schedule(tx, row["id"], "alarm", max(tx.now, sale - 60 * row["minutes"]))
    for row in tx.rows(
        """SELECT t.id,o.plan FROM tickets t JOIN items i ON i.id=t.item
                          JOIN orders o ON o.id=i.oid WHERE t.show=? AND t.state='valid'""",
        show,
    ):
        reminders(tx, row["plan"], row["id"], start)


def dispatch(tx, send):
    for msg in tx.rows(
        "SELECT * FROM messages WHERE state='scheduled' AND due<=? ORDER BY due,id",
        tx.now,
    ):
        try:
            sent = send(msg)
        except OSError:
            sent = False
        if sent:
            tx.run(
                "UPDATE messages SET state='delivered',attempts=attempts+1 WHERE id=?",
                msg["id"],
            )
        else:
            delay = min(3600, 60 * 2 ** min(msg["attempts"], 6))
            tx.run(
                "UPDATE messages SET due=?, attempts=attempts+1 WHERE id=?",
                tx.now + delay,
                msg["id"],
            )


@router.get(
    "/messages",
    summary="查看我的通知",
    description="包含计划中和已送达的提醒，不返回已经撤销的消息。",
)
def inbox(actor: Actor):
    with actor.open(write=False) as tx:
        return tx.rows(
            "SELECT * FROM messages WHERE uid=? AND state!='revoked' ORDER BY id DESC",
            tx.uid,
        )
