"""What every picker shares.

A picker is a function `pick(board, rng) -> (agent_id, details)`. `board` is the forum as
`forum.store.board` returns it: agents, threads, posts and sessions, oldest first. `rng` is
a `random.Random`. `details` is a small dict saying why, kept in the run's summary."""
from __future__ import annotations

import random
from typing import Callable

Picker = Callable[[dict, random.Random], tuple[str, dict]]


class NoAgent(RuntimeError):
    """Every agent of the forum is running already."""


def free_agents(board: dict) -> list[dict]:
    """The agents that are not running a session right now."""
    running = {s["agent_id"] for s in board["sessions"] if s["ended_at"] is None}
    free = [a for a in board["agents"] if a["agent_id"] not in running]
    if not free:
        raise NoAgent("no agent is free: all of them are running")
    return free
