"""Venue tips and local media. All submissions require human review."""

from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from .accounts import Actor, Name
from .db import allow, require

router = APIRouter(tags=["观演社区"])
Category = Literal[
    "food", "hotel", "hospital", "entertainment", "photo", "video", "tip"
]


class Post(BaseModel):
    show: int
    category: Category
    body: str = Field(min_length=1, max_length=2000)
    night: Literal["day", "night", "24h"] = "day"


def screen(body):
    if any(word in body.lower() for word in ("http://", "https://", "加微信", "代抢")):
        return "flagged"
    return "unchecked"


@router.post("/posts", status_code=201)
def submit(actor: Actor, data: Post):
    with actor.open("viewer") as tx:
        show = tx.one(
            """SELECT s.* FROM shows s JOIN events e ON e.id=s.event
                       WHERE s.id=? AND e.state='published'""",
            data.show,
        )
        if data.category == "video":
            require(show["finish"] <= tx.now, "演出结束后才能投稿视频")
        pid = tx.insert(
            "posts",
            owner=tx.uid,
            venue=show["venue"],
            screening=screen(data.body),
            **data.model_dump(),
        )
        tx.log("submit_post", pid)
        return {"id": pid, "state": "pending"}


@router.put("/posts/{pid}/media")
async def upload(actor: Actor, pid: int, request: Request):
    with actor.open("viewer", write=False) as tx:
        post = tx.one("SELECT * FROM posts WHERE id=?", pid)
        allow(post["owner"] == tx.uid)
        require(post["category"] in ("photo", "video") and post["state"] == "pending")
    data = bytearray()
    async for part in request.stream():
        require(len(data) + len(part) <= 16 * 1024 * 1024, "文件超过 16 MiB", 413)
        data.extend(part)
    if post["category"] == "photo":
        require(data.startswith(b"\xff\xd8\xff"), "仅支持 JPEG", 415)
    else:
        require(data[4:8] == b"ftyp", "仅支持 MP4", 415)
    with actor.open("viewer") as tx:
        require(
            tx.run(
                "UPDATE posts SET media=? WHERE id=? AND owner=? AND state='pending'",
                bytes(data),
                pid,
                tx.uid,
            ).rowcount
        )
        tx.log("upload", pid)
    return {"size": len(data)}


@router.get("/posts/{pid}/media")
def media(actor: Actor, pid: int):
    with actor.open(write=False) as tx:
        post = tx.one("SELECT * FROM posts WHERE id=? AND media IS NOT NULL", pid)
        allow(
            post["state"] == "published"
            or tx.role == "admin"
            or tx.uid == post["owner"]
        )
        mime = "image/jpeg" if post["category"] == "photo" else "video/mp4"
        return Response(
            post["media"],
            media_type=mime,
            headers={"X-Content-Type-Options": "nosniff"},
        )


@router.get("/posts")
def browse(
    actor: Actor,
    venue: int | None = None,
    category: Category | None = None,
    night: Literal["night", "24h"] | None = None,
):
    with actor.open(write=False) as tx:
        return tx.rows(
            """SELECT id,venue,show,category,body,night FROM posts WHERE state='published'
                          AND (? IS NULL OR venue=?) AND (? IS NULL OR category=?)
                          AND (? IS NULL OR night=? OR night='24h') ORDER BY id DESC""",
            venue,
            venue,
            category,
            category,
            night,
            night,
        )


@router.get("/moderation")
def pending(actor: Actor):
    with actor.open("admin", write=False) as tx:
        return {
            "posts": tx.rows("""SELECT id,owner,body,category,screening,media IS NOT NULL AS attached
                                  FROM posts WHERE state='pending'"""),
            "reports": tx.rows("SELECT * FROM reports WHERE state='pending'"),
        }


@router.post("/posts/{pid}/review")
def moderate(actor: Actor, pid: int, approve: bool):
    with actor.open("admin") as tx:
        post = tx.one(
            "SELECT category,state,media IS NOT NULL AS attached FROM posts WHERE id=?",
            pid,
        )
        require(post["state"] == "pending")
        if approve and post["category"] in ("photo", "video"):
            require(post["attached"], "请先上传媒体文件")
        state = "published" if approve else "rejected"
        tx.run("UPDATE posts SET state=? WHERE id=?", state, pid)
        tx.log("moderate", pid, state)
        return {"state": state}


@router.post("/posts/{pid}/report")
def report(actor: Actor, pid: int, reason: Name):
    with actor.open("viewer") as tx:
        require(
            tx.scalar(
                "SELECT count(*) FROM posts WHERE state='published' AND id=?", pid
            )
        )
        return {"id": tx.insert("reports", post=pid, owner=tx.uid, reason=reason)}


@router.post("/reports/{rid}/resolve")
def resolve(actor: Actor, rid: int, remove: bool):
    with actor.open("admin") as tx:
        row = tx.one("SELECT * FROM reports WHERE id=?", rid)
        require(row["state"] == "pending")
        if remove:
            tx.run("UPDATE posts SET state='removed' WHERE id=?", row["post"])
        state = "upheld" if remove else "dismissed"
        tx.run("UPDATE reports SET state=? WHERE id=?", state, rid)
        tx.log("resolve", rid, state)
        return {"state": state}
