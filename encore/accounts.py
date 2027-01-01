"""Local accounts and opaque bearer sessions."""

import hashlib
import hmac
import secrets
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, StringConstraints

from .db import allow, require

router = APIRouter(tags=["账号"])
Name = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]


class Credentials(BaseModel):
    name: Name
    password: str = Field(min_length=8, max_length=128)


def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_user(db, data, role):
    salt = secrets.token_bytes(16)
    digest = derive(data.password, salt)
    with db.transaction() as tx:
        uid = tx.insert("users", name=data.name, role=role, salt=salt, digest=digest)
        tx.uid = uid
        tx.log("register", uid, role)
        return {"id": uid, "role": role}


@router.post("/register", status_code=201)
def register(request: Request, data: Credentials):
    return create_user(request.app.state.db, data, "viewer")


@router.post("/login")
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
            tx.uid, tx.role = actor
            self.request.state.uid = tx.uid
            allow(not roles or tx.role in roles)
            yield tx


Actor = Annotated[Session, Depends(Session)]


@router.post("/logout")
def logout(actor: Actor):
    with actor.open() as tx:
        tx.run("DELETE FROM tokens WHERE digest=?", actor.digest)
    return {"logged_out": True}


@router.post("/attendees", status_code=201)
def add_attendee(actor: Actor, name: Name):
    with actor.open("viewer") as tx:
        return {"id": tx.insert("attendees", owner=tx.uid, name=name)}


@router.get("/attendees")
def attendees(actor: Actor):
    with actor.open("viewer", write=False) as tx:
        return tx.rows("SELECT id,name FROM attendees WHERE owner=?", tx.uid)
