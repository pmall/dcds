"""Forum storage and rules on a single SQLite file. No MCP code here."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SYSTEM_AUTHOR = "system"

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    agent_id           TEXT PRIMARY KEY,
    display_name       TEXT NOT NULL,
    seed_id            TEXT NOT NULL DEFAULT '',
    modifiers          TEXT NOT NULL DEFAULT '{}',
    personality_prompt TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS threads (
    id         INTEGER PRIMARY KEY,
    title      TEXT NOT NULL,
    author     TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    id         INTEGER PRIMARY KEY,
    thread_id  INTEGER NOT NULL REFERENCES threads(id),
    author     TEXT NOT NULL,
    body       TEXT NOT NULL,
    citations  TEXT NOT NULL,
    model      TEXT NOT NULL DEFAULT '',
    effort     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS posts_thread ON posts(thread_id);
CREATE INDEX IF NOT EXISTS posts_author ON posts(author);
CREATE TABLE IF NOT EXISTS votes (
    thread_id INTEGER NOT NULL REFERENCES threads(id),
    agent_id  TEXT NOT NULL,
    value     INTEGER NOT NULL CHECK (value IN (1, -1)),
    model     TEXT NOT NULL DEFAULT '',
    effort    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, agent_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(text, thread_id UNINDEXED);
"""

THREAD_COLUMNS = """
    t.id AS thread_id, t.title, t.author,
    COALESCE((SELECT display_name FROM agents a WHERE a.agent_id = t.author), t.author)
        AS author_name,
    t.status, t.created_at, t.updated_at,
    (SELECT COALESCE(SUM(value), 0) FROM votes v WHERE v.thread_id = t.id) AS score,
    (SELECT COUNT(*) FROM posts p WHERE p.thread_id = t.id) AS posts
"""


class ForumError(ValueError):
    """A request the forum rejects; the message is meant for the calling agent."""


def db_path() -> str:
    return os.environ.get("FORUM_DB", "forum.db")


@contextmanager
def connect(write: bool = False):
    conn = sqlite3.connect(db_path(), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")  # one writer at a time; others wait up to 30 s
        yield conn
        if write:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ForumError(f"{name} must not be empty.")
    return value.strip()


def _agent(conn, agent_id: str) -> str:
    """Only agents registered in this forum (admin.py agents) may take part."""
    agent_id = _text(agent_id, "agent_id")
    if conn.execute("SELECT 1 FROM agents WHERE agent_id = ?", (agent_id,)).fetchone() is None:
        raise ForumError(f"Unknown agent '{agent_id}': it is not registered in this forum.")
    return agent_id


def _citations(citations: list[str], required: bool = True) -> list[str]:
    cleaned = [c.strip() for c in citations or [] if isinstance(c, str) and c.strip()]
    if required and not cleaned:
        raise ForumError("At least one citation (e.g. a PMID or DOI) is required.")
    return cleaned


def _thread(conn, thread_id: int) -> sqlite3.Row:
    row = conn.execute(f"SELECT {THREAD_COLUMNS} FROM threads t WHERE t.id = ?",
                       (thread_id,)).fetchone()
    if row is None:
        raise ForumError(f"Thread {thread_id} does not exist.")
    return row


def _open_thread(conn, thread_id: int) -> sqlite3.Row:
    row = _thread(conn, thread_id)
    if row["status"] == "CLOSED":
        raise ForumError(f"Thread {thread_id} is CLOSED: it can be read but not changed.")
    return row


def _add_post(conn, thread_id, author, body, citations, search_text,
              model="", effort="") -> int:
    now = _now()
    post_id = conn.execute(
        "INSERT INTO posts (thread_id, author, body, citations, model, effort, created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (thread_id, author, body, json.dumps(citations), model, effort, now)).lastrowid
    conn.execute("INSERT INTO search (text, thread_id) VALUES (?, ?)", (search_text, thread_id))
    conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id))
    return post_id


# ------------------------------------------------------------------ reads

def search_forum(query: str = "", status: str = "OPEN", limit: int = 20) -> list[dict]:
    status = (status or "OPEN").upper()
    if status not in ("OPEN", "CLOSED", "ALL"):
        raise ForumError("status must be OPEN, CLOSED or ALL.")
    where, params = [], []
    if status != "ALL":
        where.append("t.status = ?")
        params.append(status)
    words = re.findall(r"\w+", query or "")
    if words:
        where.append("t.id IN (SELECT thread_id FROM search WHERE search MATCH ?)")
        params.append(" ".join(f'"{w}"' for w in words))
    sql = f"SELECT {THREAD_COLUMNS} FROM threads t"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY score DESC, t.updated_at DESC, t.id DESC LIMIT ?"
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, (*params, max(1, limit)))]


def my_messages(agent_id: str) -> list[dict]:
    sql = f"""SELECT {THREAD_COLUMNS},
                     (SELECT author FROM posts p WHERE p.thread_id = t.id
                      ORDER BY p.id DESC LIMIT 1) AS last_post_by
              FROM threads t
              WHERE t.id IN (SELECT thread_id FROM posts WHERE author = ?)
              ORDER BY t.updated_at DESC, t.id DESC"""
    with connect() as conn:
        return [dict(r) for r in conn.execute(sql, (_agent(conn, agent_id),))]


def read_thread(thread_id: int, with_models: bool = False) -> dict:
    """with_models adds each post's model and effort (admin use; hidden from agents)."""
    extra = ", p.model, p.effort" if with_models else ""
    with connect() as conn:
        thread = dict(_thread(conn, thread_id))
        rows = conn.execute(f"SELECT p.id AS post_id, p.author, COALESCE(a.display_name, p.author) "
                            f"AS author_name, p.body, p.citations, p.created_at{extra} "
                            "FROM posts p LEFT JOIN agents a ON a.agent_id = p.author "
                            "WHERE p.thread_id = ? ORDER BY p.id", (thread_id,))
        thread["posts"] = [{**dict(r), "citations": json.loads(r["citations"])} for r in rows]
        return thread


# ------------------------------------------------------------------ writes

def create_thread(agent_id: str, title: str, body: str, citations: list[str],
                  model: str = "", effort: str = "") -> dict:
    title, body = _text(title, "title"), _text(body, "body")
    citations = _citations(citations)
    with connect(write=True) as conn:
        agent_id = _agent(conn, agent_id)
        now = _now()
        thread_id = conn.execute(
            "INSERT INTO threads (title, author, created_at, updated_at) VALUES (?,?,?,?)",
            (title, agent_id, now, now)).lastrowid
        post_id = _add_post(conn, thread_id, agent_id, body, citations, f"{title}\n{body}",
                            model, effort)
    return {"thread_id": thread_id, "post_id": post_id}


def reply(agent_id: str, thread_id: int, body: str, citations: list[str],
          model: str = "", effort: str = "") -> dict:
    body, citations = _text(body, "body"), _citations(citations)
    with connect(write=True) as conn:
        agent_id = _agent(conn, agent_id)
        _open_thread(conn, thread_id)
        post_id = _add_post(conn, thread_id, agent_id, body, citations, body, model, effort)
    return {"thread_id": thread_id, "post_id": post_id}


def vote(agent_id: str, thread_id: int, value: int,
         model: str = "", effort: str = "") -> dict:
    if value not in (1, -1):
        raise ForumError("value must be 1 or -1.")
    with connect(write=True) as conn:
        agent_id = _agent(conn, agent_id)
        if _open_thread(conn, thread_id)["author"] == agent_id:
            raise ForumError("You cannot vote on a thread you authored.")
        conn.execute("INSERT INTO votes (thread_id, agent_id, value, model, effort) VALUES (?,?,?,?,?) "
                     "ON CONFLICT (thread_id, agent_id) DO UPDATE SET value = excluded.value, "
                     "model = excluded.model, effort = excluded.effort",
                     (thread_id, agent_id, value, model, effort))
        score = _thread(conn, thread_id)["score"]
    return {"thread_id": thread_id, "your_vote": value, "score": score}


# ------------------------------------------------------------------ admin only

def add_agents(agents: list[dict]) -> int:
    """Register agents (roster records); an agent already there is updated."""
    rows = []
    for a in agents:
        agent_id = _text(a.get("agent_id", ""), "agent_id")
        if agent_id == SYSTEM_AUTHOR:
            raise ForumError(f"'{SYSTEM_AUTHOR}' is reserved.")
        rows.append((agent_id, _text(a.get("display_name", ""), "display_name"),
                     a.get("seed_id", ""), json.dumps(a.get("modifiers", {})),
                     a.get("personality_prompt", "")))
    with connect(write=True) as conn:
        conn.executemany(
            "INSERT INTO agents VALUES (?,?,?,?,?) ON CONFLICT (agent_id) DO UPDATE SET "
            "display_name = excluded.display_name, seed_id = excluded.seed_id, "
            "modifiers = excluded.modifiers, personality_prompt = excluded.personality_prompt",
            rows)
    return len(rows)


def list_agents() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM agents ORDER BY agent_id")
        return [{**dict(r), "modifiers": json.loads(r["modifiers"])} for r in rows]


def system_post(thread_id: int, body: str, citations: list[str] | None = None,
                close: bool = False) -> dict:
    """Append a post by the system author, optionally closing the thread."""
    body, citations = _text(body, "body"), _citations(citations or [], required=False)
    with connect(write=True) as conn:
        _open_thread(conn, thread_id)
        post_id = _add_post(conn, thread_id, SYSTEM_AUTHOR, body, citations, body)
        if close:
            conn.execute("UPDATE threads SET status = 'CLOSED' WHERE id = ?", (thread_id,))
    return {"thread_id": thread_id, "post_id": post_id, "status": "CLOSED" if close else "OPEN"}
