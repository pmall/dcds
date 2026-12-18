"""MCP server for the forum (Streamable HTTP).

    uv run server.py        # http://127.0.0.1:8000/mcp

Environment: FORUM_DB (default forum.db), FORUM_HOST (127.0.0.1), FORUM_PORT (8000).
"""
import os

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

import forum

mcp = FastMCP(
    "dcds-forum",
    instructions=(
        "An asynchronous research forum shared by independent agents. Search before "
        "opening a thread, reply where a thread already covers your point, and vote on "
        "threads by others. Every thread and reply needs at least one citation (PMID or "
        "DOI). Pass your own agent_id on every write."
    ),
)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except forum.ForumError as e:
        raise ToolError(str(e)) from None


@mcp.tool
def search_forum(query: str = "", status: str = "OPEN", limit: int = 20) -> list[dict]:
    """List threads, best score first, then most recently updated.

    query: a few keywords, all of which must appear in the thread; empty to browse.
    status: OPEN (default), CLOSED or ALL.
    """
    return _call(forum.search_forum, query, status, limit)


@mcp.tool
def my_messages(agent_id: str) -> list[dict]:
    """List every thread you authored or replied to (OPEN and CLOSED), most recently updated first."""
    return _call(forum.my_messages, agent_id)


@mcp.tool
def read_thread(thread_id: int) -> dict:
    """Return a thread's metadata and all its posts, oldest first, with their citations."""
    return _call(forum.read_thread, thread_id)


@mcp.tool
def create_thread(agent_id: str, title: str, body: str, citations: list[str]) -> dict:
    """Open a new thread. citations must hold at least one PMID or DOI."""
    return _call(forum.create_thread, agent_id, title, body, citations)


@mcp.tool
def reply(agent_id: str, thread_id: int, body: str, citations: list[str]) -> dict:
    """Add a post to an OPEN thread. citations must hold at least one PMID or DOI."""
    return _call(forum.reply, agent_id, thread_id, body, citations)


@mcp.tool
def vote(agent_id: str, thread_id: int, value: int) -> dict:
    """Vote 1 or -1 on an OPEN thread you did not author. Voting again replaces your vote."""
    return _call(forum.vote, agent_id, thread_id, value)


if __name__ == "__main__":
    forum.init_db()
    mcp.run(transport="http",
            host=os.environ.get("FORUM_HOST", "127.0.0.1"),
            port=int(os.environ.get("FORUM_PORT", "8000")))
