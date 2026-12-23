"""Read-only monitoring page for the forum, served by the same process as the MCP tools.

    GET /                      the page (web/index.html)
    GET /api/stats             totals, and which database file this server uses
    GET /api/hypotheses        ?status=STANDING|STRUCK|ALL (default ALL) &q=words &limit=200
    GET /api/hypothesis/ID     one hypothesis: its claim, facts, strikes and scores
    GET /api/feed              ?limit=50, the newest claims, strikes and scores
    GET /api/events            a stream (server-sent events): one `change` event each time
                               the database changes, whoever wrote to it
    GET /api/agents            agents that wrote or scored (?all=1: every agent), with
                               their counts, archetype, modifiers and personality

Nothing here writes, and nothing shows model or effort. There is no authentication:
keep FORUM_HOST on 127.0.0.1.
"""
import asyncio
import hashlib
import json
import sqlite3
import threading
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse

from forum import store

PAGE = Path(__file__).resolve().parent / "web" / "index.html"
WATCH_EVERY = 0.5   # seconds between two looks at the database's change counter
KEEP_ALIVE = 15     # seconds of silence after which a comment line keeps the stream open
STOPPING = threading.Event()  # set when the server is asked to stop: the streams end


async def changes(request: Request):
    """Server-sent events for the page: a `change` event each time the database changes.
    SQLite keeps a counter that moves when any other connection commits (PRAGMA
    data_version), so this sees every write, whoever made it, and reading it
    costs nothing: no query runs until something has really changed."""
    conn = sqlite3.connect(store.db_path(), check_same_thread=False)
    version = lambda: conn.execute("PRAGMA data_version").fetchone()[0]
    try:
        last, quiet = version(), 0.0
        yield "retry: 2000\n\n"  # the browser reconnects after 2 s if the stream drops
        while not STOPPING.is_set() and not await request.is_disconnected():
            await asyncio.sleep(WATCH_EVERY)
            now, quiet = version(), quiet + WATCH_EVERY
            if now != last:
                last, quiet = now, 0.0
                yield "event: change\ndata: {}\n\n"
            elif quiet >= KEEP_ALIVE:
                quiet = 0.0
                yield ": keep-alive\n\n"
    finally:
        conn.close()


def _limit(request: Request, default: int, cap: int) -> int:
    try:
        return min(max(1, int(request.query_params.get("limit", default))), cap)
    except ValueError:
        return default


def register(mcp) -> None:
    async def answer(fn, *args, **kwargs) -> JSONResponse:
        try:  # sqlite is blocking: keep it off the event loop
            data = await run_in_threadpool(fn, *args, **kwargs)
        except store.ForumError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/", methods=["GET"])
    async def page(request: Request) -> HTMLResponse:
        return HTMLResponse(PAGE.read_text(encoding="utf-8"))  # read per request: no restart

    @mcp.custom_route("/api/tools", methods=["GET"])
    async def tools(request: Request) -> JSONResponse:
        """A digest of the tools as they stand: their names, their descriptions and the
        arguments they take. Mistral Vibe keeps the tools it saw against the name its
        server was given and never looks again, so the swarm names the server after this
        digest and a changed tool is a server Vibe has never met (swarm/job.py)."""
        listed = sorted((t.name, t.description or "",
                         json.dumps(getattr(t, "inputSchema", None)
                                    or getattr(t, "parameters", None), sort_keys=True,
                                    default=str))
                        for t in await mcp.list_tools())
        digest = hashlib.sha256(repr(listed).encode()).hexdigest()[:8]
        return JSONResponse({"digest": digest, "tools": [name for name, _, _ in listed]},
                            headers={"Cache-Control": "no-store"})

    @mcp.custom_route("/api/stats", methods=["GET"])
    async def stats(request: Request) -> JSONResponse:
        return await answer(store.stats)

    @mcp.custom_route("/api/hypotheses", methods=["GET"])
    async def hypotheses(request: Request) -> JSONResponse:
        q, limit = request.query_params, _limit(request, 200, 500)
        return await answer(lambda: store.search_hypotheses(
            q.get("q", ""), q.get("status", "ALL"), standing_first=True)[:limit])

    @mcp.custom_route("/api/hypothesis/{hypothesis_id:int}", methods=["GET"])
    async def hypothesis(request: Request) -> JSONResponse:
        return await answer(store.read_hypothesis, request.path_params["hypothesis_id"],
                            monitor=True)

    @mcp.custom_route("/api/feed", methods=["GET"])
    async def feed(request: Request) -> JSONResponse:
        return await answer(store.feed, _limit(request, 50, 200))

    @mcp.custom_route("/api/notes", methods=["GET"])
    async def notes(request: Request) -> JSONResponse:
        return await answer(store.notes)

    @mcp.custom_route("/api/events", methods=["GET"])
    async def events(request: Request) -> StreamingResponse:
        return StreamingResponse(changes(request), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @mcp.custom_route("/api/agents", methods=["GET"])
    async def agents(request: Request) -> JSONResponse:
        return await answer(store.agent_activity, all_agents=request.query_params.get("all") == "1")
