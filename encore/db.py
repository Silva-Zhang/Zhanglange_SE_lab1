"""SQLite unit of work. Each transaction owns its connection."""

import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import HTTPException


def require(condition, detail="当前状态不允许该操作", status=409):
    if not condition:
        raise HTTPException(status, detail)


def allow(condition):
    require(condition, "无权操作此资源", 403)


class Tx:
    """One consistent timestamp and actor per business operation."""

    def __init__(self, connection, now):
        self.conn = connection
        self.now = now
        self.uid = None
        self.role = None

    def run(self, sql, *args):
        return self.conn.execute(sql, args)

    def rows(self, sql, *args):
        return [dict(row) for row in self.run(sql, *args)]

    def one(self, sql, *args):
        row = self.run(sql, *args).fetchone()
        require(row is not None, "记录不存在", 404)
        return dict(row)

    def scalar(self, sql, *args):
        return self.run(sql, *args).fetchone()[0]

    def insert(self, table, **values):
        # Table and column names come only from application code.
        names = ",".join(values)
        marks = ",".join("?" for _ in values)
        return self.run(
            f"INSERT INTO {table} ({names}) VALUES ({marks})", *values.values()
        ).lastrowid

    def log(self, action, target, result="ok"):
        self.insert(
            "audit",
            uid=self.uid,
            stamp=self.now,
            action=action,
            target=target,
            result=result,
        )


class Database:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                Path(__file__).with_name("schema.sql").read_text(encoding="utf8")
            )

    @contextmanager
    def transaction(self, write=True):
        with closing(sqlite3.connect(self.path, timeout=20)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield Tx(conn, int(self.clock()))
            except sqlite3.IntegrityError as exc:
                raise HTTPException(409, "记录重复或违反数据约束") from exc
