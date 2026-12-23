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

# One strike closes a thread: a rejection or a refutation is final. Sessions run in parallel
# and blind to each other, so a second strike was mostly a colleague saying the same thing a
# minute later. A struck hypothesis is not repaired in place; it is the parent a new one is
# derived from (derive_hypothesis), and several repairs of one strike can coexist.
STRIKES = 1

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
    status     TEXT NOT NULL DEFAULT 'STANDING' CHECK (status IN ('STANDING', 'STRUCK')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '[]',
    parent_id  INTEGER REFERENCES threads(id),
    answers    TEXT NOT NULL DEFAULT '[]'   -- the strikes on the parent this one answers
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
-- Support: one row per agent per hypothesis, no text. The primary key is the rule.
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
-- Notes: the research of a session that cleared no threshold. The shape of a hypothesis,
-- on an index of its own: searched and read like the board, but never struck or derived from.
CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY,
    title      TEXT NOT NULL,
    author     TEXT NOT NULL,
    note       TEXT NOT NULL,
    facts      TEXT NOT NULL DEFAULT '[]',
    tags       TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    model      TEXT NOT NULL DEFAULT '',
    effort     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS notes_author ON notes(author);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(text, thread_id UNINDEXED);
CREATE VIRTUAL TABLE IF NOT EXISTS note_search USING fts5(text, note_id UNINDEXED);
"""

THREAD_COLUMNS = """
    t.id AS thread_id, t.parent_id, t.title, t.tags, t.author, t.answers,
    COALESCE((SELECT display_name FROM agents a WHERE a.agent_id = t.author), t.author)
        AS author_name,
    t.status, t.created_at, t.updated_at,
    (SELECT COUNT(*) FROM posts p WHERE p.thread_id = t.id
        AND p.kind IN ('reject', 'refute')) AS refutations,
    (SELECT COUNT(*) FROM posts p WHERE p.thread_id = t.id) AS posts,
    (SELECT COUNT(*) FROM votes v WHERE v.thread_id = t.id AND v.value = 1) AS support
"""

# A thread carries a few tags: the proteins, pathways or processes its claim is about. They
# are what an agent recognises a thread by while it reads the literature (see `tags`).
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
        have = {r["name"] for r in conn.execute("PRAGMA table_info(threads)")}
        if "tags" not in have:
            conn.execute("ALTER TABLE threads ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'")
        # A database made before a hypothesis could be derived: its threads have no parent.
        if "parent_id" not in have:
            conn.execute("ALTER TABLE threads ADD COLUMN parent_id INTEGER REFERENCES threads(id)")
        conn.execute("CREATE INDEX IF NOT EXISTS threads_parent ON threads(parent_id)")
        if "answers" not in have:  # before a hypothesis named the strikes it answers
            conn.execute("ALTER TABLE threads ADD COLUMN answers TEXT NOT NULL DEFAULT '[]'")
        # A database written when a hypothesis was a thread that opened and closed. Its
        # CHECK still names the old words, so the table is rebuilt rather than updated.
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'threads'").fetchone()
        if sql and "'OPEN'" in sql[0]:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.executescript("""
                CREATE TABLE threads_new (
                    id         INTEGER PRIMARY KEY,
                    title      TEXT NOT NULL,
                    author     TEXT NOT NULL,
                    status     TEXT NOT NULL DEFAULT 'STANDING'
                        CHECK (status IN ('STANDING', 'STRUCK')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    tags       TEXT NOT NULL DEFAULT '[]',
                    parent_id  INTEGER REFERENCES threads(id)
                );
                INSERT INTO threads_new
                    SELECT id, title, author,
                           CASE status WHEN 'OPEN' THEN 'STANDING' ELSE 'STRUCK' END,
                           created_at, updated_at, tags, parent_id FROM threads;
                DROP TABLE threads;
                ALTER TABLE threads_new RENAME TO threads;
                CREATE INDEX IF NOT EXISTS threads_parent ON threads(parent_id);
            """)
            conn.execute("PRAGMA foreign_keys=ON")

        # notes written before they could be searched: index them once
        if conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0] and not \
                conn.execute("SELECT COUNT(*) FROM note_search").fetchone()[0]:
            for row in conn.execute("SELECT id, title, note, facts, tags FROM notes"):
                conn.execute(
                    "INSERT INTO note_search (text, note_id) VALUES (?,?)",
                    ("\n".join([row["title"], " ".join(json.loads(row["tags"])), row["note"]]
                                + [f["finding"] for f in json.loads(row["facts"])]), row["id"]))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ForumError(f"{name} must not be empty.")
    return unescape(value).strip()


def unescape(value: str) -> str:
    r"""Some harnesses hand the forum a body whose newlines were escaped one time too many,
    so the text holds the two characters \ and n instead of a line break, and it reaches
    the next reader as one long paragraph with \n\n in the middle of it. Nobody writes that
    on purpose here, so turn those back into the line breaks they were meant to be."""
    for escaped, real in (("\\r\\n", "\n"), ("\\n", "\n"), ("\\t", "\t")):
        value = value.replace(escaped, real)
    return value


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
    """A thread as a dict, its tags and the strikes it answers as lists."""
    return {**dict(row), "tags": json.loads(row["tags"]),
            "answers": json.loads(row["answers"] or "[]")}


def _thread(conn, thread_id: int) -> sqlite3.Row:
    row = conn.execute(f"SELECT {THREAD_COLUMNS} FROM threads t WHERE t.id = ?",
                       (thread_id,)).fetchone()
    if row is None:
        raise ForumError(f"Thread {thread_id} does not exist.")
    return row


# What the three tools that write on a thread are told when it is already closed. With one
# strike this is common: a colleague struck while this agent was still reading the literature.
# Its research is not lost, since the dead thread can be the parent of a new hypothesis.
_TOO_LATE = {
    "support": "Hypothesis {id} is STRUCK: it has a known flaw, so it cannot be supported. "
               "Read the strikes with read_hypothesis([{id}]). What it needs now is a better "
               "hypothesis that answers them: derive_hypothesis(parent_id={id}).",
}


def _standing_thread(conn, thread_id: int, kind: str = "") -> sqlite3.Row:
    row = _thread(conn, thread_id)
    if row["status"] == "STRUCK":
        raise ForumError(_TOO_LATE[kind].format(id=thread_id) if kind else
                         f"Hypothesis {thread_id} is STRUCK: it can be read, not changed.")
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
                 standing_first: bool = False, tag: str = "", source: str = "",
                 offset: int = 0) -> list[dict]:
    """Threads holding every word of the query, the newest hypothesis first, closed ones
    included: a killed claim is part of what the Department knows. The order is the order
    the hypotheses were opened in, never their activity, so a thread cannot climb back by
    being talked about and a quiet one keeps its place. Neutral on purpose: an agent that
    looks something up must find what matches its words, not what others liked. tag keeps
    the threads carrying that tag, whatever its case. standing_first puts the unrefuted
    claims first, the most argued over among them leading: for the Drakkar Department and
    the monitoring page, never for agents."""
    status = (status or "ALL").upper()
    if status not in ("STANDING", "STRUCK", "ALL"):
        raise ForumError("status must be STANDING, STRUCK or ALL.")
    words = re.findall(r"\w+", query or "")
    with connect() as conn:
        rows = [_row(r) for r in conn.execute(
            f"SELECT {THREAD_COLUMNS} FROM threads t ORDER BY t.created_at DESC, t.id DESC")]
        if words:  # a thread matches through any of its posts; the order stays the board's
            found = conn.execute("SELECT DISTINCT thread_id FROM search WHERE search MATCH ?",
                                 (" ".join(f'"{w}"' for w in words),))
            match = {r["thread_id"] for r in found}
            rows = [r for r in rows if r["thread_id"] in match]
    if status != "ALL":
        rows = [r for r in rows if r["status"] == status]
    if (tag or "").strip():
        wanted = " ".join(tag.split()).lstrip("#").lower()
        rows = [r for r in rows if wanted in (t.lower() for t in r["tags"])]
    if (source or "").strip():
        rows = [r for r in rows if r["thread_id"] in _cited_in(source)]
    if standing_first:  # stable: ties keep their order
        rows.sort(key=lambda r: (r["refutations"] == 0, r["posts"]), reverse=True)
    start = max(0, offset)
    return rows[start:start + max(1, limit)]


def page(found: list[dict], key: str, limit: int, offset: int) -> dict:
    """A page of a listing, and how much of the listing it is. Without the count an agent
    cannot tell a short answer from the first page of a long one, and it guesses."""
    start, size = max(0, offset), max(1, limit)
    shown = found[start:start + size]
    return {"total": len(found), "offset": start, "shown": len(shown), key: shown}


def _key(source: str) -> str:
    """A paper is its number: PMID:12345, pmid 12345 and 12345 are one key, and a DOI is
    matched whole, case ignored."""
    value = " ".join((source or "").split()).strip().lower()
    value = re.sub(r"^(pmid|doi)\s*:?\s*", "", value)
    return value


def _cited_in(source: str) -> set:
    """The hypotheses whose claim or strike cites this paper."""
    wanted = _key(source)
    out = set()
    with connect() as conn:
        for row in conn.execute("SELECT thread_id, citations FROM posts"):
            if any(_key(c) == wanted for c in json.loads(row["citations"])):
                out.add(row["thread_id"])
    return out


def read_thread(thread_id: int, with_models: bool = False, with_votes: bool = False,
                with_profiles: bool = False) -> dict:
    """with_models adds each post's model and effort, with_votes names who supported the
    hypothesis (the monitoring page and admin; never agents, who see the count only).
    with_profiles adds each author's archetype and social register (monitoring page only,
    for the same reason)."""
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
        posts = [{**dict(r), "citations": json.loads(r["citations"]),
                  "evidence": json.loads(r["evidence"])} for r in rows]
        del thread["posts"]  # the count: the posts themselves take its name, placed last
        if thread["parent_id"] is not None:  # before the posts: the strike this one answers
            thread["derived_from"] = _parent(conn, thread["parent_id"], thread["answers"])
        thread["derived"] = [dict(r) for r in conn.execute(
            "SELECT id AS thread_id, title, status FROM threads WHERE parent_id = ? "
            "ORDER BY id", (thread_id,))]
        thread["posts"] = posts
        if with_votes:
            thread["supporters"] = [dict(r) for r in conn.execute(
                "SELECT v.agent_id, COALESCE(a.display_name, v.agent_id) AS agent_name, "
                "v.voted_at, v.model, v.effort FROM votes v "
                "LEFT JOIN agents a ON a.agent_id = v.agent_id "
                "WHERE v.thread_id = ? AND v.value = 1 ORDER BY v.voted_at, v.rowid",
                (thread_id,))]
        return thread


def _parent(conn, parent_id: int, answers: list | None = None) -> dict:
    """The dead thread a hypothesis was derived from, as its child shows it: its title and
    the strikes the child answers. A strike that landed after the child was written is not
    among them, so nobody takes it for one the child met."""
    parent = _thread(conn, parent_id)
    only = ""
    if answers:
        only = f" AND p.id IN ({','.join(str(int(a)) for a in answers)})"
    strikes = conn.execute(
        "SELECT p.id AS post_id, p.kind, p.author, COALESCE(a.display_name, p.author) "
        "AS author_name, p.body, p.evidence, p.created_at FROM posts p "
        "LEFT JOIN agents a ON a.agent_id = p.author "
        f"WHERE p.thread_id = ? AND p.kind IN ('reject', 'refute', 'system'){only} "
        "ORDER BY p.id",
        (parent_id,))
    return {"thread_id": parent_id, "title": parent["title"],
            "author_name": parent["author_name"],
            "killed_by": [{**dict(r), "evidence": json.loads(r["evidence"])} for r in strikes]}


# ------------------------------------------------------------------ monitoring (web page)

def stats() -> dict:
    """Totals for the monitoring page; `db` shows which file this server really serves."""
    with connect() as conn:
        def one(sql: str):
            return conn.execute(sql).fetchone()[0]
        return {
            "db": os.path.basename(db_path()),
            "agents": one("SELECT COUNT(*) FROM agents"),
            # a session that ended in a note or a single support leaves no post of its
            # own, and it still took part
            "active_agents": one("SELECT COUNT(*) FROM (SELECT author FROM posts "
                                 f"WHERE author != '{SYSTEM_AUTHOR}' "
                                 "UNION SELECT author FROM notes "
                                 "UNION SELECT agent_id FROM votes)"),
            "threads_open": one("SELECT COUNT(*) FROM threads WHERE status = 'STANDING'"),
            "threads_closed": one("SELECT COUNT(*) FROM threads WHERE status = 'STRUCK'"),
            "posts": one("SELECT COUNT(*) FROM posts"),
            "votes": one("SELECT COUNT(*) FROM posts WHERE kind IN ('reject','refute')"),
            "refutes": one("SELECT COUNT(*) FROM posts WHERE kind = 'refute'"),
            "rejects": one("SELECT COUNT(*) FROM posts WHERE kind = 'reject'"),
            "support": one("SELECT COUNT(*) FROM votes WHERE value = 1"),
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
    """Every agent that left something behind (or, with all_agents, every registered one)
    with its profile, most recently active first. A session that ended in a note or a
    single support leaves no post of its own, and it still took part."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT a.agent_id, a.display_name, a.seed_id, a.modifiers, a.personality_prompt, "
            "(SELECT COUNT(*) FROM threads t WHERE t.author = a.agent_id) AS threads, "
            "(SELECT COUNT(*) FROM posts p WHERE p.author = a.agent_id "
            "AND p.kind IN ('reject','refute')) AS strikes, "
            "(SELECT COUNT(*) FROM notes n WHERE n.author = a.agent_id) AS notes, "
            "(SELECT COUNT(*) FROM votes v WHERE v.agent_id = a.agent_id) AS support, "
            "MAX((SELECT MAX(created_at) FROM posts p WHERE p.author = a.agent_id), "
            "    (SELECT MAX(created_at) FROM notes n WHERE n.author = a.agent_id)) AS last_at "
            "FROM agents a")
        out = [{**dict(r), "modifiers": json.loads(r["modifiers"] or "{}")} for r in rows
               if all_agents or r["threads"] or r["strikes"] or r["notes"] or r["support"]]
    return sorted(out, key=lambda a: (a["last_at"] or "", a["display_name"]), reverse=True)


# ------------------------------------------------------------------ writes

def propose_hypothesis(agent_id: str, title: str, claim: str, evidence: list, tags: list,
                       model: str = "", effort: str = "", parent_id: int | None = None,
                       answers: list | None = None) -> dict:
    """A new thread, holding one hypothesis. With parent_id it is derived from that thread
    (see derive_hypothesis), otherwise it stands on ground no dead thread covers."""
    title, claim = _text(title, "title"), _text(claim, "claim")
    evidence = _evidence(evidence)
    citations = [s for entry in evidence for s in entry["sources"]]
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        tags = _tags(conn, tags)
        searchable = "\n".join([title, " ".join(tags), claim] + [e["finding"] for e in evidence])
        now = _now()
        if parent_id is not None:
            parent = _thread(conn, parent_id)
            if parent["status"] != "STRUCK":
                raise ForumError(
                    f"Hypothesis {parent_id} is still STANDING: a hypothesis is derived from "
                    "one that has been struck, and it answers that strike. Nothing has struck "
                    "this one yet. Strike it yourself (refute, reject) if you can, or use "
                    "propose_hypothesis for a hypothesis that stands on its own.")
            answered = _answers(conn, parent_id, answers)
        else:
            answered = []
        thread_id = conn.execute(
            "INSERT INTO threads (title, author, created_at, updated_at, tags, parent_id, "
            "answers) VALUES (?,?,?,?,?,?,?)",
            (title, agent_id, now, now, json.dumps(tags, ensure_ascii=False),
             parent_id, json.dumps(answered))).lastrowid
        post_id = _add_post(conn, thread_id, agent_id, claim, citations, searchable,
                            model, effort, evidence, kind="claim")
    out = {"thread_id": thread_id, "post_id": post_id, "tags": tags}
    return out if parent_id is None else {**out, "parent_id": parent_id}


def write_note(agent_id: str, title: str, note: str, facts: list, tags: list,
               model: str = "", effort: str = "") -> dict:
    """The research of a session that cleared no threshold. A hypothesis in shape, on an
    index of its own: colleagues search it and read it, nobody strikes it, and nothing is
    derived from it."""
    title, note = _text(title, "title"), _text(note, "note")
    facts = _evidence(facts)
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        tags = _tags(conn, tags)
        note_id = conn.execute(
            "INSERT INTO notes (title, author, note, facts, tags, created_at, model, effort) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (title, agent_id, note, json.dumps(facts, ensure_ascii=False),
             json.dumps(tags, ensure_ascii=False), _now(), model, effort)).lastrowid
        conn.execute("INSERT INTO note_search (text, note_id) VALUES (?,?)",
                     ("\n".join([title, " ".join(tags), note]
                                + [f["finding"] for f in facts]), note_id))
    return {"note_id": note_id, "tags": tags}


NOTE_COLUMNS = ("n.id AS note_id, n.title, n.author, "
                "COALESCE(a.display_name, n.author) AS author_name, n.tags, n.created_at")


def search_notes(query: str = "", tag: str = "", source: str = "", limit: int = 50,
                 offset: int = 0) -> list[dict]:
    """What colleagues wrote down when nothing they found cleared the thresholds: the
    titles only, best match first, so that a long record can be dug through. read_note
    gives one in full."""
    words = re.findall(r"\w+", query or "")
    with connect() as conn:
        order = "n.id DESC"
        if words:
            found = [r["note_id"] for r in conn.execute(
                "SELECT note_id FROM note_search WHERE note_search MATCH ? ORDER BY rank",
                (" ".join(f'"{w}"' for w in words),))]
            if not found:
                return []
            order = "CASE n.id " + " ".join(
                f"WHEN {i} THEN {k}" for k, i in enumerate(found)) + " END"
            where = f"WHERE n.id IN ({','.join('?' * len(found))})"
            rows = conn.execute(f"SELECT {NOTE_COLUMNS} FROM notes n LEFT JOIN agents a "
                                f"ON a.agent_id = n.author {where} ORDER BY {order}", found)
        else:
            rows = conn.execute(f"SELECT {NOTE_COLUMNS} FROM notes n LEFT JOIN agents a "
                                f"ON a.agent_id = n.author ORDER BY {order}")
        out = [{**dict(r), "tags": json.loads(r["tags"])} for r in rows]
        if (tag or "").strip():
            wanted = " ".join(tag.split()).lstrip("#").lower()
            out = [r for r in out if wanted in (t.lower() for t in r["tags"])]
        if (source or "").strip():
            cited = {r["id"] for r in conn.execute("SELECT id, facts FROM notes")
                     if any(_key(s) == _key(source) for f in json.loads(r["facts"])
                            for s in f["sources"])}
            out = [r for r in out if r["note_id"] in cited]
    start = max(0, offset)
    return out[start:start + max(1, limit)]


def read_note(note_id: int) -> dict:
    """One note in full: what its author read, and the facts with their sources."""
    with connect() as conn:
        row = conn.execute(
            f"SELECT {NOTE_COLUMNS}, n.note, n.facts FROM notes n "
            "LEFT JOIN agents a ON a.agent_id = n.author WHERE n.id = ?", (note_id,)).fetchone()
        if row is None:
            raise ForumError(f"There is no note {note_id}.")
        return {**dict(row), "tags": json.loads(row["tags"]), "facts": json.loads(row["facts"])}


def notes() -> list[dict]:
    """Every note, newest first. For us, never for an agent."""
    with connect() as conn:
        return [{**dict(r), "facts": json.loads(r["facts"]), "tags": json.loads(r["tags"])}
                for r in conn.execute(
                    "SELECT n.id AS note_id, n.title, n.author, "
                    "COALESCE(a.display_name, n.author) AS author_name, n.note, n.facts, "
                    "n.tags, n.created_at FROM notes n "
                    "LEFT JOIN agents a ON a.agent_id = n.author ORDER BY n.id DESC")]


def _answers(conn, parent_id: int, answers) -> list:
    """The strikes on the parent a derived hypothesis says it answers, by post_id."""
    if isinstance(answers, int) and not isinstance(answers, bool):
        answers = [answers]
    if not isinstance(answers, list) or not answers:
        raise ForumError("answers is the list of post_id of the strikes on the parent this "
                         "hypothesis answers, e.g. [19, 23]. Read the parent to see them.")
    strikes = {r["id"] for r in conn.execute(
        "SELECT id FROM posts WHERE thread_id = ? AND kind IN ('reject', 'refute', 'system')",
        (parent_id,))}
    out = []
    for a in answers:
        if isinstance(a, bool) or not isinstance(a, int) or a not in strikes:
            raise ForumError(f"{a!r} is not the post_id of a strike on hypothesis "
                             f"{parent_id}. Its strikes are {sorted(strikes)}.")
        out.append(a)
    return sorted(set(out))


def derive_hypothesis(agent_id: str, parent_id: int, answers: list, title: str, claim: str,
                      evidence: list, tags: list, model: str = "", effort: str = "") -> dict:
    """A new hypothesis built on a struck one: the parent must be STRUCK, and it can have
    several children. answers names the strikes on the parent this claim is written to
    hold against, by their post_id, so that a strike landing later is not mistaken for one
    it answered. The forum cannot check that it holds; the next strike does."""
    if not isinstance(parent_id, int) or isinstance(parent_id, bool):
        raise ForumError("parent_id must be the number of a STRUCK hypothesis.")
    return propose_hypothesis(agent_id, title, claim, evidence, tags, model, effort,
                              parent_id=parent_id, answers=answers)


def support(agent_id: str, thread_id: int, model: str = "", effort: str = "") -> dict:
    """Endorse a standing hypothesis. No text: anything wrong with the claim is a strike.
    One per agent per hypothesis (the primary key), and never your own."""
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        row = _standing_thread(conn, thread_id, "support")
        if row["author"] == agent_id:
            raise ForumError("You cannot support your own hypothesis.")
        conn.execute("INSERT INTO votes (thread_id, agent_id, value, voted_at, model, "
                     "effort) VALUES (?,?,1,?,?,?) ON CONFLICT DO NOTHING",
                     (thread_id, agent_id, _now(), model, effort))
        return {"thread_id": thread_id, "support": _thread(conn, thread_id)["support"]}


def reject(agent_id: str, thread_id: int, reason: str,
           model: str = "", effort: str = "") -> dict:
    """The thread holds no hypothesis the Department can use. A strike: it closes it, and
    a thread already closed takes it too, so no colleague's reading is lost to a race."""
    reason = _text(reason, "reason")
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        if _thread(conn, thread_id)["author"] == agent_id:
            raise ForumError("You cannot reject your own thread.")
        post_id = _add_post(conn, thread_id, agent_id, reason, [], reason, model, effort,
                            kind="reject")
        return _standing(conn, thread_id, post_id)


def refute(agent_id: str, thread_id: int, objection: str, evidence: list,
           model: str = "", effort: str = "") -> dict:
    """Published findings the claim cannot survive. A strike: it closes the thread, and a
    thread already closed takes it too, so no colleague's reading is lost to a race."""
    objection = _text(objection, "objection")
    evidence = _evidence(evidence)
    citations = [s for entry in evidence for s in entry["sources"]]
    searchable = "\n".join([objection] + [e["finding"] for e in evidence])
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        if _thread(conn, thread_id)["author"] == agent_id:
            raise ForumError("You cannot refute your own thread.")
        post_id = _add_post(conn, thread_id, agent_id, objection, citations, searchable,
                            model, effort, evidence, kind="refute")
        return _standing(conn, thread_id, post_id)


def _standing(conn, thread_id: int, post_id: int) -> dict:
    """After a strike: the hypothesis is STRUCK once STRIKES of them stand against it."""
    row = _thread(conn, thread_id)
    if row["refutations"] >= STRIKES and row["status"] == "STANDING":
        conn.execute("UPDATE threads SET status = 'STRUCK' WHERE id = ?", (thread_id,))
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
        _standing_thread(conn, thread_id)
        post_id = _add_post(conn, thread_id, SYSTEM_AUTHOR, body, citations, body,
                            kind="system")
        if close:
            conn.execute("UPDATE threads SET status = 'STRUCK' WHERE id = ?", (thread_id,))
    return {"thread_id": thread_id, "post_id": post_id,
            "status": "STRUCK" if close else "STANDING"}


# ------------------------------------------------------------------ the swarm

def tags() -> list[str]:
    """Every tag the forum carries, hypotheses and notes alike, in alphabetical order:
    what an agent is shown of the forum when its session starts (swarm/prompt.py). A note
    on ground no hypothesis covers is reachable only if its tags are here."""
    with connect() as conn:
        found = {tag for r in conn.execute(
                     "SELECT tags FROM threads UNION ALL SELECT tags FROM notes")
                 for tag in json.loads(r["tags"])}
    return sorted(found, key=str.lower)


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
