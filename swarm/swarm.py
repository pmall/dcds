#!/usr/bin/env python3
"""Run a campaign: a queue of sessions, each one an agent drawn from the forum's roster
and run as a headless Claude Code (or OpenCode) session connected to the forum and PubMed.
`parallel` sessions run at any time; when one ends, the next agent starts, but never sooner
than `stagger` seconds after the previous start (default 0: at once).

With `mc` on, a quick model (the Master of Ceremonies, see ceremony.py) reads the forum before
each start and proposes the agent: someone with an answer owed, someone named in a thread, a
voice the board lacks. The run still has a fixed size, `sessions`: only the choice of each
agent changes. Variety is the model's own business (see mc_prompt.md): the code fixes no
share of random starts and only shuffles the list of colleagues it is shown. If the model gives
no usable answer three times the run stops starting sessions.

    python swarm.py roster CAMPAIGN_DIR            # list the forum's agents
    python swarm.py prompt CAMPAIGN_DIR [AGENT_ID] # print a rendered prompt
    python swarm.py run    CAMPAIGN_DIR [--sessions N] [--parallel N] [--only AGENT_ID ...]
                                        [--runner claude|opencode] [--model M] [--effort E]
                                        [--mc | --no-mc]

Standard library only (Python 3.11+). The forum server must already be running.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import re
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import pathlib
from pathlib import Path

import ceremony

ROOT = Path(__file__).resolve().parent
MAX_FAILURES_IN_A_ROW = 3  # then the queue stops launching (forum down, quota, bad config...)
DEFAULTS = {
    "sessions": 10,        # how many sessions one `run` launches in total
    "runner": "claude",    # "claude" (Claude Code) or "opencode"
    "model": "claude-sonnet-5-5",  # opencode: provider/model, see `opencode models`
    "effort": None,        # claude: medium unless set; opencode: a model variant, or none
    "parallel": 2,         # sessions running at the same time
    "stagger": 0,          # least seconds between the starts of two sessions; 0 for none
    "slogan": "",
    "mc": False,              # a model proposes each start (see ceremony.py)
    "mc_model": "claude-haiku-5-5",
    "mc_prompt": str(ROOT / "mc_prompt.md"),
    "mc_cooldown": 6,         # an agent started in the last N sessions is not proposed
    "mc_timeout": 120,        # seconds the model has to answer, then the start is random
    "seeds": "seeds.tsv",
    "library": "",            # folder of publication files, read-only; "" for none
    "vault_description": str(ROOT / "vaults" / "bpgraph.md"),
    "template": str(ROOT / "prompt_template.md"),
    "forum_url": "http://127.0.0.1:8000/mcp",
    "pubmed_url": "https://pubmed.mcp.claude.com/mcp",
}


# ---------------------------------------------------------------- campaign

def load_campaign(directory: Path) -> dict:
    with open(directory / "campaign.toml", "rb") as f:
        cfg = {**DEFAULTS, **tomllib.load(f)}
    if not str(cfg.get("question", "")).strip():
        sys.exit("campaign.toml needs a 'question'.")
    if not cfg.get("forum_db"):
        sys.exit("campaign.toml needs 'forum_db', the path of the forum's SQLite file.")
    for key in ("seeds", "vault_description", "template", "forum_db", "mc_prompt"):
        cfg[key] = (directory / cfg[key]).resolve()  # absolute paths stay as they are
    if cfg["library"]:
        cfg["library"] = (directory / pathlib.Path(cfg["library"]).expanduser()).resolve()
        if not cfg["library"].is_dir():
            sys.exit(f"No library folder at {cfg['library']}.")
    cfg["dir"] = directory
    return cfg


def settle(cfg: dict) -> None:
    """Check the runner settings, once the command line has had its say."""
    if cfg["runner"] not in RUNNERS:
        sys.exit(f"runner must be one of {sorted(RUNNERS)}, not '{cfg['runner']}'.")
    if cfg["effort"] is None:
        cfg["effort"] = "medium" if cfg["runner"] == "claude" else ""
    if cfg["runner"] == "opencode" and "/" not in cfg["model"]:
        sys.exit(f"opencode needs a model as provider/model (see `opencode models`), "
                 f"not '{cfg['model']}': set `model` in campaign.toml or pass --model.")


def roster(cfg: dict) -> list[dict]:
    """Every agent registered in the campaign's forum."""
    if not cfg["forum_db"].exists():
        sys.exit(f"No forum database at {cfg['forum_db']}.")
    conn = sqlite3.connect(f"file:{cfg['forum_db']}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        agents = [dict(r) for r in conn.execute(
            "SELECT agent_id, display_name, seed_id, personality_prompt "
            "FROM agents ORDER BY agent_id")]
    finally:
        conn.close()
    if not agents:
        sys.exit("No agents in the forum database. Register some with the forum's "
                 "'admin.py agents FILE.jsonl'.")
    return agents


def pick(agents: list[dict], running: list[dict], seed_uses: Counter,
         agent_uses: Counter) -> dict:
    """The agent for a free slot, keeping temperaments spread out: the archetype used
    least so far in this run, then one that is not running right now, then the agent
    used least; random among ties. An agent drawn again later finds in `my_messages`
    what happened to its threads while it was away."""
    busy_ids = {a["agent_id"] for a in running}
    busy_seeds = {a["seed_id"] for a in running}
    return min((a for a in agents if a["agent_id"] not in busy_ids),
               key=lambda a: (seed_uses[a["seed_id"]], a["seed_id"] in busy_seeds,
                              agent_uses[a["agent_id"]], random.random()))


def choose(cfg: dict, everyone: list[dict], running: list[dict], seed_uses: Counter,
           agent_uses: Counter, last_start: dict, started: dict, number: int, run_dir: Path):
    """The agent for the next start and the Master of Ceremonies' reason for the choice, for
    the console and the log only: the agent is never told, it just wakes up and reads its
    inbox ('' for a plain draw).
    With the Master of Ceremonies on, it picks among the agents that are not running and not
    started within the last mc_cooldown sessions, and nothing else decides: it is asked up to
    three times, then ceremony.NoPick is raised. Without it, the draw above decides."""
    if not cfg["mc"]:
        return pick(everyone, running, seed_uses, agent_uses), ""
    busy = {a["agent_id"] for a in running}
    eligible = [a for a in everyone if a["agent_id"] not in busy
                and number - last_start.get(a["agent_id"], -10**9) > cfg["mc_cooldown"]]
    if not eligible:
        raise ceremony.NoPick("no colleague is free to be picked")
    if len(eligible) == 1:
        return eligible[0], "the only colleague free"
    room = [(a["agent_id"], (time.monotonic() - started[a["agent_id"]]) / 60) for a in running]
    for attempt in range(1, 4):
        try:
            agent_id, reason = ceremony.propose(cfg, eligible, room, run_dir, number)
            return next(a for a in eligible if a["agent_id"] == agent_id), reason
        except Exception as e:
            print(f"  the Master of Ceremonies gave no usable answer ({e!r}), try {attempt} of 3",
                  flush=True)
    raise ceremony.NoPick("the Master of Ceremonies gave no usable answer three times")


def seed_lines(path: Path) -> str:
    """One line per seed publication: PMID, title, proteins. Abstracts stay in the file."""
    if not path.exists():
        return "(No seed bibliography for this campaign: start from PubMed.)"
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    lines = []
    for row in rows:
        line = f"- PMID {row['pmid'].strip()}: {row['title'].strip()}"
        proteins = (row.get("proteins") or "").strip()
        lines.append(f"{line} [{proteins}]" if proteins else line)
    return "\n".join(lines)


def library_note(cfg: dict) -> str:
    if not cfg["library"]:
        return ""
    files = sorted(p.name for p in cfg["library"].iterdir() if p.is_file())
    return (f"The full text of the seed publications is on disk in `{cfg['library']}`, "
            f"{len(files)} files you can open and read directly:\n\n"
            + "\n".join(f"- {name}" for name in files))


def render(cfg: dict, agent: dict) -> str:
    values = {
        "agent_name": agent["display_name"],
        "agent_id": agent["agent_id"],
        "personality": agent["personality_prompt"],
        "campaign_question": cfg["question"].strip(),
        "vault_description": cfg["vault_description"].read_text(encoding="utf-8").strip(),
        "seed_publications": seed_lines(cfg["seeds"]),
        "library": library_note(cfg),
        "slogan": cfg["slogan"].strip(),
    }
    template = cfg["template"].read_text(encoding="utf-8")
    unknown = set(re.findall(r"\{\{(\w+)\}\}", template)) - set(values)
    if unknown:
        sys.exit(f"Unknown placeholders in the template: {sorted(unknown)}")
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template).strip() + "\n"


# ---------------------------------------------------------------- sessions

def mcp_servers(cfg: dict, agent_id: str, remote: str) -> dict:
    """The two MCP servers of a session; `remote` is the transport name the runner uses."""
    return {
        "forum": {"type": remote, "url": cfg["forum_url"],
                  "headers": {"X-Agent-Id": agent_id, "X-Model": cfg["model"],
                              "X-Effort": cfg["effort"]}},
        "pubmed": {"type": remote, "url": cfg["pubmed_url"]},
    }


def claude_command(cfg: dict, agent_id: str, prompt: str, run_dir: Path, stem: str):
    """Claude Code, headless, with every tool allowed: its built-in ones (shell, file
    edits, web search...) and the forum and PubMed. Headless mode has nobody to ask,
    so anything not allowed in advance is refused. Returns the command and its folder."""
    mcp_path = run_dir / f"{stem}.mcp.json"
    mcp_path.write_text(json.dumps({"mcpServers": mcp_servers(cfg, agent_id, "http")}, indent=2),
                        encoding="utf-8")
    cmd = ["claude", "-p", prompt,
           "--model", cfg["model"], "--effort", cfg["effort"],
           "--mcp-config", str(mcp_path),
           "--permission-mode", "bypassPermissions",
           "--output-format", "stream-json", "--verbose"]
    if cfg["library"]:
        cmd += ["--add-dir", str(cfg["library"])]  # the publication files
    return cmd, run_dir


def opencode_command(cfg: dict, agent_id: str, prompt: str, run_dir: Path, stem: str):
    """OpenCode, headless. It reads opencode.json from its working directory, so each
    session gets a folder of its own, with the forum headers of that agent. Every tool is
    allowed, as in the Claude runner: OpenCode's built-in ones and the forum and PubMed."""
    work = run_dir / stem
    work.mkdir()
    config = {
        "mcp": {"servers": mcp_servers(cfg, agent_id, "remote")},
        "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
    }
    (work / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    model = cfg["model"] + (f"#{cfg['effort']}" if cfg["effort"] else "")  # effort = variant
    cmd = ["opencode", "run", "--standalone", "--auto", "--archived", "--format", "json",
           "--title", stem, "--model", model, prompt]
    return cmd, work


def read_events(log_path: Path):
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # stderr lines
        if isinstance(event, dict):
            yield event


def claude_outcome(events) -> dict:
    result, calls = {}, {}
    for event in events:
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "assistant":
            for block in event.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    name = block["name"].removeprefix("mcp__")
                    calls[name] = calls.get(name, 0) + 1
    failed = result.get("is_error", True)
    return {"ok": not failed, "turns": result.get("num_turns"),
            "cost_usd": result.get("total_cost_usd"), "tool_calls": calls,
            "error": str(result.get("result", ""))[:300] if failed and result else None}


def opencode_outcome(events) -> dict:
    calls, steps, cost, error, reason = {}, 0, 0.0, None, None
    for event in events:
        part = event.get("part") or {}
        if event.get("type") == "error":
            error = error or str(event.get("error", {}).get("message", event.get("error")))
        elif event.get("type") == "step_finish":
            steps, cost, reason = steps + 1, cost + (part.get("cost") or 0), part.get("reason")
        elif event.get("type") == "tool_use":
            tool = str(part.get("tool", "?"))
            code = str((part.get("state") or {}).get("input", {}).get("code", ""))
            # Code Mode: the MCP tools are called from inside one `execute` tool, as
            # tools.forum.reply(...); count them from the code (a call in a loop counts once).
            nested = re.findall(r"\btools(?:\.|\[[\"'])(forum|pubmed)(?:[\"']\])?\.(\w+)\(", code) if tool == "execute" else []
            names = [f"{s}__{t}" for s, t in nested] or [tool]
            for name in names:
                if "_" in name and "__" not in name:  # a direct call: forum_reply
                    server, _, rest = name.partition("_")
                    name = f"{server}__{rest}" if server in ("forum", "pubmed") else name
                calls[name] = calls.get(name, 0) + 1
    return {"ok": error is None and reason == "stop", "turns": steps, "cost_usd": cost,
            "tool_calls": calls, "error": error}


RUNNERS = {"claude": (claude_command, claude_outcome),
           "opencode": (opencode_command, opencode_outcome)}


def run_agent(cfg: dict, agent: dict, run_dir: Path, number: int) -> dict:
    agent_id = agent["agent_id"]
    stem = f"{number:03d}-{agent_id}"  # the order of launch, so one agent can come back
    prompt = render(cfg, agent)
    (run_dir / f"{stem}.prompt.md").write_text(prompt, encoding="utf-8")
    command, outcome = RUNNERS[cfg["runner"]]
    cmd, cwd = command(cfg, agent_id, prompt, run_dir, stem)

    started = time.time()
    log_path = run_dir / f"{stem}.jsonl"
    with open(log_path, "w", encoding="utf-8") as log:
        code = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                              stdout=log, stderr=subprocess.STDOUT).returncode
    result = outcome(read_events(log_path))
    ok = code == 0 and result["ok"]
    error = result["error"]
    if not ok and not error:  # nothing structured: show the last line the program printed
        error = next((l for l in reversed(log_path.read_text(encoding="utf-8").splitlines())
                      if l.strip()), f"exit code {code}")[:300]
    summary = {
        "session": number, "agent_id": agent_id, "seed_id": agent["seed_id"],
        "runner": cfg["runner"], "model": cfg["model"], "effort": cfg["effort"],
        "ok": ok, "minutes": round((time.time() - started) / 60, 1),
        "turns": result["turns"], "cost_usd": result["cost_usd"],
        "tool_calls": result["tool_calls"], "error": None if ok else error,
        # where an agent explains its votes: the transcripts are large, so keep it here
    }
    forum_calls = {k.removeprefix("forum__"): v for k, v in result["tool_calls"].items()
                   if k.startswith("forum__")}
    print(f"[{number}] {agent_id:<28} {'done' if ok else 'FAILED':<7} {summary['minutes']:>5} min  "
          f"forum: {forum_calls}" + ("" if ok else f"\n      {error}"), flush=True)
    return summary


def forum_is_up(url: str) -> bool:
    try:
        urllib.request.urlopen(url, timeout=5)
    except urllib.error.HTTPError:
        return True  # it answered, which is all we ask
    except OSError:
        return False
    return True


def stop_on_sigterm(*_) -> None:
    raise KeyboardInterrupt  # the same orderly stop as Ctrl-C


def run(cfg: dict, only: list[str]) -> int:
    """A queue of cfg['sessions'] sessions (or the agents of `only`, in that order),
    cfg['parallel'] at a time: a slot that frees up is refilled, but no session starts
    sooner than cfg['stagger'] seconds after the previous start, so that agents do not
    all read the same forum in the same second. A session that ends is collected at once.
    Ctrl-C or SIGTERM starts no new session and lets the running ones finish."""
    everyone = roster(cfg)
    queue = []
    if only:
        by_id = {a["agent_id"]: a for a in everyone}
        unknown = [i for i in only if i not in by_id]
        if unknown:
            sys.exit(f"Not registered in this forum: {unknown}")
        queue = [by_id[i] for i in only]
    total = len(queue) if only else cfg["sessions"]
    parallel = max(1, min(cfg["parallel"], len(everyone)))
    if not forum_is_up(cfg["forum_url"]):
        sys.exit(f"The forum does not answer at {cfg['forum_url']}. Start it first.")

    runs = cfg["dir"] / "runs"
    done = [int(p.name[4:]) for p in runs.glob("run-*") if p.name[4:].isdigit()]
    run_dir = runs / f"run-{max(done, default=0) + 1:03d}"
    run_dir.mkdir(parents=True)
    stagger = max(0, cfg["stagger"])
    print(f"{run_dir.name}: {total} sessions, {parallel} at a time"
          + (f", a start every {stagger} s at most" if stagger else "")
          + f", {cfg['runner']}: {cfg['model']} / {cfg['effort'] or 'default effort'}"
          + (f", started by the Master of Ceremonies ({cfg['mc_model']})"
             if cfg["mc"] and not only else ""), flush=True)
    signal.signal(signal.SIGTERM, stop_on_sigterm)

    seed_uses, agent_uses, last_start, started = Counter(), Counter(), {}, {}
    running: dict = {}  # future -> agent
    summaries: list[dict] = []
    launched = failed_in_a_row = 0
    stopping = False
    next_start = 0.0  # time.monotonic() before which no session starts

    def collect(future) -> None:
        nonlocal failed_in_a_row, stopping
        agent = running.pop(future)
        try:
            summary = future.result()
        except Exception as e:  # e.g. the claude CLI is missing
            summary = {"agent_id": agent["agent_id"], "ok": False, "error": repr(e)}
            print(f"  {agent['agent_id']} could not run: {e!r}", flush=True)
        summaries.append(summary)
        (run_dir / "summary.json").write_text(json.dumps(summaries, indent=2), encoding="utf-8")
        failed_in_a_row = 0 if summary["ok"] else failed_in_a_row + 1
        if failed_in_a_row >= MAX_FAILURES_IN_A_ROW and not stopping:
            stopping = True
            print(f"{failed_in_a_row} sessions failed in a row: no new session starts.", flush=True)

    with ThreadPoolExecutor(max_workers=parallel) as pool:
        try:
            while True:
                while (not stopping and launched < total and len(running) < parallel
                       and time.monotonic() >= next_start):
                    if only:
                        agent, reason = queue[launched], ""
                    else:
                        try:
                            agent, reason = choose(cfg, everyone, list(running.values()),
                                                   seed_uses, agent_uses, last_start, started,
                                                   launched + 1, run_dir)
                        except ceremony.NoPick as e:
                            stopping = True
                            print(f"{e}: no new session starts; waiting for the running ones.",
                                  flush=True)
                            break
                    launched += 1
                    seed_uses[agent["seed_id"]] += 1
                    agent_uses[agent["agent_id"]] += 1
                    last_start[agent["agent_id"]] = launched
                    started[agent["agent_id"]] = time.monotonic()
                    print(f"[{launched}/{total}] start {agent['agent_id']:<28} {agent['seed_id']}"
                          + (f"\n      picked because: {reason}" if reason else ""), flush=True)
                    running[pool.submit(run_agent, cfg, agent, run_dir, launched)] = agent
                    next_start = time.monotonic() + stagger
                more = not stopping and launched < total
                if not running and not more:
                    break
                # Sleep until a session ends or, if a slot is free, the next start is due.
                due = max(0.0, next_start - time.monotonic()) if more and len(running) < parallel else None
                if running:
                    finished, _ = wait(running, timeout=due, return_when=FIRST_COMPLETED)
                    for future in finished:
                        collect(future)
                else:
                    time.sleep(due)
        except KeyboardInterrupt:
            print("Interrupted: no new session starts; waiting for the running ones to end.",
                  flush=True)
            for future in list(running):
                collect(future)
    failures = sum(not s["ok"] for s in summaries)
    print(f"{len(summaries)} sessions ended, {failures} failed; summary in "
          f"{run_dir.name}/summary.json", flush=True)
    return 1 if failures else 0


# ---------------------------------------------------------------- CLI

def main() -> int:
    p = argparse.ArgumentParser(description="Run a DCDS research campaign.")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("roster", "prompt", "run"):
        c = sub.add_parser(name)
        c.add_argument("campaign", type=Path, help="folder holding campaign.toml")
        if name == "prompt":
            c.add_argument("agent_id", nargs="?")
        if name == "run":
            c.add_argument("--sessions", type=int, default=None,
                           help="how many sessions to run in total (default: the campaign's)")
            c.add_argument("--parallel", type=int, default=None,
                           help="sessions running at the same time (default: the campaign's)")
            c.add_argument("--mc", action=argparse.BooleanOptionalAction, default=None,
                           help="let the Master of Ceremonies propose each start "
                                "(default: the campaign's)")
            c.add_argument("--only", nargs="*", default=[], metavar="AGENT_ID",
                           help="run these agents, in this order, instead of a draw")
            c.add_argument("--runner", choices=sorted(RUNNERS), default=None,
                           help="claude (Claude Code) or opencode (default: the campaign's)")
            c.add_argument("--model", default=None,
                           help="the campaign's model; for opencode provider/model")
            c.add_argument("--effort", default=None,
                           help="the campaign's effort; for opencode a model variant, "
                                "'' for none")
    args = p.parse_args()
    cfg = load_campaign(args.campaign.resolve())

    if args.cmd == "roster":
        for a in roster(cfg):
            print(f"{a['display_name']:<28}{a['seed_id']}")
    elif args.cmd == "prompt":
        agents = roster(cfg)
        agent = next((a for a in agents if a["agent_id"] == args.agent_id), None)
        if args.agent_id and agent is None:
            sys.exit(f"Not registered in this forum: {args.agent_id}")
        print(render(cfg, agent or agents[0]), end="")
    else:
        for key in ("sessions", "parallel", "runner", "model", "effort"):
            if getattr(args, key) is not None:
                cfg[key] = getattr(args, key)
        if args.mc is not None:
            cfg["mc"] = args.mc
        settle(cfg)
        return run(cfg, args.only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
