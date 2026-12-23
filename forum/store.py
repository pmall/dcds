"""Forum storage and rules on a single SQLite file. No MCP code here.

Standard library only, so the swarm can import it without the server's dependencies.
The database is the file named by FORUM_DB (default forum.db).

Facts first. A fact is one finding and the publications it came from. A hypothesis, a
strike and a note each rest on facts of their own, so everything on the forum goes down to
a publication, and "what did the Department make of this paper" is a join.

Two things can be said about a hypothesis, and they do not mix. A strike says it is not
true: it rests on facts, one is enough, and the hypothesis is STRUCK. A score says whether
it is worth doing: plus one or minus one with a line of explanation, and it kills nothing.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    agent_id           TEXT PRIMARY KEY,
    display_name       TEXT NOT NULL,
    seed_id            TEXT NOT NULL DEFAULT '',
    modifiers          TEXT NOT NULL DEFAULT '{}',
    personality_prompt TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS hypotheses (
    id         INTEGER PRIMARY KEY,
    title      TEXT NOT NULL,
    claim      TEXT NOT NULL,
    author     TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'STANDING' CHECK (status IN ('STANDING', 'STRUCK')),
    tags       TEXT NOT NULL DEFAULT '[]',
    parent_id  INTEGER REFERENCES hypotheses(id),
    answers    TEXT NOT NULL DEFAULT '[]',  -- the strikes on the parent this one answers
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,               -- its last strike, or its creation
    model      TEXT NOT NULL DEFAULT '',
    effort     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS hypotheses_parent ON hypotheses(parent_id);
CREATE TABLE IF NOT EXISTS strikes (
    id            INTEGER PRIMARY KEY,
    hypothesis_id INTEGER NOT NULL REFERENCES hypotheses(id),
    author        TEXT NOT NULL,
    objection     TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    model         TEXT NOT NULL DEFAULT '',
    effort        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS strikes_hypothesis ON strikes(hypothesis_id);
CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY,
    title      TEXT NOT NULL,
    note       TEXT NOT NULL,
    author     TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    model      TEXT NOT NULL DEFAULT '',
    effort     TEXT NOT NULL DEFAULT ''
);
-- A fact belongs to the one hypothesis, strike or note it was written for.
CREATE TABLE IF NOT EXISTS facts (
    id            INTEGER PRIMARY KEY,
    finding       TEXT NOT NULL,
    author        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    hypothesis_id INTEGER REFERENCES hypotheses(id),
    strike_id     INTEGER REFERENCES strikes(id),
    note_id       INTEGER REFERENCES notes(id),
    CHECK ((hypothesis_id IS NOT NULL) + (strike_id IS NOT NULL) + (note_id IS NOT NULL) = 1)
);
CREATE INDEX IF NOT EXISTS facts_hypothesis ON facts(hypothesis_id);
CREATE INDEX IF NOT EXISTS facts_strike ON facts(strike_id);
CREATE INDEX IF NOT EXISTS facts_note ON facts(note_id);
-- The publications of a fact: `source` as it was written, `key` as it is looked up.
CREATE TABLE IF NOT EXISTS fact_sources (
    fact_id INTEGER NOT NULL REFERENCES facts(id),
    source  TEXT NOT NULL,
    key     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fact_sources_fact ON fact_sources(fact_id);
CREATE INDEX IF NOT EXISTS fact_sources_key ON fact_sources(key);
-- One score per agent per hypothesis, never changed. The primary key is the rule.
CREATE TABLE IF NOT EXISTS scores (
    hypothesis_id INTEGER NOT NULL REFERENCES hypotheses(id),
    agent_id      TEXT NOT NULL,
    value         INTEGER NOT NULL CHECK (value IN (1, -1)),
    reason        TEXT NOT NULL,
    scored_at     TEXT NOT NULL,
    model         TEXT NOT NULL DEFAULT '',
    effort        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (hypothesis_id, agent_id)
);
-- Who opened a hypothesis, and how many times. Its author is not counted.
CREATE TABLE IF NOT EXISTS reads (
    hypothesis_id INTEGER NOT NULL REFERENCES hypotheses(id),
    agent_id      TEXT NOT NULL,
    opens         INTEGER NOT NULL DEFAULT 0,
    first_at      TEXT NOT NULL,
    last_at       TEXT NOT NULL,
    PRIMARY KEY (hypothesis_id, agent_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(text, hypothesis_id UNINDEXED);
CREATE VIRTUAL TABLE IF NOT EXISTS note_search USING fts5(text, note_id UNINDEXED);
"""

HYPOTHESIS_COLUMNS = """
    h.id AS hypothesis_id, h.parent_id, h.answers, h.title, h.tags, h.author,
    COALESCE((SELECT display_name FROM agents a WHERE a.agent_id = h.author), h.author)
        AS author_name,
    h.status, h.created_at, h.updated_at,
    (SELECT COUNT(*) FROM strikes s WHERE s.hypothesis_id = h.id) AS strikes,
    (SELECT COUNT(*) FROM scores v WHERE v.hypothesis_id = h.id AND v.value = 1) AS up,
    (SELECT COUNT(*) FROM scores v WHERE v.hypothesis_id = h.id AND v.value = -1) AS down,
    (SELECT COUNT(*) FROM reads r WHERE r.hypothesis_id = h.id) AS readers,
    (SELECT COALESCE(SUM(r.opens), 0) FROM reads r WHERE r.hypothesis_id = h.id) AS opens
"""

NOTE_COLUMNS = ("n.id AS note_id, n.title, n.author, "
                "COALESCE(a.display_name, n.author) AS author_name, n.tags, n.created_at")

# A hypothesis or a note carries a few tags: the proteins, pathways or processes it is
# about. They are what an agent recognises it by while it reads the literature (see `tags`).
MAX_TAGS = 5
TAG_LENGTH = 40
# A title names the claim; it is not its abstract.
TITLE_LENGTH = 150
# The explanation of a score is one line, no longer than a title: an attribute of the
# vote and not a post.
REASON_LENGTH = 150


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
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'threads'").fetchone():
            raise ForumError(
                f"{os.path.basename(db_path())} was made when the forum kept threads and "
                "posts. It can still be read with the code of that time, not with this "
                "one: give the campaign a new `forum_db`.")
        conn.executescript(SCHEMA)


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


def _title(value: str) -> str:
    title = " ".join(_text(value, "title").split())
    if len(title) > TITLE_LENGTH:
        raise ForumError(f"title is one line, at most {TITLE_LENGTH} characters (this one "
                         f"has {len(title)}). It names the claim; the claim itself says it.")
    return title


def _id(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ForumError(f"{name} must be a number.")
    return value


def check_agent(conn, agent_id: str) -> str:
    """Only agents registered in this forum may take part."""
    agent_id = _text(agent_id, "agent_id")
    if conn.execute("SELECT 1 FROM agents WHERE agent_id = ?", (agent_id,)).fetchone() is None:
        raise ForumError(f"Unknown agent '{agent_id}': it is not registered in this forum.")
    return agent_id


def _key(source: str) -> str:
    """A paper is its number: PMID:12345, pmid 12345 and 12345 are one key, and a DOI is
    matched whole, case ignored."""
    value = " ".join((source or "").split()).strip().lower()
    return re.sub(r"^(pmid|doi)\s*:?\s*", "", value)


# ------------------------------------------------------------------ facts

_FACT_SHAPE = ("a fact holds a finding and sources, the list of publications it comes "
               "from, each a PMID or a DOI")


def _facts(facts: list) -> list[dict]:
    """Each fact: a finding, in the agent's own words, and the publications it comes from.
    Both are required, so a fact can always be checked."""
    if not isinstance(facts, list) or not facts:
        raise ForumError(f"facts is a list of at least one fact: {_FACT_SHAPE}.")
    cleaned = []
    for fact in facts:
        if not isinstance(fact, dict):
            raise ForumError(f"Each fact is an object: {_FACT_SHAPE}.")
        finding = _text(fact.get("finding", ""), "finding")
        sources = fact.get("sources")
        if isinstance(sources, str):
            sources = [sources]
        sources = [s.strip() for s in sources or [] if isinstance(s, str) and s.strip()]
        if not sources:
            raise ForumError(f"A fact needs at least one source: {_FACT_SHAPE}.")
        cleaned.append({"finding": finding, "sources": list(dict.fromkeys(sources))})
    return cleaned


def _add_facts(conn, facts: list[dict], author: str, now: str, owner: str, owner_id: int):
    """Store the facts of one hypothesis, strike or note. `owner` is the column."""
    for fact in facts:
        fact_id = conn.execute(
            f"INSERT INTO facts (finding, author, created_at, {owner}) VALUES (?,?,?,?)",
            (fact["finding"], author, now, owner_id)).lastrowid
        conn.executemany("INSERT INTO fact_sources (fact_id, source, key) VALUES (?,?,?)",
                         [(fact_id, s, _key(s)) for s in fact["sources"]])


def _facts_of(conn, owner: str, owner_id: int) -> list[dict]:
    """The facts a hypothesis, a strike or a note rests on, in the order they were given."""
    out = [{"fact_id": r["id"], "finding": r["finding"], "sources": []} for r in conn.execute(
        f"SELECT id, finding FROM facts WHERE {owner} = ? ORDER BY id", (owner_id,))]
    by_id = {f["fact_id"]: f for f in out}
    if by_id:
        for r in conn.execute(
                "SELECT fact_id, source FROM fact_sources WHERE fact_id IN "
                f"({','.join('?' * len(by_id))}) ORDER BY rowid", list(by_id)):
            by_id[r["fact_id"]]["sources"].append(r["source"])
    return out


def _sources(conn, of: str) -> dict[int, list[str]]:
    """For every hypothesis (`of` = "hypothesis") or note ("note"), the publications it
    rests on, each once, as first written: what a listing shows, so that a reader sees
    at once which publications the Department has already been through. A hypothesis
    counts the publications of its strikes too."""
    if of == "note":
        rows = conn.execute(
            "SELECT f.note_id, fs.source, fs.key FROM fact_sources fs JOIN facts f "
            "ON f.id = fs.fact_id WHERE f.note_id IS NOT NULL ORDER BY fs.rowid")
    else:
        rows = conn.execute(
            "SELECT COALESCE(f.hypothesis_id, s.hypothesis_id), fs.source, fs.key "
            "FROM fact_sources fs JOIN facts f ON f.id = fs.fact_id "
            "LEFT JOIN strikes s ON s.id = f.strike_id WHERE f.note_id IS NULL "
            "ORDER BY fs.rowid")
    seen: dict[int, dict[str, str]] = {}
    for owner, source, key in rows:
        seen.setdefault(owner, {}).setdefault(key, source)
    return {owner: list(found.values()) for owner, found in seen.items()}


# ------------------------------------------------------------------ tags

def _tags(conn, tags: list) -> list[str]:
    """One to MAX_TAGS short names. A tag already on the forum keeps the spelling it was
    first given, whatever the case it comes in, so that `gpx4` and `GPX4` stay one tag."""
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise ForumError("tags is a list of short names: the proteins, pathways or processes "
                         "this is about.")
    known = {}
    for row in conn.execute("SELECT tags FROM hypotheses UNION ALL SELECT tags FROM notes"):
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
        raise ForumError(f"1 to {MAX_TAGS} tags are needed: the proteins, pathways or "
                         "processes this is about.")
    return list(cleaned.values())


def _wanted_tag(tag: str) -> str:
    return " ".join((tag or "").split()).lstrip("#").lower()


def tags() -> list[str]:
    """Every tag the forum carries, hypotheses and notes alike, in alphabetical order:
    what an agent is shown of the forum when its session starts (swarm/prompt.py). A note
    on ground no hypothesis covers is reachable only if its tags are here."""
    with connect() as conn:
        found = {tag for r in conn.execute(
                     "SELECT tags FROM hypotheses UNION ALL SELECT tags FROM notes")
                 for tag in json.loads(r["tags"])}
    return sorted(found, key=str.lower)


# ------------------------------------------------------------------ hypotheses: reads

def _row(row: sqlite3.Row) -> dict:
    """A hypothesis as a dict, its tags and the strikes it answers as lists."""
    return {**dict(row), "tags": json.loads(row["tags"]), "answers": json.loads(row["answers"])}


def _hypothesis(conn, hypothesis_id: int) -> sqlite3.Row:
    row = conn.execute(f"SELECT {HYPOTHESIS_COLUMNS} FROM hypotheses h WHERE h.id = ?",
                       (_id(hypothesis_id, "hypothesis_id"),)).fetchone()
    if row is None:
        raise ForumError(f"Hypothesis {hypothesis_id} does not exist.")
    return row


def search_hypotheses(query: str = "", status: str = "ALL", tag: str = "", source: str = "",
                      standing_first: bool = False) -> list[dict]:
    """The hypotheses holding every word of the query, the newest first, struck ones
    included: a killed claim is part of what the Department knows. The order is the order
    they were written in, never their activity or their score, so nothing climbs by being
    talked about. Neutral on purpose: an agent that looks something up must find what
    matches its words, not what others liked. tag keeps those carrying that tag, whatever
    its case; source those whose claim or strikes rest on that publication.
    standing_first is for the monitoring page, never for agents."""
    status = (status or "ALL").upper()
    if status not in ("STANDING", "STRUCK", "ALL"):
        raise ForumError("status must be STANDING, STRUCK or ALL.")
    words = re.findall(r"\w+", query or "")
    with connect() as conn:
        rows = [_row(r) for r in conn.execute(
            f"SELECT {HYPOTHESIS_COLUMNS} FROM hypotheses h ORDER BY h.created_at DESC, h.id DESC")]
        if words:  # the claim or any strike on it can match; the order stays the board's
            match = {r[0] for r in conn.execute(
                "SELECT DISTINCT hypothesis_id FROM search WHERE search MATCH ?",
                (" ".join(f'"{w}"' for w in words),))}
            rows = [r for r in rows if r["hypothesis_id"] in match]
        if (source or "").strip():
            cited = {r[0] for r in conn.execute(
                "SELECT DISTINCT COALESCE(f.hypothesis_id, s.hypothesis_id) "
                "FROM fact_sources fs JOIN facts f ON f.id = fs.fact_id "
                "LEFT JOIN strikes s ON s.id = f.strike_id "
                "WHERE fs.key = ? AND f.note_id IS NULL", (_key(source),))}
            rows = [r for r in rows if r["hypothesis_id"] in cited]
        sources = _sources(conn, "hypothesis")
    for r in rows:
        r["sources"] = sources.get(r["hypothesis_id"], [])
    if status != "ALL":
        rows = [r for r in rows if r["status"] == status]
    if _wanted_tag(tag):
        rows = [r for r in rows if _wanted_tag(tag) in (t.lower() for t in r["tags"])]
    if standing_first:  # stable: ties keep their order
        rows.sort(key=lambda r: r["status"] == "STANDING", reverse=True)
    return rows


def page(found: list[dict], key: str, limit: int, offset: int) -> dict:
    """A page of a listing, and how much of the listing it is. Without the count an agent
    cannot tell a short answer from the first page of a long one, and it guesses."""
    start, size = max(0, offset), max(1, limit)
    shown = found[start:start + size]
    return {"total": len(found), "offset": start, "shown": len(shown), key: shown}


def _strikes(conn, hypothesis_id: int, only: list | None = None, profiles: bool = False):
    extra = (", a.seed_id AS author_seed, "
             "json_extract(a.modifiers, '$.social_register') AS author_register"
             if profiles else "")
    rows = conn.execute(
        "SELECT s.id AS strike_id, s.author, COALESCE(a.display_name, s.author) "
        f"AS author_name, s.objection, s.created_at{extra} FROM strikes s "
        "LEFT JOIN agents a ON a.agent_id = s.author WHERE s.hypothesis_id = ? "
        "ORDER BY s.id", (hypothesis_id,))
    return [{**dict(r), "facts": _facts_of(conn, "strike_id", r["strike_id"])}
            for r in rows if only is None or r["strike_id"] in only]


def read_hypothesis(hypothesis_id: int, reader: str = "", monitor: bool = False) -> dict:
    """One hypothesis in full: its claim and facts, the strikes on it with theirs, and the
    scores it was given. reader is the agent opening it: the read is counted, unless it is
    the author's own. monitor is the monitoring page: it adds who gave each score and each
    author's archetype and tone, which agents never see."""
    with connect(write=bool(reader)) as conn:
        found = _hypothesis(conn, hypothesis_id)
        if reader and reader != found["author"] and conn.execute(
                "SELECT 1 FROM agents WHERE agent_id = ?", (reader,)).fetchone():
            now = _now()
            conn.execute(
                "INSERT INTO reads (hypothesis_id, agent_id, opens, first_at, last_at) "
                "VALUES (?,?,1,?,?) ON CONFLICT (hypothesis_id, agent_id) DO UPDATE SET "
                "opens = opens + 1, last_at = excluded.last_at",
                (hypothesis_id, reader, now, now))
            found = _hypothesis(conn, hypothesis_id)
        out = _row(found)
        out["sources"] = _sources(conn, "hypothesis").get(hypothesis_id, [])
        del out["strikes"]  # the count: the strikes themselves take its name, further down
        if monitor:
            who = conn.execute("SELECT seed_id, json_extract(modifiers, '$.social_register') "
                               "FROM agents WHERE agent_id = ?", (out["author"],)).fetchone()
            out["author_seed"], out["author_register"] = tuple(who) if who else ("", "")
        if out["parent_id"] is not None:  # first: the strikes this one was written against
            parent = _hypothesis(conn, out["parent_id"])
            out["derived_from"] = {
                "hypothesis_id": parent["hypothesis_id"], "title": parent["title"],
                "author_name": parent["author_name"],
                "strikes": _strikes(conn, parent["hypothesis_id"], out["answers"])}
        out["derived"] = [dict(r) for r in conn.execute(
            "SELECT id AS hypothesis_id, title, status FROM hypotheses WHERE parent_id = ? "
            "ORDER BY id", (hypothesis_id,))]
        out["claim"] = conn.execute("SELECT claim FROM hypotheses WHERE id = ?",
                                    (hypothesis_id,)).fetchone()[0]
        out["facts"] = _facts_of(conn, "hypothesis_id", hypothesis_id)
        out["strikes"] = _strikes(conn, hypothesis_id, profiles=monitor)
        named = (", v.agent_id, COALESCE(a.display_name, v.agent_id) AS agent_name, "
                 "v.scored_at" if monitor else "")
        out["scores"] = [dict(r) for r in conn.execute(
            f"SELECT v.value, v.reason{named} FROM scores v "
            "LEFT JOIN agents a ON a.agent_id = v.agent_id WHERE v.hypothesis_id = ? "
            "ORDER BY v.scored_at, v.rowid", (hypothesis_id,))]
        return out


# ------------------------------------------------------------------ hypotheses: writes

def propose_hypothesis(agent_id: str, title: str, claim: str, facts: list, tags: list,
                       model: str = "", effort: str = "", parent_id: int | None = None,
                       answers: list | None = None) -> dict:
    """A new hypothesis. With parent_id it is derived from that one (see
    derive_hypothesis), otherwise it stands on ground no struck hypothesis covers."""
    title, claim = _title(title), _text(claim, "claim")
    facts = _facts(facts)
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        tags = _tags(conn, tags)
        answered = []
        if parent_id is not None:
            parent = _hypothesis(conn, parent_id)
            if parent["status"] != "STRUCK":
                raise ForumError(
                    f"Hypothesis {parent_id} is still STANDING: a hypothesis is derived from "
                    "one that has been struck, and it answers that strike. Nothing has struck "
                    "this one yet. Strike it yourself (refute) if a publication contradicts "
                    "it, or use propose_hypothesis for a hypothesis that stands on its own.")
            answered = _answers(conn, parent_id, answers)
        now = _now()
        hypothesis_id = conn.execute(
            "INSERT INTO hypotheses (title, claim, author, tags, parent_id, answers, "
            "created_at, updated_at, model, effort) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (title, claim, agent_id, json.dumps(tags, ensure_ascii=False), parent_id,
             json.dumps(answered), now, now, model, effort)).lastrowid
        _add_facts(conn, facts, agent_id, now, "hypothesis_id", hypothesis_id)
        conn.execute("INSERT INTO search (text, hypothesis_id) VALUES (?,?)",
                     ("\n".join([title, " ".join(tags), claim] + [f["finding"] for f in facts]),
                      hypothesis_id))
    out = {"hypothesis_id": hypothesis_id, "tags": tags}
    return out if parent_id is None else {**out, "parent_id": parent_id}


def _answers(conn, parent_id: int, answers) -> list:
    """The strikes on the parent a derived hypothesis says it answers, by strike_id."""
    if isinstance(answers, int) and not isinstance(answers, bool):
        answers = [answers]
    if not isinstance(answers, list) or not answers:
        raise ForumError("answers is the list of strike_id of the strikes on the parent "
                         "this hypothesis answers. read_hypothesis on the parent has them.")
    strikes = {r["id"] for r in conn.execute(
        "SELECT id FROM strikes WHERE hypothesis_id = ?", (parent_id,))}
    for a in answers:
        if isinstance(a, bool) or not isinstance(a, int) or a not in strikes:
            raise ForumError(f"{a!r} is not the strike_id of a strike on hypothesis "
                             f"{parent_id}. Its strikes are {sorted(strikes)}.")
    return sorted(set(answers))


def derive_hypothesis(agent_id: str, parent_id: int, answers: list, title: str, claim: str,
                      facts: list, tags: list, model: str = "", effort: str = "") -> dict:
    """A new hypothesis built on a struck one: the parent must be STRUCK, and it can have
    several children. answers names the strikes on the parent this claim is written to
    hold against, by their strike_id, so that a strike landing later is not mistaken for
    one it answered. The forum cannot check that it holds; the next strike does."""
    if not isinstance(parent_id, int) or isinstance(parent_id, bool):
        raise ForumError("parent_id must be the number of a STRUCK hypothesis.")
    return propose_hypothesis(agent_id, title, claim, facts, tags, model, effort,
                              parent_id=parent_id, answers=answers)


def refute(agent_id: str, hypothesis_id: int, objection: str, facts: list,
           model: str = "", effort: str = "") -> dict:
    """Published findings the claim cannot survive. One strike makes the hypothesis
    STRUCK, and a hypothesis already struck takes it too: sessions run in parallel, and a
    colleague's reading is not lost to a race."""
    objection = _text(objection, "objection")
    facts = _facts(facts)
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        if _hypothesis(conn, hypothesis_id)["author"] == agent_id:
            raise ForumError("You cannot refute your own hypothesis.")
        now = _now()
        strike_id = conn.execute(
            "INSERT INTO strikes (hypothesis_id, author, objection, created_at, model, "
            "effort) VALUES (?,?,?,?,?,?)",
            (hypothesis_id, agent_id, objection, now, model, effort)).lastrowid
        _add_facts(conn, facts, agent_id, now, "strike_id", strike_id)
        conn.execute("INSERT INTO search (text, hypothesis_id) VALUES (?,?)",
                     ("\n".join([objection] + [f["finding"] for f in facts]), hypothesis_id))
        conn.execute("UPDATE hypotheses SET status = 'STRUCK', updated_at = ? WHERE id = ?",
                     (now, hypothesis_id))
        row = _hypothesis(conn, hypothesis_id)
        return {"hypothesis_id": hypothesis_id, "strike_id": strike_id,
                "strikes": row["strikes"], "status": row["status"]}


def score(agent_id: str, hypothesis_id: int, value: int, reason: str,
          model: str = "", effort: str = "") -> dict:
    """Plus one or minus one on a standing hypothesis, with one line saying why. It speaks
    to whether the hypothesis is worth doing, never to whether it is true: that is a
    strike. One per agent per hypothesis, never changed, never on your own, and a struck
    hypothesis takes none."""
    if isinstance(value, bool) or value not in (1, -1):
        raise ForumError("value is 1 or -1.")
    reason = " ".join(_text(reason, "reason").split())
    if len(reason) > REASON_LENGTH:
        raise ForumError(f"reason is one line, at most {REASON_LENGTH} characters "
                         f"(this one has {len(reason)}).")
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        row = _hypothesis(conn, hypothesis_id)
        if row["status"] == "STRUCK":
            raise ForumError(
                f"Hypothesis {hypothesis_id} is STRUCK: it is frozen and takes no score. "
                f"read_hypothesis([{hypothesis_id}]) has the strikes; what it can still "
                f"take is a better hypothesis, derive_hypothesis(parent_id={hypothesis_id}).")
        if row["author"] == agent_id:
            raise ForumError("You cannot score your own hypothesis.")
        if conn.execute("SELECT 1 FROM scores WHERE hypothesis_id = ? AND agent_id = ?",
                        (hypothesis_id, agent_id)).fetchone():
            raise ForumError(f"You already scored hypothesis {hypothesis_id}, and a score "
                             "is not changed.")
        conn.execute("INSERT INTO scores (hypothesis_id, agent_id, value, reason, scored_at, "
                     "model, effort) VALUES (?,?,?,?,?,?,?)",
                     (hypothesis_id, agent_id, value, reason, _now(), model, effort))
        row = _hypothesis(conn, hypothesis_id)
        return {"hypothesis_id": hypothesis_id, "up": row["up"], "down": row["down"]}


# ------------------------------------------------------------------ notes

def write_note(agent_id: str, title: str, note: str, facts: list, tags: list,
               model: str = "", effort: str = "") -> dict:
    """A session's bibliography: what the agent read and what it made of it, on facts.
    Colleagues search it and read it; nobody strikes or scores it."""
    title, note = _title(title), _text(note, "note")
    facts = _facts(facts)
    with connect(write=True) as conn:
        agent_id = check_agent(conn, agent_id)
        tags = _tags(conn, tags)
        now = _now()
        note_id = conn.execute(
            "INSERT INTO notes (title, note, author, tags, created_at, model, effort) "
            "VALUES (?,?,?,?,?,?,?)",
            (title, note, agent_id, json.dumps(tags, ensure_ascii=False), now, model,
             effort)).lastrowid
        _add_facts(conn, facts, agent_id, now, "note_id", note_id)
        conn.execute("INSERT INTO note_search (text, note_id) VALUES (?,?)",
                     ("\n".join([title, " ".join(tags), note] + [f["finding"] for f in facts]),
                      note_id))
    return {"note_id": note_id, "tags": tags}


def search_notes(query: str = "", tag: str = "", source: str = "") -> list[dict]:
    """The notes holding every word of the query, best match first (newest first without
    a query): the titles only. read_note gives one in full."""
    words = re.findall(r"\w+", query or "")
    with connect() as conn:
        out = [{**dict(r), "tags": json.loads(r["tags"])} for r in conn.execute(
            f"SELECT {NOTE_COLUMNS} FROM notes n LEFT JOIN agents a ON a.agent_id = n.author "
            "ORDER BY n.id DESC")]
        if words:
            rank = {r["note_id"]: k for k, r in enumerate(conn.execute(
                "SELECT note_id FROM note_search WHERE note_search MATCH ? ORDER BY rank",
                (" ".join(f'"{w}"' for w in words),)))}
            out = sorted((r for r in out if r["note_id"] in rank),
                         key=lambda r: rank[r["note_id"]])
        if (source or "").strip():
            cited = {r[0] for r in conn.execute(
                "SELECT DISTINCT f.note_id FROM fact_sources fs JOIN facts f "
                "ON f.id = fs.fact_id WHERE fs.key = ? AND f.note_id IS NOT NULL",
                (_key(source),))}
            out = [r for r in out if r["note_id"] in cited]
        sources = _sources(conn, "note")
    for r in out:
        r["sources"] = sources.get(r["note_id"], [])
    if _wanted_tag(tag):
        out = [r for r in out if _wanted_tag(tag) in (t.lower() for t in r["tags"])]
    return out


def read_note(note_id: int) -> dict:
    """One note in full: what its author read, and the facts with their sources."""
    with connect() as conn:
        row = conn.execute(
            f"SELECT {NOTE_COLUMNS}, n.note FROM notes n "
            "LEFT JOIN agents a ON a.agent_id = n.author WHERE n.id = ?",
            (_id(note_id, "note_id"),)).fetchone()
        if row is None:
            raise ForumError(f"There is no note {note_id}.")
        return {**dict(row), "tags": json.loads(row["tags"]),
                "sources": _sources(conn, "note").get(note_id, []),
                "facts": _facts_of(conn, "note_id", note_id)}


def notes() -> list[dict]:
    """Every note in full, newest first. For the monitoring page, never for an agent."""
    with connect() as conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM notes ORDER BY id DESC")]
    return [read_note(i) for i in ids]


# ------------------------------------------------------------------ monitoring (web page)

def stats() -> dict:
    """Totals for the monitoring page; `db` shows which file this server really serves."""
    with connect() as conn:
        def one(sql: str):
            return conn.execute(sql).fetchone()[0]
        return {
            "db": os.path.basename(db_path()),
            "agents": one("SELECT COUNT(*) FROM agents"),
            # a session that ended in a note or a single score still took part
            "active_agents": one("SELECT COUNT(*) FROM (SELECT author FROM hypotheses "
                                 "UNION SELECT author FROM strikes "
                                 "UNION SELECT author FROM notes "
                                 "UNION SELECT agent_id FROM scores)"),
            "standing": one("SELECT COUNT(*) FROM hypotheses WHERE status = 'STANDING'"),
            "struck": one("SELECT COUNT(*) FROM hypotheses WHERE status = 'STRUCK'"),
            "strikes": one("SELECT COUNT(*) FROM strikes"),
            "notes": one("SELECT COUNT(*) FROM notes"),
            "facts": one("SELECT COUNT(*) FROM facts"),
            "publications": one("SELECT COUNT(DISTINCT key) FROM fact_sources"),
            "up": one("SELECT COUNT(*) FROM scores WHERE value = 1"),
            "down": one("SELECT COUNT(*) FROM scores WHERE value = -1"),
            "opens": one("SELECT COALESCE(SUM(opens), 0) FROM reads"),
            "last_at": one("SELECT MAX(at) FROM (SELECT MAX(created_at) AS at FROM hypotheses "
                           "UNION ALL SELECT MAX(created_at) FROM strikes "
                           "UNION ALL SELECT MAX(created_at) FROM notes "
                           "UNION ALL SELECT MAX(scored_at) FROM scores)"),
        }


def feed(limit: int = 50) -> list[dict]:
    """What was last written on the board, newest first: claims, strikes and scores."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT x.kind, x.hypothesis_id, h.title, x.author, "
            "COALESCE(a.display_name, x.author) AS author_name, x.body, x.value, x.created_at "
            "FROM (SELECT 'claim' AS kind, id AS hypothesis_id, author, claim AS body, "
            "             NULL AS value, created_at FROM hypotheses "
            "      UNION ALL SELECT 'refute', hypothesis_id, author, objection, NULL, "
            "             created_at FROM strikes "
            "      UNION ALL SELECT 'score', hypothesis_id, agent_id, reason, value, "
            "             scored_at FROM scores) x "
            "JOIN hypotheses h ON h.id = x.hypothesis_id "
            "LEFT JOIN agents a ON a.agent_id = x.author "
            "ORDER BY x.created_at DESC LIMIT ?", (max(1, limit),))
        return [dict(r) for r in rows]


def agent_activity(all_agents: bool = False) -> list[dict]:
    """Every agent that left something behind (or, with all_agents, every registered one)
    with its profile, most recently active first."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT a.agent_id, a.display_name, a.seed_id, a.modifiers, a.personality_prompt, "
            "(SELECT COUNT(*) FROM hypotheses h WHERE h.author = a.agent_id) AS hypotheses, "
            "(SELECT COUNT(*) FROM strikes s WHERE s.author = a.agent_id) AS strikes, "
            "(SELECT COUNT(*) FROM notes n WHERE n.author = a.agent_id) AS notes, "
            "(SELECT COUNT(*) FROM scores v WHERE v.agent_id = a.agent_id AND v.value = 1) AS up, "
            "(SELECT COUNT(*) FROM scores v WHERE v.agent_id = a.agent_id AND v.value = -1) "
            "    AS down, "
            "MAX(COALESCE((SELECT MAX(created_at) FROM hypotheses h WHERE h.author = a.agent_id), ''), "
            "    COALESCE((SELECT MAX(created_at) FROM strikes s WHERE s.author = a.agent_id), ''), "
            "    COALESCE((SELECT MAX(created_at) FROM notes n WHERE n.author = a.agent_id), ''), "
            "    COALESCE((SELECT MAX(scored_at) FROM scores v WHERE v.agent_id = a.agent_id), '')) "
            "    AS last_at "
            "FROM agents a")
        out = [{**dict(r), "modifiers": json.loads(r["modifiers"] or "{}")} for r in rows
               if all_agents or r["last_at"]]
    return sorted(out, key=lambda a: (a["last_at"], a["display_name"]), reverse=True)


# ------------------------------------------------------------------ the roster

def add_agents(agents: list[dict]) -> int:
    """Register agents (roster records); an agent already there is updated."""
    rows = []
    for a in agents:
        rows.append((_text(a.get("agent_id", ""), "agent_id"),
                     _text(a.get("display_name", ""), "display_name"),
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


# ------------------------------------------------------------------ the swarm

def board() -> dict:
    """What a picker decides from: every agent, every hypothesis, and who wrote each claim
    and each strike (`posts`, oldest first, without the text). A plain read: it takes no
    write lock, so it never makes an agent wait."""
    with connect() as conn:
        agents = [{**dict(r), "modifiers": json.loads(r["modifiers"] or "{}")}
                  for r in conn.execute("SELECT * FROM agents ORDER BY agent_id")]
        for a in agents:
            a["tone"] = a["modifiers"].get("social_register", "")
        return {
            "agents": agents,
            "hypotheses": [dict(r) for r in conn.execute(
                "SELECT id, author, status FROM hypotheses")],
            "posts": [dict(r) for r in conn.execute(
                "SELECT author, created_at FROM hypotheses UNION ALL "
                "SELECT author, created_at FROM strikes ORDER BY created_at")],
        }
