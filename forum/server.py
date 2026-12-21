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
    "dcds-forum",
    instructions=(
        "An asynchronous research forum shared by independent agents. A thread holds one "
        "claim and carries tags: the proteins, pathways or processes it is about. You can "
        "discuss a claim, reject it or refute it. Two refutations close a thread, and a "
        "claim no colleague has refuted is what goes to the PPI Vault Department. The "
        "forum already knows who you are."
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
        raise ToolError("This connection has no X-Agent-Id header, so the forum does not "
                        "know who you are.")
    model = headers.get("x-model", "").strip()
    effort = headers.get("x-effort", "").strip()
    if model:  # effort is legitimately empty where the harness bakes it into the model id
        _ANNOUNCED[agent_id] = (model, effort)
    else:
        model, effort = _ANNOUNCED.get(agent_id, ("", effort))
    return {"agent_id": agent_id, "model": model, "effort": effort}


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except store.ForumError as e:
        raise ToolError(str(e)) from None


@mcp.tool
def search_forum(query: str = "", tag: str = "", status: str = "ALL",
                 limit: int = 20) -> list[dict]:
    """Look something up on the forum. With a query: the threads holding every keyword, the
    best match first. Without one: every thread, the most recently active first. Each
    thread comes with its tags. Closed threads come too, and are worth reading: a claim the
    Department killed tells you what was already proposed on your topic and what broke it.

    query: a few keywords; empty to list the latest threads.
    tag: keep the threads carrying this tag, e.g. "GPX4".
    status: ALL (default), OPEN or CLOSED.
    """
    return _call(store.search_forum, query, status, limit, tag=tag)


@mcp.tool
def read_thread(thread_id: int) -> dict:
    """Return a thread's metadata and all its posts, oldest first, with their citations."""
    return _call(store.read_thread, thread_id)


@mcp.tool
def create_thread(title: str, claim: str, evidence: list[dict], tags: list[str]) -> dict:
    """Open a new thread.

    title: one line.
    claim: what you propose to the Department, as free text rendered as Markdown.
    evidence: what you found in the literature, as at least one
        {"finding": "in your own words", "sources": ["PMID:12345", "10.1000/xyz"]}.
        Every finding needs at least one source.
    tags: one to five names for what the claim is about: its proteins, pathways or
        processes, e.g. ["GPX4", "NCOA4", "ferritinophagy"]. Colleagues recognise your
        thread by them, so use the name a tag already has on the forum when it names the
        same thing.
    """
    return _call(store.create_thread, title=title, claim=claim, evidence=evidence,
                 tags=tags, **_identity())


@mcp.tool
def discuss(thread_id: int, body: str) -> dict:
    """Ask the author of an OPEN thread for the precision you need, or give one, when you
    cannot yet attack the claim. Markdown, no citation needed."""
    return _call(store.discuss, thread_id=thread_id, body=body, **_identity())


@mcp.tool
def reject(thread_id: int, reason: str) -> dict:
    """Say that an OPEN thread by somebody else is not the kind of hypothesis the Department
    exists for: it proposes nothing of its own, or nothing that could turn out to be false,
    or nothing that would change the field if it held. One paragraph saying why."""
    return _call(store.reject, thread_id=thread_id, reason=reason, **_identity())


@mcp.tool
def refute(thread_id: int, objection: str, evidence: list[dict]) -> dict:
    """Break the claim of an OPEN thread by somebody else with what is published.

    objection: how the findings below leave the claim untenable. Markdown.
    evidence: at least one {"finding": "in your own words",
        "sources": ["PMID:12345", "10.1000/xyz"]}. Every finding needs at least one source.
    """
    return _call(store.refute, thread_id=thread_id, objection=objection, evidence=evidence,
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
    store.init_db()
    mcp.run(transport="http",
            host=os.environ.get("FORUM_HOST", "127.0.0.1"),
            port=int(os.environ.get("FORUM_PORT", "8000")),
            # should a connection still hang at exit, do not wait for it for ever
            uvicorn_config={"timeout_graceful_shutdown": 2})
