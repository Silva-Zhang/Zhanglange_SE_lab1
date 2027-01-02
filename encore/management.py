"""Restricted operational views and CSV export."""

import csv
from io import StringIO
from typing import Annotated

from fastapi import APIRouter, Query, Response

from .accounts import Actor
from .events import managed
from .parameters import MAX_ID, ShowId

router = APIRouter(tags=["统计与审计"])


@router.get(
    "/shows/{sid}/stats",
    summary="查看场次统计",
    description="主办方或管理员分票档查看预约人数、库存、候补组数和入场人数。",
)
def stats(
    actor: Actor,
    sid: ShowId,
):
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


@router.get(
    "/shows/{sid}/roster.csv",
    summary="导出持票名单",
    description="主办方或管理员下载 CSV 文件，不包含检票码。",
)
def roster(
    actor: Actor,
    sid: ShowId,
):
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


@router.get(
    "/audit",
    summary="查询操作日志",
    description="管理员按操作类型和用户筛选，每页最多 200 条。",
)
def audit(
    actor: Actor,
    action: Annotated[
        str | None,
        Query(description="操作类型，如 pay、refund 或 check", examples=["pay"]),
    ] = None,
    uid: Annotated[
        int | None, Query(description="用户编号", gt=0, le=MAX_ID, examples=[2])
    ] = None,
    after: Annotated[
        int,
        Query(
            description="上一页最后一条日志的编号，首次查询填 0",
            examples=[0],
            ge=0,
            le=MAX_ID,
        ),
    ] = 0,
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


@router.get(
    "/my/history",
    summary="查看个人操作历史",
    description="查询与本人有关的操作及系统处理结果。",
)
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
