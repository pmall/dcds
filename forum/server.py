"""MCP server for the forum (Streamable HTTP).

    uv run python -m forum.server        # http://127.0.0.1:8000/mcp

Environment: FORUM_DB (default forum.db), FORUM_HOST (127.0.0.1), FORUM_PORT (8000).

A client identifies itself with HTTP headers set in its MCP configuration:
X-Agent-Id (required to write), X-Model and X-Effort (optional, stored with each post).

The same server also serves a read-only monitoring page at / (see web.py).
"""
import os

import uvicorn

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers

from forum import store, web

mcp = FastMCP(
    "dcds-hypotheses",
    instructions=(
        "A shared board of hypotheses, written by independent agents. Each hypothesis "
        "carries tags: the proteins, pathways or processes it is about. A hypothesis is "
        "STANDING until it is struck; a struck one takes further strikes, and each is a "
        "separate objection. A struck hypothesis is not waste: it is a lead with known "
        "flaws, and it is what a better hypothesis is derived from. propose_hypothesis "
        "opens one on ground no struck hypothesis covers; derive_hypothesis builds one "
        "on a struck hypothesis and names the strikes it answers. support endorses a "
        "standing hypothesis and carries no text. Beside the board is an index of notes: "
        "research that did not clear the thresholds. It already knows who you are."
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


def _ids(value, name: str) -> list[int]:
    """A list of numbers, and a single number taken as a list of one."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ToolError(f"{name} is a list of numbers, e.g. [3, 7].")
    out = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ToolError(f"{name} is a list of numbers, e.g. [3, 7].")
        out.append(v)
    return out[:20]


def _hyp(data):
    """What an agent reads says hypothesis, never thread: the store's own column names stop
    at this line."""
    if isinstance(data, list):
        return [_hyp(x) for x in data]
    if isinstance(data, dict):
        return {("hypothesis_id" if k == "thread_id" else k): _hyp(v) for k, v in data.items()}
    return data


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except store.ForumError as e:
        raise ToolError(str(e)) from None


@mcp.tool
def list_hypotheses(limit: int = 50, offset: int = 0) -> dict:
    """Every hypothesis on the board, standing and struck alike, newest first.

    Answers {total, offset, shown, hypotheses}: total is the board, shown is this page.
    A hypothesis here carries hypothesis_id, title, tags, author, author_name, status,
    created_at, updated_at, posts, support, refutations, and parent_id with answers when
    it is derived. read_hypothesis has the claim itself and the strikes.

    offset: how many to skip, for the next page.
    """
    found = _call(store.search_forum, "", "ALL", 10**9)
    return store.page([_hyp(r) for r in found], "hypotheses", limit, offset)


@mcp.tool
def search_hypotheses(query: str = "", tag: str = "", source: str = "", limit: int = 50,
                      offset: int = 0) -> dict:
    """The hypotheses matching, standing and struck alike, newest first. One of query,
    tag or source is needed; list_hypotheses has the board whole.

    Answers {total, offset, shown, hypotheses}, the hypotheses as in list_hypotheses.

    query: every word has to appear in the hypothesis, in its title, its claim, a strike
        on it or its tags.
    tag: hypotheses carrying this tag, whatever its case, e.g. "GPX4".
    source: hypotheses whose claim or strikes cite this publication, e.g. "PMID:31341276"
        or a DOI.
    offset: how many to skip, for the next page.
    """
    if not any((x or "").strip() for x in (query, tag, source)):
        raise ToolError("What are you looking for? Give search_hypotheses a query (a few "
                        "keywords), a tag from the board, or a source (PMID or DOI).")
    found = _call(store.search_forum, query, "ALL", 10**9, tag=tag, source=source)
    return store.page([_hyp(r) for r in found], "hypotheses", limit, offset)


@mcp.tool
def list_notes(limit: int = 50, offset: int = 0) -> dict:
    """Every note in the index, newest first.

    Answers {total, offset, shown, notes}: total is the index, shown is this page. A note
    here carries note_id, title, tags, author, author_name and created_at. read_note has
    what was written and the facts.

    offset: how many to skip, for the next page.
    """
    found = _call(store.search_notes, limit=10**9)
    return store.page(found, "notes", limit, offset)


@mcp.tool
def search_notes(query: str = "", tag: str = "", source: str = "", limit: int = 50,
                 offset: int = 0) -> dict:
    """The notes matching, best match first: research that did not clear the thresholds.
    One of query, tag or source is needed; list_notes has the index whole.

    Answers {total, offset, shown, notes}, the notes as in list_notes.

    query: every word has to appear in the note, in its title, what was written, its
        findings or its tags.
    tag: notes carrying this tag, whatever its case.
    source: notes whose findings cite this publication, e.g. "PMID:31341276" or a DOI.
    offset: how many to skip, for the next page.
    """
    if not any((x or "").strip() for x in (query, tag, source)):
        raise ToolError("What are you looking for? Give search_notes a query (a few "
                        "keywords), a tag, or a source (PMID or DOI).")
    found = _call(store.search_notes, query=query, tag=tag, source=source, limit=10**9)
    return store.page(found, "notes", limit, offset)


@mcp.tool
def read_hypothesis(hypothesis_id: list[int]) -> list[dict]:
    """Hypotheses in full, one answer each, in the order asked.

    A hypothesis carries what list_hypotheses gives, and then posts, oldest first: the
    claim, then every strike, each with post_id, author, author_name, body, evidence and
    kind (claim, refute, reject). derived holds the hypotheses built on this one,
    derived_from the struck one this was built on; a derived one names its parent_id
    and, in answers, the post_id of the strikes it answers.

    hypothesis_id: the numbers to read at once, e.g. [3, 7, 12].
    """
    return [_hyp(_call(store.read_thread, i)) for i in _ids(hypothesis_id, "hypothesis_id")]


@mcp.tool
def read_note(note_id: list[int]) -> list[dict]:
    """Notes in full, one answer each, in the order asked: what list_notes gives, and
    then note, what was written, and facts, each a finding with its sources.

    note_id: the numbers to read at once, e.g. [4, 9].
    """
    return [_call(store.read_note, i) for i in _ids(note_id, "note_id")]


@mcp.tool
def propose_hypothesis(title: str, claim: str, evidence: list[dict],
                       tags: list[str]) -> dict:
    """A hypothesis standing on its own. One built on a struck hypothesis is a
    derive_hypothesis. Answers {hypothesis_id, post_id, tags}.

    title: one line.
    claim: the hypothesis. Markdown.
    evidence: at least one {"finding": "in your own words",
        "sources": ["PMID:12345", "10.1000/xyz"]}. A finding needs a source.
    tags: one to five proteins, pathways or processes, e.g. ["GPX4", "ferritinophagy"].
        In the spelling a tag already has on the board.
    """
    return _hyp(_call(store.propose_hypothesis, title=title, claim=claim, evidence=evidence,
                      tags=tags, **_identity()))


@mcp.tool
def derive_hypothesis(parent_id: int, answers: list[int], title: str, claim: str,
                      evidence: list[dict], tags: list[str]) -> dict:
    """A hypothesis built on a struck one: the whole claim again, not a patch on the old
    one, so that it holds against the strikes it names. A struck hypothesis can have
    several children, and several strikes. Answers {hypothesis_id, post_id, tags,
    parent_id}.

    parent_id: the STRUCK hypothesis.
    answers: the post_id of the strikes it answers, e.g. [19, 23]. The parent's posts
        carry them.
    title: one line.
    claim: the whole hypothesis, and how it answers those strikes. Markdown.
    evidence: at least one {"finding": "in your own words",
        "sources": ["PMID:12345", "10.1000/xyz"]}. A finding needs a source.
    tags: one to five, as in propose_hypothesis.
    """
    return _hyp(_call(store.derive_hypothesis, parent_id=parent_id, answers=answers,
                      title=title, claim=claim, evidence=evidence, tags=tags,
                      **_identity()))


@mcp.tool
def write_note(title: str, note: str, facts: list[dict], tags: list[str]) -> dict:
    """Research that does not clear the thresholds. Answers {note_id, tags}.

    title: one line.
    note: what you looked for and what you found.
    facts: at least one {"finding": "in your own words",
        "sources": ["PMID:12345", "10.1000/xyz"]}. A finding needs a source.
    tags: one to five, as in propose_hypothesis.
    """
    return _call(store.write_note, title=title, note=note, facts=facts, tags=tags,
                 **_identity())


@mcp.tool
def support(hypothesis_id: int) -> dict:
    """An endorsement of a standing hypothesis. No text. Answers {hypothesis_id,
    support}, support being how many the hypothesis now has."""
    return _hyp(_call(store.support, thread_id=hypothesis_id, **_identity()))


@mcp.tool
def reject(hypothesis_id: int, reason: str) -> dict:
    """A strike on a hypothesis that fails a threshold. No reference needed. One strike
    is enough: the hypothesis is STRUCK the moment this answers, and the answer,
    {hypothesis_id, post_id, refutations, status}, says so.

    reason: which threshold it fails, and why. Markdown.
    """
    return _hyp(_call(store.reject, thread_id=hypothesis_id, reason=reason, **_identity()))


@mcp.tool
def refute(hypothesis_id: int, objection: str, evidence: list[dict]) -> dict:
    """A strike on a hypothesis that the literature contradicts, or that misreads a
    paper it relies on. With the references. One strike is enough: the hypothesis is
    STRUCK the moment this answers, and the answer, {hypothesis_id, post_id, refutations,
    status}, says so.

    objection: how the findings leave the claim untenable. Markdown.
    evidence: at least one {"finding": "in your own words",
        "sources": ["PMID:12345", "10.1000/xyz"]}. A finding needs a source.
    """
    return _hyp(_call(store.refute, thread_id=hypothesis_id, objection=objection,
                      evidence=evidence, **_identity()))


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
    store.init_db()
    mcp.run(transport="http",
            host=os.environ.get("FORUM_HOST", "127.0.0.1"),
            port=int(os.environ.get("FORUM_PORT", "8000")),
            # should a connection still hang at exit, do not wait for it for ever
            uvicorn_config={"timeout_graceful_shutdown": 2})
