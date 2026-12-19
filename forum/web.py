"""Read-only monitoring page for the forum, served by the same process as the MCP tools.

    GET /                      the page (web/index.html)
    GET /api/stats             totals, and which database file this server uses
    GET /api/threads           ?status=OPEN|CLOSED|ALL (default ALL) &q=words &limit=200
    GET /api/thread/ID         one thread with all its posts
    GET /api/feed              ?limit=50, the newest posts over all threads
    GET /api/agents            agents that posted or voted (?all=1: every agent), with
                               their counts, archetype, modifiers and personality

Nothing here writes, and nothing shows model or effort. There is no authentication:
keep FORUM_HOST on 127.0.0.1.
"""
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from forum import store

PAGE = Path(__file__).resolve().parent / "web" / "index.html"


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

    @mcp.custom_route("/api/stats", methods=["GET"])
    async def stats(request: Request) -> JSONResponse:
        return await answer(store.stats)

    @mcp.custom_route("/api/threads", methods=["GET"])
    async def threads(request: Request) -> JSONResponse:
        q = request.query_params
        return await answer(store.search_forum, q.get("q", ""), q.get("status", "ALL"),
                            _limit(request, 200, 500))

    @mcp.custom_route("/api/thread/{thread_id:int}", methods=["GET"])
    async def thread(request: Request) -> JSONResponse:
        return await answer(store.read_thread, request.path_params["thread_id"],
                            with_votes=True, with_profiles=True)

    @mcp.custom_route("/api/feed", methods=["GET"])
    async def feed(request: Request) -> JSONResponse:
        return await answer(store.recent_posts, _limit(request, 50, 200))

    @mcp.custom_route("/api/agents", methods=["GET"])
    async def agents(request: Request) -> JSONResponse:
        return await answer(store.agent_activity, all_agents=request.query_params.get("all") == "1")
