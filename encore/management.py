"""Restricted operational views and CSV export."""

import csv
from io import StringIO

from fastapi import APIRouter, Response

from .accounts import Actor
from .events import managed

router = APIRouter(tags=["统计与审计"])


@router.get("/shows/{sid}/stats")
def stats(actor: Actor, sid: int):
    with actor.open("organizer", "admin", write=False) as tx:
        managed(tx, sid)
        return tx.rows(
            """SELECT t.*,capacity-available AS occupied,
            (SELECT count(*) FROM preferences f JOIN guests g ON g.plan=f.plan
             JOIN plans p ON p.id=f.plan WHERE f.tier=t.id AND p.state='open') AS planned_people,
            (SELECT count(*) FROM queue q WHERE q.tier=t.id AND q.state='waiting') AS waiting_groups,
            (SELECT count(*) FROM orders o JOIN items i ON i.oid=o.id JOIN tickets k ON k.item=i.id
             WHERE o.tier=t.id AND k.state='used') AS admitted
            FROM tiers t WHERE t.show=?""",
            sid,
        )


@router.get("/shows/{sid}/roster.csv")
def roster(actor: Actor, sid: int):
    with actor.open("organizer", "admin", write=False) as tx:
        managed(tx, sid)
        rows = tx.rows(
            """SELECT o.tier,i.attendee,a.name,t.state,t.number FROM tickets t
                        JOIN items i ON t.item=i.id JOIN attendees a ON a.id=i.attendee
                        JOIN orders o ON o.id=i.oid WHERE t.show=? AND t.state IN ('used','valid','absent')
                        ORDER BY o.tier,t.number""",
            sid,
        )
    result = StringIO()
    writer = csv.writer(result)
    writer.writerow(["票档编号", "观演人编号", "姓名", "状态", "入场序号"])
    for row in rows:
        name = row["name"]
        if name.startswith(("=", "+", "-", "@")):
            name = "'" + name
        writer.writerow(
            [row["tier"], row["attendee"], name, row["state"], row["number"]]
        )
    return Response(
        result.getvalue().encode("utf-8-sig"),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="show-{sid}.csv"'},
    )


@router.get("/audit")
def audit(
    actor: Actor, action: str | None = None, uid: int | None = None, after: int = 0
):
    with actor.open("admin", write=False) as tx:
        return tx.rows(
            """SELECT * FROM audit WHERE id>? AND (? IS NULL OR action=?)
                          AND (? IS NULL OR uid=?) ORDER BY id LIMIT 200""",
            after,
            action,
            action,
            uid,
            uid,
        )


@router.get("/my/history")
def my_history(actor: Actor):
    with actor.open(write=False) as tx:
        return tx.rows(
            """SELECT DISTINCT a.* FROM audit a WHERE a.uid=? OR
            (a.action IN ('timeout','cancel_by_event','allocate','pay') AND a.target IN
              (SELECT o.id FROM orders o JOIN plans p ON p.id=o.plan WHERE p.owner=?)) OR
            (a.action IN ('absent','check') AND a.target IN
              (SELECT t.id FROM tickets t JOIN items i ON t.item=i.id
               JOIN attendees g ON g.id=i.attendee WHERE g.owner=?)) ORDER BY a.id DESC""",
            tx.uid,
            tx.uid,
            tx.uid,
        )
