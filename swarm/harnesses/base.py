"""What every harness shares. A harness runs one agent session in some agent program
(Claude Code, OpenCode...) and reports how it went.

To add one, subclass `Harness`, give it `command` and `outcome`, and list it in
`harnesses/__init__.py`. `run` is the same for all: start the program, keep everything it
prints in `<stem>.jsonl`, then read the outcome from that file.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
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
    read_dirs: list[Path] = field(default_factory=list)  # folders the agent may read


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
        with open(log_path, "w", encoding="utf-8") as log:
            code = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                                  stdout=log, stderr=subprocess.STDOUT).returncode
        lines = log_path.read_text(encoding="utf-8").splitlines()
        result = self.outcome(_events(lines), session)
        result["ok"] = code == 0 and result["ok"]
        if result["ok"]:
            result["error"] = None
        elif not result.get("error"):  # nothing structured: the last line the program printed
            result["error"] = next((l for l in reversed(lines) if l.strip()),
                                   f"exit code {code}")[:300]
        return result


def _events(lines: list[str]) -> Iterator[dict]:
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue  # stderr lines
        if isinstance(event, dict):
            yield event
