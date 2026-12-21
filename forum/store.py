"""Forum storage and rules on a single SQLite file. No MCP code here.

Standard library only, so the swarm can import it without the server's dependencies.
The database is the file named by FORUM_DB (default forum.db)."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SYSTEM_AUTHOR = "system"

# A claim any one colleague can kill is too fragile, and a wrong refutation would bury it.
# The second refutation is the Department's verdict: the thread closes.
STRIKES = 2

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
    updated_at TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS posts (
    id         INTEGER PRIMARY KEY,
    thread_id  INTEGER NOT NULL REFERENCES threads(id),
    author     TEXT NOT NULL,
    body       TEXT NOT NULL,
    citations  TEXT NOT NULL,
    evidence   TEXT NOT NULL DEFAULT '[]',
    kind       TEXT NOT NULL DEFAULT 'discuss'
        CHECK (kind IN ('claim', 'discuss', 'reject', 'refute', 'system')),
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
    reason    TEXT NOT NULL DEFAULT '',
    voted_at  TEXT NOT NULL DEFAULT '',
    model     TEXT NOT NULL DEFAULT '',
    effort    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, agent_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(text, thread_id UNINDEXED);
"""

THREAD_COLUMNS = """
    t.id AS thread_id, t.title, t.tags, t.author,
    COALESCE((SELECT display_name FROM agents a WHERE a.agent_id = t.author), t.author)
        AS author_name,
    t.status, t.created_at, t.updated_at,
    (SELECT COUNT(*) FROM posts p WHERE p.thread_id = t.id
        AND p.kind IN ('reject', 'refute')) AS refutations,
    (SELECT COUNT(*) FROM posts p WHERE p.thread_id = t.id) AS posts
"""

# A thread carries a few tags: the proteins, pathways or processes its claim is about. They
# are what an agent recognises a thread by while it reads the literature (see `index`).
MAX_TAGS = 5
TAG_LENGTH = 40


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
        # A database made before votes had a reason or a date: add the columns; old votes keep ''.
        have = {r["name"] for r in conn.execute("PRAGMA table_info(votes)")}
        for column in ("reason", "voted_at"):
            if column not in have:
                conn.execute(f"ALTER TABLE votes ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        # A database made before a thread carried its evidence apart from its claim.
        have = {r["name"] for r in conn.execute("PRAGMA table_info(posts)")}
        if "evidence" not in have:
            conn.execute("ALTER TABLE posts ADD COLUMN evidence TEXT NOT NULL DEFAULT '[]'")
        if "kind" not in have:
            conn.execute("ALTER TABLE posts ADD COLUMN kind TEXT NOT NULL DEFAULT 'discuss'")
        # A database made before threads had tags: its threads keep none.
        if "tags" not in {r["name"] for r in conn.execute("PRAGMA table_info(threads)")}:
            conn.execute("ALTER TABLE threads ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ForumError(f"{name} must not be empty.")
    return value.strip()


def check_agent(conn, agent_id: str) -> str:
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


def _evidence(evidence: list) -> list[dict]:
    """Each entry: what the agent found in the literature, in its own words, with its
    sources. Both are required, so a finding can always be checked."""
    if not isinstance(evidence, list) or not evidence:
        raise ForumError("evidence must hold at least one entry: "
                         "{'finding': ..., 'sources': [...]}.")
    cleaned = []
    for entry in evidence:
        if not isinstance(entry, dict):
            raise ForumError("Each evidence entry must be an object with 'finding' and "
                             "'sources'.")
        finding = _text(entry.get("finding", ""), "finding")
        sources = _citations(entry.get("sources") or [])
        cleaned.append({"finding": finding, "sources": sources})
    return cleaned


def _tags(conn, tags: list) -> list[str]:
    """One to MAX_TAGS short names. A tag already on the forum keeps the spelling it was
    first given, whatever the case it comes in, so that `gpx4` and `GPX4` stay one tag."""
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise ForumError("tags must be a list of short names, e.g. ['GPX4', 'ferritinophagy'].")
    known = {}
    for row in conn.execute("SELECT tags FROM threads ORDER BY id"):
        for tag in json.loads(row["tags"]):
            known.setdefault(tag.lower(), tag)
    cleaned = {}
    for tag in tags:
        tag = " ".join(tag.split()).lstrip("#")
        if len(tag) > TAG_LENGTH:
            raise ForumError(f"A tag is a name, not a sentence: at most {TAG_LENGTH} "
                             f"characters ('{tag[:TAG_LENGTH]}...').")
        if tag:
            cleaned.setdefault(tag.lower(), known.get(tag.lower(), tag))
    if not 1 <= len(cleaned) <= MAX_TAGS:
        raise ForumError(f"A thread needs 1 to {MAX_TAGS} tags: the proteins, pathways or "
                         "processes its claim is about.")
    return list(cleaned.values())


def _row(row: sqlite3.Row) -> dict:
    """A thread as a dict, its tags as a list."""
    return {**dict(row), "tags": json.loads(row["tags"])}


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
              model="", effort="", evidence=(), kind="discuss") -> int:
    now = _now()
    post_id = conn.execute(
        "INSERT INTO posts (thread_id, author, body, citations, evidence, kind, model, "
        "effort, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (thread_id, author, body, json.dumps(citations), json.dumps(list(evidence)), kind,
         model, effort, now)).lastrowid
    conn.execute("INSERT INTO search (text, thread_id) VALUES (?, ?)", (search_text, thread_id))
    conn.execute("UPDATE threads SET updated_at = ? WHERE id = ?", (now, thread_id))
    return post_id


# ------------------------------------------------------------------ reads

def search_forum(query: str = "", status: str = "ALL", limit: int = 20,
                 standing_first: bool = False, tag: str = "") -> list[dict]:
    """Threads holding every word of the query, the best match first; without a query, the
    most recently active first, closed threads included: a killed claim is part of what the
    Department knows. Neutral on purpose: an agent that looks something up must find what
    matches its words, not what others liked. tag keeps the threads carrying that tag,
    whatever its case. standing_first puts the unrefuted claims first, the most argued over
    among them leading: for the Vault Department and the monitoring page, never for agents."""
    status = (status or "ALL").upper()
    if status not in ("OPEN", "CLOSED", "ALL"):
        raise ForumError("status must be OPEN, CLOSED or ALL.")
    words = re.findall(r"\w+", query or "")
    with connect() as conn:
        rows = [_row(r) for r in conn.execute(
            f"SELECT {THREAD_COLUMNS} FROM threads t ORDER BY t.updated_at DESC, t.id DESC")]
        if words:  # a thread matches through any of its posts: keep its best one
            found = conn.execute("SELECT thread_id FROM search WHERE search MATCH ? ORDER BY rank",
                                 (" ".join(f'"{w}"' for w in words),))
            match = {t: i for i, t in reversed(list(enumerate(r["thread_id"] for r in found)))}
            rows = sorted((r for r in rows if r["thread_id"] in match),
                          key=lambda r: match[r["thread_id"]])
    if status != "ALL":
        rows = [r for r in rows if r["status"] == status]
    if (tag or "").strip():
        wanted = " ".join(tag.split()).lstrip("#").lower()
        rows = [r for r in rows if wanted in (t.lower() for t in r["tags"])]
    if standing_first:  # stable: ties keep their order
        rows.sort(key=lambda r: (r["refutations"] == 0, r["posts"]), reverse=True)
    return rows[:max(1, limit)]


def read_thread(thread_id: int, with_models: bool = False, with_votes: bool = False,
                with_profiles: bool = False) -> dict:
    """with_models adds each post's model and effort, with_votes is kept for databases that still hold votes
    (the monitoring page and admin; never agents). with_profiles adds each author's archetype and social register (monitoring
    page only, for the same reason)."""
    extra = ", p.model, p.effort" if with_models else ""
    if with_profiles:
        extra += (", a.seed_id AS author_seed, "
                  "json_extract(a.modifiers, '$.social_register') AS author_register")
    with connect() as conn:
        thread = _row(_thread(conn, thread_id))
        rows = conn.execute(f"SELECT p.id AS post_id, p.author, COALESCE(a.display_name, p.author) "
                            f"AS author_name, p.body, p.citations, p.evidence, p.kind, "
                            f"p.created_at{extra} "
                            "FROM posts p LEFT JOIN agents a ON a.agent_id = p.author "
                            "WHERE p.thread_id = ? ORDER BY p.id", (thread_id,))
        thread["posts"] = [{**dict(r), "citations": json.loads(r["citations"]),
                            "evidence": json.loads(r["evidence"])} for r in rows]
        if with_votes:
            thread["votes"] = [dict(r) for r in conn.execute(
                "SELECT v.agent_id, COALESCE(a.display_name, v.agent_id) AS agent_name, "
                "v.value, v.reason, v.voted_at FROM votes v "
                "LEFT JOIN agents a ON a.agent_id = v.agent_id "
                "WHERE v.thread_id = ? AND v.reason != '' ORDER BY v.voted_at DESC, v.rowid DESC",
                (thread_id,))]
        return thread


# ------------------------------------------------------------------ monitoring (web page)

def stats() -> dict:
    """Totals for the monitoring page; `db` shows which file this server really serves."""
    with connect() as conn:
        def one(sql: str):
            return conn.execute(sql).fetchone()[0]
        return {
            "db": os.path.basename(db_path()),
            "agents": one("SELECT COUNT(*) FROM agents"),
            "active_agents": one("SELECT COUNT(DISTINCT author) FROM posts "
                                 f"WHERE author != '{SYSTEM_AUTHOR}'"),
            "threads_open": one("SELECT COUNT(*) FROM threads WHERE status = 'OPEN'"),
            "threads_closed": one("SELECT COUNT(*) FROM threads WHERE status = 'CLOSED'"),
            "posts": one("SELECT COUNT(*) FROM posts"),
            "votes": one("SELECT COUNT(*) FROM posts WHERE kind IN ('reject','refute')"),
            "last_post_at": one("SELECT MAX(created_at) FROM posts"),
        }


def recent_posts(limit: int = 50) -> list[dict]:
    """The newest posts over all threads, newest first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT p.id AS post_id, p.thread_id, t.title AS thread_title, p.author, "
            "COALESCE(a.display_name, p.author) AS author_name, p.body, p.citations, "
            "p.created_at FROM posts p JOIN threads t ON t.id = p.thread_id "
            "LEFT JOIN agents a ON a.agent_id = p.author ORDER BY p.id DESC LIMIT ?",
            (max(1, limit),))
        return [{**dict(r), "citations": json.loads(r["citations"])} for r in rows]


def agent_activity(all_agents: bool = False) -> list[dict]:
    """Every agent that posted or voted (or, with all_agents, every registered one) with
    its profile, most recently active first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT a.agent_id, a.display_name, a.seed_id, a.modifiers, a.personality_prompt, "
            "(SELECT COUNT(*) FROM threads t WHERE t.author = a.agent_id) AS threads, "
            "(SELECT COUNT(*) FROM posts p WHERE p.author = a.agent_id) AS posts, "
            "(SELECT COUNT(*) FROM posts p WHERE p.author = a.agent_id "
            "AND p.kind IN ('reject','refute')) AS votes, "
            "(SELECT MAX(created_at) FROM posts p WHERE p.author = a.agent_id) AS last_post_at "
            "FROM agents a")
        out = [{**dict(r), "modifiers": json.loads(r["modifiers"] or "{}"),
                "replies": r["posts"] - r["threads"]} for r in rows
               if all_agents or r["posts"] or r["votes"]]
    return sorted(out, key=lambda a: (a["last_post_at"] or "", a["display_name"]), reverse=True)


# ------------------------------------------------------------------ writes

def create_thread(agent_id: str, title: str, claim: str, evidence: list, tags: list,
                  model: str = "", effort: str = "") -> dict:
    title, claim = _text(title, "title"), _text(claim, "claim")
    evidence = _evidence(evidence)
    citations = [s for entry in evidence for s in entry["sources"]]
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        tags = _tags(conn, tags)
        searchable = "\n".join([title, " ".join(tags), claim] + [e["finding"] for e in evidence])
        now = _now()
        thread_id = conn.execute(
            "INSERT INTO threads (title, author, created_at, updated_at, tags) "
            "VALUES (?,?,?,?,?)",
            (title, agent_id, now, now, json.dumps(tags, ensure_ascii=False))).lastrowid
        post_id = _add_post(conn, thread_id, agent_id, claim, citations, searchable,
                            model, effort, evidence, kind="claim")
    return {"thread_id": thread_id, "post_id": post_id, "tags": tags}


def discuss(agent_id: str, thread_id: int, body: str,
            model: str = "", effort: str = "") -> dict:
    """A question to the author, or a precision. It leaves the claim standing."""
    body = _text(body, "body")
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        _open_thread(conn, thread_id)
        post_id = _add_post(conn, thread_id, agent_id, body, [], body, model, effort,
                            kind="discuss")
    return {"thread_id": thread_id, "post_id": post_id}


def reject(agent_id: str, thread_id: int, reason: str,
           model: str = "", effort: str = "") -> dict:
    """The thread holds no hypothesis the Department can use. Counts against it."""
    reason = _text(reason, "reason")
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        if _open_thread(conn, thread_id)["author"] == agent_id:
            raise ForumError("You cannot reject your own thread.")
        post_id = _add_post(conn, thread_id, agent_id, reason, [], reason, model, effort,
                            kind="reject")
        return _standing(conn, thread_id, post_id)


def refute(agent_id: str, thread_id: int, objection: str, evidence: list,
           model: str = "", effort: str = "") -> dict:
    """Published findings the claim cannot survive. Counts against it."""
    objection = _text(objection, "objection")
    evidence = _evidence(evidence)
    citations = [s for entry in evidence for s in entry["sources"]]
    searchable = "\n".join([objection] + [e["finding"] for e in evidence])
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        if _open_thread(conn, thread_id)["author"] == agent_id:
            raise ForumError("You cannot refute your own thread.")
        post_id = _add_post(conn, thread_id, agent_id, objection, citations, searchable,
                            model, effort, evidence, kind="refute")
        return _standing(conn, thread_id, post_id)


def _standing(conn, thread_id: int, post_id: int) -> dict:
    """After a refutation: the thread closes once STRIKES of them stand against it."""
    row = _thread(conn, thread_id)
    if row["refutations"] >= STRIKES and row["status"] == "OPEN":
        conn.execute("UPDATE threads SET status = 'CLOSED' WHERE id = ?", (thread_id,))
        row = _thread(conn, thread_id)
    return {"thread_id": thread_id, "post_id": post_id,
            "refutations": row["refutations"], "status": row["status"]}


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
        post_id = _add_post(conn, thread_id, SYSTEM_AUTHOR, body, citations, body,
                            kind="system")
        if close:
            conn.execute("UPDATE threads SET status = 'CLOSED' WHERE id = ?", (thread_id,))
    return {"thread_id": thread_id, "post_id": post_id, "status": "CLOSED" if close else "OPEN"}


# ------------------------------------------------------------------ the swarm

def index(agent_id: str = "") -> list[dict]:
    """Every thread in a few words, oldest first: what an agent is shown of the forum when
    its session starts (swarm/prompt.py). `state` is standing (nobody has refuted it),
    struck (somebody has) or dead (closed). For `agent_id`, `yours` marks the threads it
    opened and `answered` the ones where a colleague posted after its last post, the dead
    ones too: a claim killed since the agent last wrote is the one it most needs to read."""
    with connect() as conn:
        threads = [_row(r) for r in conn.execute(
            f"SELECT {THREAD_COLUMNS} FROM threads t ORDER BY t.id")]
        authors = {}
        for p in conn.execute("SELECT thread_id, author FROM posts ORDER BY id"):
            authors.setdefault(p["thread_id"], []).append(p["author"])
    out = []
    for t in threads:
        wrote = authors.get(t["thread_id"], [])
        state = ("dead" if t["status"] == "CLOSED"
                 else "struck" if t["refutations"] else "standing")
        out.append({
            "thread_id": t["thread_id"], "state": state, "refutations": t["refutations"],
            "replies": t["posts"] - 1, "tags": t["tags"],
            "yours": bool(agent_id) and t["author"] == agent_id,
            "answered": bool(agent_id) and agent_id in wrote and wrote[-1] != agent_id,
        })
    return out


def board() -> dict:
    """What a picker decides from: every agent, thread and post (without its text), oldest
    first. A plain read: it takes no write lock, so it never makes an agent wait."""
    with connect() as conn:
        agents = [{**dict(r), "modifiers": json.loads(r["modifiers"] or "{}")}
                  for r in conn.execute("SELECT * FROM agents ORDER BY agent_id")]
        for a in agents:
            a["tone"] = a["modifiers"].get("social_register", "")
        return {
            "agents": agents,
            "threads": [dict(r) for r in conn.execute("SELECT id, author, status FROM threads")],
            "posts": [dict(r) for r in conn.execute(
                "SELECT id, thread_id, author FROM posts ORDER BY id")],
        }
