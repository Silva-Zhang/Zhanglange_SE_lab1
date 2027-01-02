"""Local accounts and opaque bearer sessions."""

import hashlib
import hmac
import secrets
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints

from .db import allow, require

router = APIRouter(tags=["账号"])
Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]


class Credentials(BaseModel):
    name: Name = Field(description="用户名，演示登录可用 alice", examples=["alice"])
    password: str = Field(
        min_length=8,
        max_length=128,
        description="8 至 128 位，演示登录请改为终端显示的密码",
        examples=["替换为启动终端显示的密码"],
    )


def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_user(db, data, role):
    salt = secrets.token_bytes(16)
    digest = derive(data.password, salt)
    with db.transaction() as tx:
        # 让唯一索引处理并发注册，只捕获用户名冲突。
        result = tx.run(
            """INSERT INTO users(name,role,salt,digest) VALUES(?,?,?,?)
                         ON CONFLICT(name) DO NOTHING""",
            data.name,
            role,
            salt,
            digest,
        )
        require(result.rowcount, "用户名已存在，请直接登录或更换用户名")
        uid = result.lastrowid
        tx.uid = uid
        tx.log("register", uid, role)
        return {"id": uid, "role": role}


@router.post(
    "/register",
    status_code=201,
    summary="注册新观众",
    description="仅创建普通观众账号。演示用户 alice 已存在，请直接登录。",
)
def register(
    request: Request,
    data: Annotated[
        Credentials,
        Body(
            openapi_examples={
                "new": {
                    "summary": "新建观众账号",
                    "value": {"name": "new-viewer", "password": "请自行设置登录密码"},
                }
            }
        ),
    ],
):
    return create_user(request.app.state.db, data, "viewer")


@router.post(
    "/login",
    summary="登录并获取令牌",
    description="演示用户请填写 alice 和启动终端里的密码。复制返回的 token 到 Authorize，有效期 24 小时。",
)
def login(request: Request, data: Credentials):
    db = request.app.state.db
    with db.transaction(False) as tx:
        user = tx.run("SELECT * FROM users WHERE name=?", data.name).fetchone()
    require(
        user
        and hmac.compare_digest(derive(data.password, user["salt"]), user["digest"]),
        "用户名或密码错误",
        401,
    )
    token = secrets.token_urlsafe(32)
    with db.transaction() as tx:
        tx.run("DELETE FROM tokens WHERE expires<=?", tx.now)
        tx.insert(
            "tokens", digest=fingerprint(token), uid=user["id"], expires=tx.now + 86400
        )
    return {"token": token, "id": user["id"], "role": user["role"]}


class Session:
    def __init__(
        self,
        request: Request,
        auth: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())],
    ):
        self.db = request.app.state.db
        self.request = request
        self.digest = fingerprint(auth.credentials)

    @contextmanager
    def open(self, *roles, write=True):
        with self.db.transaction(write) as tx:
            actor = tx.run(
                """SELECT u.id,u.role FROM tokens t JOIN users u ON u.id=t.uid
                            WHERE t.digest=? AND t.expires>?""",
                self.digest,
                tx.now,
            ).fetchone()
            require(actor, "登录已失效", 401)
            # 登录令牌只确定身份和角色。订单归属、检票场次等由业务层逐项校验。
            tx.uid, tx.role = actor
            self.request.state.uid = tx.uid
            allow(not roles or tx.role in roles)
            yield tx


Actor = Annotated[Session, Depends(Session)]


@router.post(
    "/logout", summary="退出登录", description="注销当前令牌，其他设备的登录不受影响。"
)
def logout(actor: Actor):
    with actor.open() as tx:
        tx.run("DELETE FROM tokens WHERE digest=?", actor.digest)
    return {"logged_out": True}


@router.post(
    "/attendees",
    status_code=201,
    summary="添加观演人",
    description="为本人保存一位观演人，返回的 id 用于预约。",
)
def add_attendee(
    actor: Actor,
    name: Annotated[Name, Query(description="观演人姓名", examples=["小安"])],
):
    with actor.open("viewer") as tx:
        return {"id": tx.insert("attendees", owner=tx.uid, name=name)}


@router.get(
    "/attendees", summary="查看观演人", description="仅列出本人添加的观演人及编号。"
)
def attendees(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows("SELECT id,name FROM attendees WHERE owner=?", tx.uid)
