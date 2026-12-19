"""The room: which agents are in a session right now, and in what order agents were started.

It lives in the swarm's memory, not in the forum's database: the swarm is the only thing
that starts sessions, so it is the one that knows. Nothing is stored, so nothing has to be
cleaned up: when the swarm stops, the room is empty again, and it never grows beyond one
entry per session of the run.
"""
from __future__ import annotations

import threading

from forum import store


class Room:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: set[str] = set()
        self._starts: list[str] = []  # agent ids, in the order they were started

    def enter(self, choose) -> tuple[dict, dict]:
        """Pick an agent and mark it as running, under one lock, so two jobs that start at
        the same time never get the same agent. `choose(board)` returns (agent_id, details);
        the board is the forum (store.board) plus `running` and `starts` from this room.
        Returns the agent and the details."""
        with self._lock:
            board = {**store.board(), "running": sorted(self._running),
                     "starts": list(self._starts)}
            agent_id, details = choose(board)
            agent = next((a for a in board["agents"] if a["agent_id"] == agent_id), None)
            if agent is None:
                raise ValueError(f"Unknown agent '{agent_id}': it is not registered in this forum.")
            if agent_id in self._running:
                raise ValueError(f"Agent '{agent_id}' is already running a session.")
            self._running.add(agent_id)
            self._starts.append(agent_id)
            return agent, details

    def leave(self, agent_id: str) -> None:
        with self._lock:
            self._running.discard(agent_id)

    def running(self) -> list[str]:
        with self._lock:
            return sorted(self._running)
