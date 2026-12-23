"""What every harness shares. A harness runs one agent session in some agent program
(Claude Code, OpenCode...) and reports how it went.

To add one, subclass `Harness`, give it `command` and `outcome`, and list it in
`harnesses/__init__.py`. `run` is the same for all: start the program, keep everything it
prints in `<stem>.jsonl`, then read the outcome from that file.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


@dataclass
class Session:
    """One agent session to run."""
    stem: str            # names its files in the run folder: "003-grumpy-sirius"
    prompt: str          # the session's first message
    model: str
    effort: str
    mcp_servers: dict    # name -> {"url": ..., "headers": {...}}
    run_dir: Path
    timeout: float | None = None  # seconds a session may last; None for no limit


class Harness:
    name = ""
    default_effort = ""

    def check(self, model: str, effort: str) -> str | None:
        """A message if this model or effort cannot work with the harness, else None."""
        return None

    def command(self, session: Session) -> tuple[list[str], Path]:
        """The command to run and the folder to run it in; write any config file it needs."""
        raise NotImplementedError

    def outcome(self, events: Iterator[dict], session: Session) -> dict:
        """From the JSON lines the program printed: ok, turns, cost_usd, tool_calls (name ->
        count, an MCP tool as "server__tool") and error."""
        raise NotImplementedError

    def run(self, session: Session) -> dict:
        cmd, cwd = self.command(session)
        log_path = session.run_dir / f"{session.stem}.jsonl"
        stopped = None
        with open(log_path, "w", encoding="utf-8") as log:
            # A process group of its own: Ctrl-C in the terminal reaches the swarm only, so
            # a running session ends its work; and a stop reaches everything it started.
            proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            with _LOCK:
                _RUNNING.add(proc)
            try:
                code = proc.wait(timeout=session.timeout)
            except subprocess.TimeoutExpired:
                _kill(proc)
                code = proc.wait()
                stopped = f"stopped: still running after {session.timeout / 60:.0f} min"
            finally:
                with _LOCK:
                    _RUNNING.discard(proc)
        lines = log_path.read_text(encoding="utf-8").splitlines()
        result = self.outcome(_events(lines), session)
        result["ok"] = code == 0 and result["ok"] and not stopped
        if result["ok"]:
            result["error"] = None
        elif stopped or code < 0:
            result["error"] = stopped or "stopped: the swarm was interrupted"
        elif not result.get("error"):  # nothing structured: the last line the program printed
            result["error"] = next((l for l in reversed(lines) if l.strip()),
                                   f"exit code {code}")[:300]
        return result


_RUNNING: set[subprocess.Popen] = set()
_LOCK = threading.Lock()


def plain(server: str) -> str:
    """A server's name without the digest the swarm adds to it (swarm/job.py), so that a
    run's tool counts carry the same names whatever the tools were when it ran."""
    return re.sub(r"_[0-9a-f]{8}$", "", server)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # the session and whatever it started
    except ProcessLookupError:
        pass


def stop_all() -> int:
    """Kill every session running in this process; returns how many."""
    with _LOCK:
        procs = list(_RUNNING)
    for proc in procs:
        _kill(proc)
    return len(procs)


def _events(lines: list[str]) -> Iterator[dict]:
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue  # stderr lines
        if isinstance(event, dict):
            yield event
