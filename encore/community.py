"""Venue tips and local media. All submissions require human review."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints

from .accounts import Actor, Name
from .db import allow, require
from .parameters import MAX_ID, BodyId, PostId, ReportId

router = APIRouter(tags=["观演社区"])
Category = Literal[
    "food", "hotel", "hospital", "entertainment", "photo", "video", "tip"
]


class Post(BaseModel):
    show: BodyId = Field(description="投稿关联的场次编号", examples=[1])
    category: Category = Field(
        description="投稿类别，图片用 photo，视频用 video", examples=["food"]
    )
    body: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ] = Field(description="投稿正文", examples=["剧场东门有餐厅"])
    night: Literal["day", "night", "24h"] = Field(
        default="day", description="日间、夜间或全天营业", examples=["night"]
    )


@router.post(
    "/posts",
    status_code=201,
    summary="提交社区投稿",
    description="所有投稿均由管理员人工审核。视频仅限演出结束后提交，媒体文件另行上传。",
)
def submit(actor: Actor, data: Post):
    with actor.open("viewer") as tx:
        show = tx.one(
            """SELECT s.* FROM shows s JOIN events e ON e.id=s.event
                       WHERE s.id=? AND e.state='published'""",
            data.show,
            missing="该场次不存在或演出尚未发布",
        )
        if data.category == "video":
            require(show["finish"] <= tx.now, "演出结束后才能投稿视频")
        pid = tx.insert(
            "posts",
            owner=tx.uid,
            venue=show["venue"],
            **data.model_dump(),
        )
        tx.log("submit_post", pid)
        return {"id": pid, "state": "pending"}


@router.put(
    "/posts/{pid}/media",
    openapi_extra={
        "requestBody": {
            "required": True,
            "description": "选择一个文件，按原始字节上传",
            "content": {
                mime: {"schema": {"type": "string", "format": "binary"}}
                for mime in ("image/jpeg", "video/mp4")
            },
        }
    },
    summary="上传图片或视频",
    description="作者上传 JPEG 或 MP4 原始文件，最大 16 MiB，审核后不可替换。",
)
async def upload(
    actor: Actor,
    pid: PostId,
    request: Request,
):
    with actor.open("viewer", write=False) as tx:
        post = tx.one(
            "SELECT owner,category,state FROM posts WHERE id=?",
            pid,
            missing="找不到该投稿",
        )
        allow(post["owner"] == tx.uid)
        require(
            post["category"] in ("photo", "video") and post["state"] == "pending",
            "只能给待审核的图片或视频投稿上传文件",
        )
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
            ).rowcount,
            "投稿状态已变化，请刷新后再试",
        )
        tx.log("upload", pid)
    return {"size": len(data)}


@router.get(
    "/posts/{pid}/media",
    summary="查看投稿媒体",
    description="未公开文件只允许投稿者及管理员查看。",
)
def media(
    actor: Actor,
    pid: PostId,
):
    with actor.open(write=False) as tx:
        post = tx.one(
            "SELECT * FROM posts WHERE id=? AND media IS NOT NULL",
            pid,
            missing="投稿不存在或尚未上传媒体",
        )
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


@router.get(
    "/posts",
    summary="浏览已审核的投稿",
    description="按场馆、类别和营业时段筛选公开内容。",
)
def browse(
    actor: Actor,
    venue: Annotated[
        int | None, Query(description="场馆编号", gt=0, le=MAX_ID, examples=[1])
    ] = None,
    category: Annotated[
        Category | None,
        Query(description="投稿类别，如 food 餐饮、photo 视角图", examples=["food"]),
    ] = None,
    night: Annotated[
        Literal["night", "24h"] | None,
        Query(description="night 包含夜间及全天营业，24h 只查全天", examples=["night"]),
    ] = None,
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


@router.get(
    "/moderation",
    summary="查看人工审核队列",
    description="管理员查看待审核投稿和未处理举报。",
)
def pending(actor: Actor):
    with actor.open("admin", write=False) as tx:
        return {
            "posts": tx.rows("""SELECT id,owner,body,category,media IS NOT NULL AS attached
                                  FROM posts WHERE state='pending'"""),
            "reports": tx.rows("SELECT * FROM reports WHERE state='pending'"),
        }


@router.post(
    "/posts/{pid}/review",
    summary="人工审核投稿",
    description="管理员批准后才公开。图片和视频必须先上传文件。",
)
def moderate(
    actor: Actor,
    pid: PostId,
    approve: Annotated[
        bool, Query(description="true 表示通过，false 表示驳回", examples=[True])
    ],
):
    with actor.open("admin") as tx:
        post = tx.one(
            "SELECT category,state,media IS NOT NULL AS attached FROM posts WHERE id=?",
            pid,
        )
        require(post["state"] == "pending", "该投稿已经审核，请刷新待审列表")
        if approve and post["category"] in ("photo", "video"):
            require(post["attached"], "请先上传媒体文件")
        state = "published" if approve else "rejected"
        tx.run("UPDATE posts SET state=? WHERE id=?", state, pid)
        tx.log("moderate", pid, state)
        return {"state": state}


@router.post(
    "/posts/{pid}/report",
    summary="举报公开投稿",
    description="填写具体原因，交由管理员人工复核。",
)
def report(
    actor: Actor,
    pid: PostId,
    reason: Annotated[Name, Query(description="举报原因", examples=["地点信息错误"])],
):
    with actor.open("viewer") as tx:
        require(
            tx.scalar(
                "SELECT count(*) FROM posts WHERE state='published' AND id=?", pid
            ),
            "只能举报已公开的投稿",
            404,
        )
        return {"id": tx.insert("reports", post=pid, owner=tx.uid, reason=reason)}


@router.post(
    "/reports/{rid}/resolve",
    summary="处理举报",
    description="管理员决定下架投稿或驳回举报。",
)
def resolve(
    actor: Actor,
    rid: ReportId,
    remove: Annotated[
        bool, Query(description="true 下架投稿，false 驳回举报", examples=[True])
    ],
):
    with actor.open("admin") as tx:
        row = tx.one("SELECT * FROM reports WHERE id=?", rid, missing="找不到该举报")
        require(row["state"] == "pending", "该举报已经处理")
        if remove:
            tx.run("UPDATE posts SET state='removed' WHERE id=?", row["post"])
        state = "upheld" if remove else "dismissed"
        tx.run("UPDATE reports SET state=? WHERE id=?", state, rid)
        tx.log("resolve", rid, state)
        return {"state": state}
