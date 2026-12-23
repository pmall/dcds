"""A job: one agent session, from start to end. It is self-contained: it

1. picks its agent (the campaign's picker, see pickers/) and takes it into the room,
2. builds that agent's prompt,
3. runs the session in the campaign's harness (see harnesses/),
4. lets the agent out of the room and returns a summary.

The scheduler only calls `run_job`; it knows none of this.
"""
from __future__ import annotations

import json
import random
import time
import urllib.request
from pathlib import Path

from swarm.harnesses import HARNESSES, Session
from swarm.pickers import PICKERS
from swarm.prompt import render
from swarm.room import Room

BOARD = "dcds"
"""The name the forum's MCP server is given to a harness, before the digest of its tools
is added to it (board_name). Mistral Vibe keeps the tools it saw against the name of the
server it saw them on, and never looks again: a tool that gains an argument is still
called without it and refused, and a tool added later is never shown at all. Naming the
server after its tools makes a changed tool a server Vibe has never met."""


def board_name(forum_url: str) -> str:
    """BOARD, and the digest the forum gives of its tools. Without the digest, every
    change to a tool needs the name changed by hand or Vibe serves agents the old one."""
    digest = forum_url.rsplit("/", 1)[0] + "/api/tools"
    try:
        with urllib.request.urlopen(digest, timeout=5) as answer:
            return f"{BOARD}_{json.load(answer)['digest']}"
    except (OSError, ValueError, KeyError):
        return BOARD

RNG = random.Random()


def run_job(cfg: dict, run_dir: Path, room: Room, number: int,
            agent_id: str | None = None) -> dict:
    """Run job `number` of a campaign. With `agent_id` that agent runs and nothing is picked."""
    if agent_id:
        choose = lambda board: (agent_id, {"picker": "asked for"})
    else:
        choose = lambda board: PICKERS[cfg["picker"]](board, RNG)
    agent, why = room.enter(choose)
    stem = f"{number:03d}-{agent['agent_id']}"  # the order of start, so one agent can come back
    print(f"[{number}] start {agent['agent_id']:<28} {agent['seed_id']}\n"
          f"      {'  '.join(f'{k} {v}' for k, v in why.items())}", flush=True)
    started = time.time()
    try:
        prompt = render(cfg, agent)
        (run_dir / f"{stem}.prompt.md").write_text(prompt, encoding="utf-8")
        identity = {"X-Agent-Id": agent["agent_id"], "X-Model": cfg["model"],
                    "X-Effort": cfg["effort"]}
        servers = {board_name(cfg["forum_url"]): {"url": cfg["forum_url"],
                                                  "headers": identity},
                   **cfg["mcp_servers"]}
        result = HARNESSES[cfg["harness"]].run(Session(
            stem=stem, prompt=prompt, model=cfg["model"], effort=cfg["effort"],
            mcp_servers=servers, run_dir=run_dir,
            timeout=cfg["session_timeout"] * 60))
    finally:
        room.leave(agent["agent_id"])

    summary = {
        "job": number, "agent_id": agent["agent_id"], "seed_id": agent["seed_id"],
        "tone": agent["tone"], "pick": why,
        "harness": cfg["harness"], "model": cfg["model"], "effort": cfg["effort"],
        "ok": result["ok"], "minutes": round((time.time() - started) / 60, 1),
        "turns": result["turns"], "cost_usd": result["cost_usd"],
        "tool_calls": result["tool_calls"], "error": result["error"],
    }
    forum_calls = {k.removeprefix("forum__"): v for k, v in result["tool_calls"].items()
                   if k.startswith("forum__")}
    print(f"[{number}] {agent['agent_id']:<28} {'done' if result['ok'] else 'FAILED':<7} "
          f"{summary['minutes']:>5} min  forum: {forum_calls}"
          + ("" if result["ok"] else f"\n      {result['error']}"), flush=True)
    return summary
