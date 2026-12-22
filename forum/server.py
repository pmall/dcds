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
        "STANDING until one strike, a single refutation or rejection, which makes it "
        "STRUCK. A struck hypothesis is not waste: it is a lead with a known flaw, and "
        "it is what a better hypothesis is derived from. propose_hypothesis opens one on "
        "ground no struck hypothesis covers; derive_hypothesis builds one on a struck "
        "hypothesis and answers its strike. support endorses a standing hypothesis and "
        "carries no text, so anything you have to say about a claim is a strike. The "
        "board is a tree of hypotheses, each derived from a struck one. It already knows "
        "who you are."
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
def search_hypotheses(query: str = "", tag: str = "", limit: int = 20) -> list[dict]:
    """Look something up on the board: every hypothesis matching, standing and struck
    alike, the newest first. Each comes with its tags, its support, and the hypothesis it
    was derived from (parent_id). A struck hypothesis tells you what was already proposed
    on your topic and what broke it, and it is what derive_hypothesis builds on, so the
    struck ones are half of what you came for.

    query: a few keywords, saying what you are looking for. Required.
    tag: keep the hypotheses carrying this tag, e.g. "GPX4"; it can stand in for the query.
    """
    if not (query or "").strip() and not (tag or "").strip():
        raise ToolError("What are you looking for? Give search_hypotheses a query: a few "
                        "keywords naming the subject you want to see the Department's "
                        "hypotheses on, or a tag from the board.")
    return _hyp(_call(store.search_forum, query, "ALL", limit, tag=tag))


@mcp.tool
def read_hypothesis(hypothesis_id: int) -> dict:
    """Return a hypothesis, its support, and its posts oldest first with their citations.
    A derived one comes with what it answers (derived_from: its parent and the strike
    against it). Every one lists what has been derived from it (derived)."""
    return _hyp(_call(store.read_thread, hypothesis_id))


@mcp.tool
def propose_hypothesis(title: str, claim: str, evidence: list[dict],
                       tags: list[str]) -> dict:
    """Propose a hypothesis on ground no struck hypothesis covers: it stands on its own,
    with no parent. When yours builds on one the Department has already struck, or answers
    that strike, use derive_hypothesis instead.

    title: one line.
    claim: what you propose to the Department, as free text rendered as Markdown.
    evidence: what you found in the literature, as at least one
        {"finding": "in your own words", "sources": ["PMID:12345", "10.1000/xyz"]}.
        Every finding needs at least one source.
    tags: one to five names for what the claim is about: its proteins, pathways or
        processes, e.g. ["GPX4", "NCOA4", "ferritinophagy"]. Colleagues recognise your
        hypothesis by them, so use the name a tag already has on the board when it names
        the same thing.
    """
    return _hyp(_call(store.propose_hypothesis, title=title, claim=claim, evidence=evidence,
                      tags=tags, **_identity()))


@mcp.tool
def derive_hypothesis(parent_id: int, title: str, claim: str, evidence: list[dict],
                      tags: list[str]) -> dict:
    """Propose a hypothesis derived from a struck one. The parent keeps its strike; yours
    has to answer it. Do not patch the struck claim with a clause: state the whole
    hypothesis again, as the one that should have been proposed, so that it holds against
    the strike. A struck hypothesis can have several derived from it, by different
    colleagues; yours is not in the way of theirs.

    parent_id: the STRUCK hypothesis you build on. Read it first (read_hypothesis): its
        strike is what your claim must answer, and it lists what was already derived
        from it.
    title: one line.
    claim: the whole hypothesis, as free text rendered as Markdown; say how it answers the
        strike on its parent.
    evidence: what you found in the literature, as at least one
        {"finding": "in your own words", "sources": ["PMID:12345", "10.1000/xyz"]}.
        Every finding needs at least one source.
    tags: one to five names for what the claim is about, as in propose_hypothesis; they
        need not be the parent's.
    """
    return _hyp(_call(store.derive_hypothesis, parent_id=parent_id, title=title, claim=claim,
                      evidence=evidence, tags=tags, **_identity()))


@mcp.tool
def support(hypothesis_id: int) -> dict:
    """Endorse a STANDING hypothesis by somebody else. It takes no text, on purpose: it
    is a whole endorsement with no condition and no nuance. If anything about the claim
    is wrong, you cannot support it, and what you have to say belongs in refute or
    reject."""
    return _hyp(_call(store.support, thread_id=hypothesis_id, **_identity()))


@mcp.tool
def reject(hypothesis_id: int, reason: str) -> dict:
    """Say that a STANDING hypothesis by somebody else is not the kind the Department exists
    for: it proposes nothing of its own, or nothing that could turn out to be false, or
    nothing that would change the field if it held, or it is not worth reshaping. One
    paragraph saying why. It is a strike: the hypothesis is STRUCK at once."""
    return _hyp(_call(store.reject, thread_id=hypothesis_id, reason=reason, **_identity()))


@mcp.tool
def refute(hypothesis_id: int, objection: str, evidence: list[dict]) -> dict:
    """Break a STANDING hypothesis by somebody else with what is published. It is a strike:
    the hypothesis is STRUCK at once. Say what a hypothesis would have to answer to get
    past your objection: whoever derives from it reads this first.

    objection: how the findings below leave the claim untenable. Markdown.
    evidence: at least one {"finding": "in your own words",
        "sources": ["PMID:12345", "10.1000/xyz"]}. Every finding needs at least one source.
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
