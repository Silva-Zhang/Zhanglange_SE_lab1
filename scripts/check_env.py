"""Local-only integration probe. All rows live in a temporary directory."""

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel, Field


class Price(BaseModel):
    """Course price unit: one fen."""

    value: int = Field(strict=True, ge=0, le=1_000_000)


def make_probe(path: Path) -> FastAPI:
    """Use a disposable database, never the real ticket inventory."""
    app = FastAPI(title="Encore · 环境自检")
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY, price INTEGER NOT NULL)"
        )

    @app.get("/health")
    def health():
        with closing(sqlite3.connect(path)) as db:
            count = db.execute("SELECT count(*) FROM probe").fetchone()[0]
        return {"ready": True, "sqlite": sqlite3.sqlite_version, "rows": count}

    @app.post("/probe", status_code=201)
    def save_price(price: Price):
        with closing(sqlite3.connect(path)) as db, db:
            key = db.execute(
                "INSERT INTO probe(price) VALUES (?)", (price.value,)
            ).lastrowid
        with closing(sqlite3.connect(path)) as db:
            saved = db.execute(
                "SELECT price FROM probe WHERE id = ?", (key,)
            ).fetchone()[0]
        return {"id": key, "value": saved}

    return app


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        uvicorn.run(make_probe(Path(tmp) / "probe.db"), host="127.0.0.1", port=8080)
