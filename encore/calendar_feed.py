"""Export user-owned reservations and tickets as an iCalendar snapshot."""

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Response

from .accounts import Actor

router = APIRouter(tags=["通知"])


def utc_stamp(seconds):
    # 避免系统时间戳转换函数在不同平台的年份上限不一致。
    stamp = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=seconds)
    return stamp.strftime("%Y%m%dT%H%M%SZ")


def escape(value):
    # Treat every title as text, even when it contains a line break.
    return (
        value.replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def fold(line):
    """Fold at 75 octets without splitting a UTF-8 code point."""
    chunk = []
    size = 0
    for char in line:
        width = len(char.encode("utf8"))
        if size + width > 75:
            yield "".join(chunk)
            chunk = [" "]
            size = 1
        chunk.append(char)
        size += width
    yield "".join(chunk)


def entry(row, now):
    presale = row["state"] == "open"
    start = row["sale"] if presale else row["start"]
    finish = min(start + 60, 253402300799) if presale else row["finish"]
    kind = "sale" if presale else "show"
    summary = ("开售提醒 · " if presale else "观演 · ") + row["title"]
    yield "BEGIN:VEVENT"
    yield f"UID:{kind}-{row['owner']}-{row['id']}@encore.local"
    yield "DTSTAMP:" + utc_stamp(now)
    yield "DTSTART:" + utc_stamp(start)
    yield "DTEND:" + utc_stamp(finish)
    yield "SUMMARY:" + escape(summary)
    yield "LOCATION:" + escape(row["city"] + " " + row["venue"])
    if presale and row["minutes"] is not None:
        yield "BEGIN:VALARM"
        yield "ACTION:DISPLAY"
        yield "DESCRIPTION:" + escape(summary)
        yield f"TRIGGER:-PT{row['minutes']}M"
        yield "END:VALARM"
    yield "END:VEVENT"


def calendar(rows, now):
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Encore//Ticket Calendar//ZH",
        "CALSCALE:GREGORIAN",
    ]
    for row in rows:
        lines.extend(entry(row, now))
    lines.append("END:VCALENDAR")
    return "".join(part + "\r\n" for line in lines for part in fold(line))


@router.get(
    "/my/calendar.ics",
    response_class=Response,
    summary="导出个人日历",
    description="下载开售提醒和已付款演出的日历快照。改期后需要重新导入。",
)
def download(actor: Actor):
    """Download future sales and paid shows without guest identities or admission codes."""
    with actor.open("viewer", write=False) as tx:
        rows = tx.rows(
            """SELECT p.id,p.owner,p.state,p.minutes,s.sale,s.start,s.finish,
                        e.title,v.city,v.name AS venue
                        FROM plans p JOIN shows s ON p.show=s.id
                        JOIN events e ON s.event=e.id JOIN venues v ON v.id=s.venue
                        WHERE p.owner=? AND e.state='published' AND
                        ((p.state='open' AND s.sale>?) OR (p.state='paid' AND s.start>?))
                        ORDER BY s.start,p.id""",
            tx.uid,
            tx.now,
            tx.now,
        )
        content = calendar(rows, tx.now)
    return Response(
        content,
        media_type="text/calendar",
        headers={
            "Content-Disposition": 'attachment; filename="encore.ics"',
            "Cache-Control": "private, no-store",
        },
    )
