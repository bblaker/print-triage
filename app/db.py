"""SQLite persistence. One short-lived connection per operation."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    material TEXT NOT NULL DEFAULT '',
    printer TEXT NOT NULL DEFAULT '',
    symptom TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    resolution TEXT NOT NULL DEFAULT '',
    context_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Claude API conversation history, append-only (replayed verbatim each turn).
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY,
    case_id INTEGER REFERENCES cases(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    fmt TEXT NOT NULL,
    kind TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    raw BLOB NOT NULL,
    settings TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT NOT NULL,
    reason TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'suggested',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cameras (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init() -> None:
    config.ensure_dirs()
    with connect() as conn:
        conn.executescript(SCHEMA)


def rows(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def row(sql: str, params: tuple = ()) -> dict[str, Any] | None:
    found = rows(sql, params)
    return found[0] if found else None


def execute(sql: str, params: tuple = ()) -> int:
    with connect() as conn:
        cur = conn.execute(sql, params)
        return cur.lastrowid or cur.rowcount


# --- cases -----------------------------------------------------------------

CASE_FIELDS = ("title", "material", "printer", "symptom", "status", "resolution")


def create_case(title: str, material: str = "", printer: str = "", symptom: str = "") -> int:
    ts = now()
    return execute(
        "INSERT INTO cases (title, material, printer, symptom, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (title, material, printer, symptom, ts, ts),
    )


def get_case(case_id: int) -> dict | None:
    return row("SELECT * FROM cases WHERE id = ?", (case_id,))


def update_case(case_id: int, **fields: Any) -> None:
    fields = {k: v for k, v in fields.items() if k in CASE_FIELDS + ("context_hash",) and v is not None}
    if not fields:
        return
    assignments = ", ".join(f"{k} = ?" for k in fields)
    execute(
        f"UPDATE cases SET {assignments}, updated_at = ? WHERE id = ?",
        (*fields.values(), now(), case_id),
    )


def touch_case(case_id: int) -> None:
    execute("UPDATE cases SET updated_at = ? WHERE id = ?", (now(), case_id))


# --- messages --------------------------------------------------------------


def append_messages(case_id: int, entries: list[tuple[str, Any]]) -> None:
    """Append (role, content) entries atomically."""
    ts = now()
    with connect() as conn:
        conn.executemany(
            "INSERT INTO messages (case_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            [(case_id, role, json.dumps(content), ts) for role, content in entries],
        )
        conn.execute("UPDATE cases SET updated_at = ? WHERE id = ?", (ts, case_id))


def get_messages(case_id: int) -> list[dict]:
    out = rows("SELECT * FROM messages WHERE case_id = ? ORDER BY id", (case_id,))
    for r in out:
        r["content"] = json.loads(r["content"])
    return out


# --- profiles --------------------------------------------------------------


def get_profile(profile_id: int) -> dict | None:
    p = row("SELECT * FROM profiles WHERE id = ?", (profile_id,))
    if p:
        p["settings"] = json.loads(p["settings"])
    return p


def list_profiles(case_id: int) -> list[dict]:
    out = rows("SELECT * FROM profiles WHERE case_id = ? ORDER BY id", (case_id,))
    for p in out:
        p["settings"] = json.loads(p["settings"])
    return out


def accepted_changes(profile_id: int) -> list[dict]:
    return rows(
        "SELECT * FROM changes WHERE profile_id = ? AND status = 'accepted' ORDER BY id",
        (profile_id,),
    )
