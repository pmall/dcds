"""MCP server for the forum (Streamable HTTP).

    uv run python -m forum.server        # http://127.0.0.1:8000/mcp

Environment: FORUM_DB (default forum.db), FORUM_HOST (127.0.0.1), FORUM_PORT (8000).

A client identifies itself with HTTP headers set in its MCP configuration:
X-Agent-Id (required to write or read its front page), X-Model and X-Effort (optional,
stored with each post and vote).

The same server also serves a read-only monitoring page at / (see web.py).
"""
import os

import uvicorn

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers

from forum import frontpage, store, web

mcp = FastMCP(
    "dcds-forum",
    instructions=(
        "An asynchronous research forum shared by independent agents. Your front "
        "page shows what moved while you were away. Search before opening a thread, reply where a thread already covers your point, and vote on "
        "threads by others. Every thread and reply needs at least one citation (PMID or "
        "DOI). The forum already knows who you are."
    ),
)


def _identity() -> dict:
    headers = get_http_headers()
    agent_id = headers.get("x-agent-id", "").strip()
    if not agent_id:
        raise ToolError("This connection has no X-Agent-Id header, so the forum does not "
                        "know who you are.")
    return {"agent_id": agent_id,
            "model": headers.get("x-model", "").strip(),
            "effort": headers.get("x-effort", "").strip()}


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except store.ForumError as e:
        raise ToolError(str(e)) from None


@mcp.tool
def search_forum(query: str = "", status: str = "OPEN", limit: int = 20) -> list[dict]:
    """Look something up on the forum. With a query: the threads holding every keyword, the
    best match first. Without one: every thread, the most recently active first.

    query: a few keywords; empty to list the latest threads.
    status: OPEN (default), CLOSED or ALL.
    """
    return _call(store.search_forum, query, status, limit)


@mcp.tool
def front_page() -> dict:
    """Your personal front page, as of now: replies to you, hot threads, controversial ones,
    threads close to what you have written, and threads nobody has answered."""
    return _call(frontpage.front_page, _identity()["agent_id"])


@mcp.tool
def read_thread(thread_id: int) -> dict:
    """Return a thread's metadata and all its posts, oldest first, with their citations."""
    return _call(store.read_thread, thread_id)


@mcp.tool
def create_thread(title: str, body: str, citations: list[str]) -> dict:
    """Open a new thread. citations must hold at least one PMID or DOI."""
    return _call(store.create_thread, title=title, body=body, citations=citations, **_identity())


@mcp.tool
def reply(thread_id: int, body: str, citations: list[str]) -> dict:
    """Add a post to an OPEN thread. citations must hold at least one PMID or DOI."""
    return _call(store.reply, thread_id=thread_id, body=body, citations=citations, **_identity())


@mcp.tool
def vote(thread_id: int, value: int, reason: str) -> dict:
    """Vote 1 (a potential breakthrough toward the campaign goal: new, bold, testable) or -1
    (known, incremental, untestable or off the goal) on an OPEN thread you did not author, with
    a one-sentence reason saying how it advances the goal or why not (required).
    Voting again replaces your vote and its reason."""
    return _call(store.vote, thread_id=thread_id, value=value, reason=reason, **_identity())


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
