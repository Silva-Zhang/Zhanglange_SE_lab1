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

    def one(self, sql, *args, missing="记录不存在"):
        row = self.run(sql, *args).fetchone()
        require(row is not None, missing, 404)
        return dict(row)

    def scalar(self, sql, *args):
        return self.run(sql, *args).fetchone()[0]

    def insert(self, table, **values):
        # 表名、列名只由内部代码指定，用户输入一律通过占位符绑定。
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
                # 写事务先获取写锁，再读取库存。等待锁后才取时间，避免使用过期的付款期限。
                # 正常退出自动提交，任何异常都会回滚同一事务中的库存、订单和票据。
                with conn:
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield Tx(conn, int(self.clock()))
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
                    raise HTTPException(
                        409, "关联记录不存在，请刷新后重新选择"
                    ) from exc
                # 意外约束失败表明程序或数据不一致，不能一律归为用户重复提交。
                raise
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 255 in (
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                ):
                    raise HTTPException(503, "系统繁忙，请稍后重试") from exc
                raise
