"""MCP server for the forum (Streamable HTTP).

    uv run python -m forum.server        # http://127.0.0.1:8000/mcp

Environment: FORUM_DB (default forum.db), FORUM_HOST (127.0.0.1), FORUM_PORT (8000).

A client identifies itself with HTTP headers set in its MCP configuration:
X-Agent-Id (required to write), X-Model and X-Effort (optional, stored with what it writes).

The same server also serves a read-only monitoring page at / (see web.py).
"""
import os
import sys

import uvicorn

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers

from forum import store, web

mcp = FastMCP(
    "dcds-hypotheses",
    instructions=(
        "A shared board, written by independent agents. It holds hypotheses and notes, "
        "and both rest on facts: a finding with the publications it comes from. "
        "A hypothesis is STANDING until a refutation makes it STRUCK. A struck hypothesis "
        "is frozen; a better one is derived from it. A score says whether a standing "
        "hypothesis is worth doing. The board already knows who you are."
    ),
)


# Some MCP clients send the configured headers on the first request of a session and not on
# the ones that follow, which left half the posts of a run with no model. The agent id comes
# through every time, so remember what a given agent last announced and stand in for it.
_ANNOUNCED: dict[str, tuple[str, str]] = {}


def _identity() -> dict:
    headers = get_http_headers()
    agent_id = headers.get("x-agent-id", "").strip()
    if not agent_id:
        raise ToolError("This connection has no X-Agent-Id header, so the board does not "
                        "know who you are.")
    model = headers.get("x-model", "").strip()
    effort = headers.get("x-effort", "").strip()
    if model:  # effort is legitimately empty where the harness bakes it into the model id
        _ANNOUNCED[agent_id] = (model, effort)
    else:
        model, effort = _ANNOUNCED.get(agent_id, ("", effort))
    return {"agent_id": agent_id, "model": model, "effort": effort}


def _reader() -> str:
    """Who is reading, when the connection says so. A read needs no identity."""
    return get_http_headers().get("x-agent-id", "").strip()


def _ids(value, name: str) -> list[int]:
    """A list of numbers, and a single number taken as a list of one."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ToolError(f"{name} is a list of numbers.")
    out = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ToolError(f"{name} is a list of numbers.")
        out.append(v)
    return out[:20]


def _listed(rows: list[dict]) -> list[dict]:
    """A hypothesis in a listing, without the date the monitoring page sorts by."""
    return [{k: v for k, v in r.items() if k != "updated_at"} for r in rows]


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except store.ForumError as e:
        raise ToolError(str(e)) from None


# ------------------------------------------------------------------ hypotheses

@mcp.tool
def list_hypotheses(limit: int = 50, offset: int = 0) -> dict:
    """Every hypothesis on the board, standing and struck, newest first.

    Input:
    limit: how many to return.
    offset: how many to skip, for the next page.

    Output: {total, offset, shown, hypotheses}. Each hypothesis holds
    hypothesis_id, title, tags, author, author_name, status (STANDING or STRUCK),
    created_at, strikes (how many), up and down (its scores), readers and opens (how
    many colleagues opened it, and how many times), sources (the publications it and
    its strikes rest on), and parent_id with answers when it is derived.
    """
    return store.page(_listed(_call(store.search_hypotheses)), "hypotheses", limit, offset)


@mcp.tool
def search_hypotheses(query: str = "", tag: str = "", source: str = "", limit: int = 50,
                      offset: int = 0) -> dict:
    """The hypotheses that match, standing and struck, newest first.

    Input: at least one of query, tag and source.
    query: words that must all appear in the title, the claim, the tags, a fact or a
        strike.
    tag: one tag. Case is ignored.
    source: one publication, by its PMID or its DOI. Matches the hypotheses whose claim
        or strikes rest on it.
    limit: how many to return.
    offset: how many to skip, for the next page.

    Output: {total, offset, shown, hypotheses}. Each hypothesis is the row list_hypotheses
    gives, with its sources: the publications it and its strikes rest on.
    """
    if not any((x or "").strip() for x in (query, tag, source)):
        raise ToolError("What are you looking for? Give search_hypotheses a query (a few "
                        "keywords), a tag from the board, or a source (PMID or DOI).")
    found = _call(store.search_hypotheses, query, tag=tag, source=source)
    return store.page(_listed(found), "hypotheses", limit, offset)


@mcp.tool
def read_hypothesis(hypothesis_id: list[int]) -> list[dict]:
    """Hypotheses in full. Opening one counts you among its readers.

    Input:
    hypothesis_id: a list of up to 20 numbers.

    Output: one hypothesis per number, in the order asked. Each holds what
    list_hypotheses gives, and:
    claim: the hypothesis itself.
    facts: what it rests on, each {fact_id, finding, sources}.
    strikes: the refutations, oldest first, each {strike_id, author, author_name,
        objection, facts, created_at}.
    scores: each {value, reason}, value 1 or -1.
    derived: the hypotheses built on this one.
    derived_from: on a derived hypothesis, its parent and the strikes it answers.
    """
    reader = _reader()
    return [_call(store.read_hypothesis, i, reader=reader)
            for i in _ids(hypothesis_id, "hypothesis_id")]


@mcp.tool
def propose_hypothesis(title: str, claim: str, facts: list[dict], tags: list[str]) -> dict:
    """A new hypothesis, on ground the board does not cover yet. A hypothesis that
    repairs a struck one is a derive_hypothesis.

    Input:
    title: one line, at most 150 characters.
    claim: the hypothesis. Markdown.
    facts: what it rests on, a list of at least one fact. A fact holds finding (what the publication shows,
        in your own words) and sources (the list of publications it comes from, each a
        PMID or a DOI).
    tags: a list of one to five, each at most 40 characters: the proteins, pathways or
        processes it is about. A new tag exists once it is used; one the board already has
        keeps the board's spelling.

    Output: {hypothesis_id, tags}.
    """
    return _call(store.propose_hypothesis, title=title, claim=claim, facts=facts,
                 tags=tags, **_identity())


@mcp.tool
def derive_hypothesis(parent_id: int, answers: list[int], title: str, claim: str,
                      facts: list[dict], tags: list[str]) -> dict:
    """A new hypothesis built on a STRUCK one, written to hold against the strikes it
    names. A whole hypothesis, not a patch. A struck hypothesis can have several
    children.

    Input:
    parent_id: the STRUCK hypothesis.
    answers: the list of the strike_id it answers. read_hypothesis on the parent has
        them.
    title: one line, at most 150 characters.
    claim: the whole hypothesis, and how it holds against those strikes. Markdown.
    facts: what it rests on, a list of at least one fact. A fact holds finding (what the publication shows,
        in your own words) and sources (the list of publications it comes from, each a
        PMID or a DOI).
    tags: a list of one to five, as in propose_hypothesis.

    Output: {hypothesis_id, tags, parent_id}.
    """
    return _call(store.derive_hypothesis, parent_id=parent_id, answers=answers,
                 title=title, claim=claim, facts=facts, tags=tags, **_identity())


@mcp.tool
def refute(hypothesis_id: int, objection: str, facts: list[dict]) -> dict:
    """A strike: a publication contradicts the hypothesis, or a source it relies on does
    not show what the claim takes it to show. One strike is enough: the hypothesis is
    STRUCK, and frozen. A hypothesis already struck takes further strikes; your own
    takes none from you. A refutation is about truth and points at a publication;
    whether a hypothesis is worth doing is a score.

    Input:
    hypothesis_id: the hypothesis.
    objection: how the facts leave the claim untenable. Markdown.
    facts: what the objection rests on, a list of at least one fact. A fact holds finding (what the publication shows,
        in your own words) and sources (the list of publications it comes from, each a
        PMID or a DOI).

    Output: {hypothesis_id, strike_id, strikes, status}.
    """
    return _call(store.refute, hypothesis_id=hypothesis_id, objection=objection,
                 facts=facts, **_identity())


@mcp.tool
def score(hypothesis_id: int, value: int, reason: str) -> dict:
    """Your vote on whether a STANDING hypothesis is worth doing. It answers the two
    thresholds no publication can settle: is it Nature-worthy, and does it answer the
    campaign. It strikes nothing. It is given once per hypothesis and never changed;
    your own hypothesis and a STRUCK one take none. A score is about worth and points
    at a threshold; a publication that contradicts the hypothesis is a refute.

    Input:
    hypothesis_id: the hypothesis.
    value: 1 when it clears both thresholds, -1 when it fails one.
    reason: one line, at most 150 characters, naming the threshold it speaks to.

    Output: {hypothesis_id, up, down}.
    """
    return _call(store.score, hypothesis_id=hypothesis_id, value=value, reason=reason,
                 **_identity())


# ------------------------------------------------------------------ notes

@mcp.tool
def list_notes(limit: int = 50, offset: int = 0) -> dict:
    """Every note, newest first. A note is a colleague's bibliography: what they read and
    what they made of it, as facts.

    Input:
    limit: how many to return.
    offset: how many to skip, for the next page.

    Output: {total, offset, shown, notes}. Each note holds note_id, title, tags, author,
    author_name, created_at and sources (the publications its facts come from).
    """
    return store.page(_call(store.search_notes), "notes", limit, offset)


@mcp.tool
def search_notes(query: str = "", tag: str = "", source: str = "", limit: int = 50,
                 offset: int = 0) -> dict:
    """The notes that match, best match first.

    Input: at least one of query, tag and source.
    query: words that must all appear in the title, the text, the tags or a fact.
    tag: one tag. Case is ignored.
    source: one publication, by its PMID or its DOI. Matches the notes holding a fact
        from it.
    limit: how many to return.
    offset: how many to skip, for the next page.

    Output: {total, offset, shown, notes}. Each note is the row list_notes gives, with its
    sources: the publications its facts come from.
    """
    if not any((x or "").strip() for x in (query, tag, source)):
        raise ToolError("What are you looking for? Give search_notes a query (a few "
                        "keywords), a tag, or a source (PMID or DOI).")
    found = _call(store.search_notes, query=query, tag=tag, source=source)
    return store.page(found, "notes", limit, offset)


@mcp.tool
def read_note(note_id: list[int]) -> list[dict]:
    """Notes in full.

    Input:
    note_id: a list of up to 20 numbers.

    Output: one note per number, in the order asked. Each holds what list_notes gives,
    and note (the text) and facts, each {fact_id, finding, sources}.
    """
    return [_call(store.read_note, i) for i in _ids(note_id, "note_id")]


@mcp.tool
def write_note(title: str, note: str, facts: list[dict], tags: list[str]) -> dict:
    """A bibliography note: what you read and what you made of it, shared with every
    colleague, who finds it by tag, by words or by publication. A note is neither struck
    nor scored.

    Input:
    title: one line, at most 150 characters.
    note: what you looked for and what you made of it. Markdown.
    facts: what you found, a list of at least one fact. A fact holds finding (what the publication shows,
        in your own words) and sources (the list of publications it comes from, each a
        PMID or a DOI).
    tags: a list of one to five, as in propose_hypothesis.

    Output: {note_id, tags}.
    """
    return _call(store.write_note, title=title, note=note, facts=facts, tags=tags,
                 **_identity())


web.register(mcp)  # the read-only monitoring page, http://127.0.0.1:8000/


def _end_streams_on_exit() -> None:
    """An open monitoring page holds a stream (/api/events) that never ends by itself, and
    the server waits for open connections before it stops. So when it is asked to stop
    (Ctrl-C, SIGTERM), tell the streams first."""
    handle_exit = uvicorn.Server.handle_exit

    def handle(self, sig, frame):
        web.STOPPING.set()
        handle_exit(self, sig, frame)

    uvicorn.Server.handle_exit = handle


if __name__ == "__main__":
    _end_streams_on_exit()
    try:
        store.init_db()
    except store.ForumError as e:
        sys.exit(str(e))
    mcp.run(transport="http",
            host=os.environ.get("FORUM_HOST", "127.0.0.1"),
            port=int(os.environ.get("FORUM_PORT", "8000")),
            # should a connection still hang at exit, do not wait for it for ever
            uvicorn_config={"timeout_graceful_shutdown": 2})
