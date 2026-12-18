#!/usr/bin/env python3
"""Run a campaign: each round draws agents from the forum's roster and runs each one
as a headless Claude Code session connected to the forum and to PubMed.

    python swarm.py roster CAMPAIGN_DIR            # list the forum's agents
    python swarm.py prompt CAMPAIGN_DIR [AGENT_ID] # print a rendered prompt
    python swarm.py run    CAMPAIGN_DIR [--rounds N] [--agents N] [--only AGENT_ID ...]

Standard library only (Python 3.11+). The forum server must already be running.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import re
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
import pathlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULTS = {
    "agents": 10,          # drawn afresh each round
    "model": "claude-sonnet-5-5",
    "effort": "medium",
    "parallel": 2,
    "max_budget_usd": 0,  # per session; 0 = no cap
    "slogan": "",
    "seeds": "seeds.tsv",
    "library": "",            # folder of publication files, read-only; "" for none
    "permission_mode": "acceptEdits",
    # Tools allowed without a prompt. The agent keeps Claude Code's whole tool set;
    # anything not listed here (Bash, Write) is refused in a headless session.
    "allowed_tools": "mcp__forum mcp__pubmed Read Glob Grep WebSearch WebFetch TodoWrite",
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
    for key in ("seeds", "vault_description", "template", "forum_db"):
        cfg[key] = (directory / cfg[key]).resolve()  # absolute paths stay as they are
    if cfg["library"]:
        cfg["library"] = (directory / pathlib.Path(cfg["library"]).expanduser()).resolve()
        if not cfg["library"].is_dir():
            sys.exit(f"No library folder at {cfg['library']}.")
    cfg["dir"] = directory
    return cfg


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


def draw(agents: list[dict], n: int) -> list[dict]:
    """Stratified draw of n agents: distinct temperaments first, then one variation of
    each. A fresh draw every round, so an agent may return later and find its inbox
    waiting."""
    if n > len(agents):
        sys.exit(f"The forum holds only {len(agents)} agents; the campaign asks for {n}.")
    pools: dict[str, list[dict]] = {}
    for agent in agents:
        pools.setdefault(agent["seed_id"], []).append(agent)
    for pool in pools.values():
        random.shuffle(pool)
    drawn: list[dict] = []
    while len(drawn) < n:
        seeds = [s for s in pools if pools[s]]
        for seed in random.sample(seeds, min(n - len(drawn), len(seeds))):
            drawn.append(pools[seed].pop())
    return drawn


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

def run_agent(cfg: dict, agent: dict, round_dir: Path) -> dict:
    agent_id = agent["agent_id"]
    prompt = render(cfg, agent)
    (round_dir / f"{agent_id}.prompt.md").write_text(prompt, encoding="utf-8")
    mcp = {"mcpServers": {
        "forum": {"type": "http", "url": cfg["forum_url"],
                  "headers": {"X-Agent-Id": agent_id, "X-Model": cfg["model"],
                              "X-Effort": cfg["effort"]}},
        "pubmed": {"type": "http", "url": cfg["pubmed_url"]},
    }}
    mcp_path = round_dir / f"{agent_id}.mcp.json"
    mcp_path.write_text(json.dumps(mcp, indent=2), encoding="utf-8")

    # A plain headless Claude Code session: its own system prompt and its full tool
    # set. --strict-mcp-config keeps the agent's identity headers and nothing else;
    # --setting-sources "" keeps the user's own CLAUDE.md and settings out of it.
    cmd = ["claude", "-p", prompt,
           "--model", cfg["model"], "--effort", cfg["effort"],
           "--permission-mode", cfg["permission_mode"],
           "--mcp-config", str(mcp_path), "--strict-mcp-config",
           "--allowedTools", *cfg["allowed_tools"].split(),
           "--setting-sources", "",
           "--no-session-persistence",
           "--output-format", "stream-json", "--verbose"]
    if cfg["library"]:
        cmd += ["--add-dir", str(cfg["library"])]
    if cfg["max_budget_usd"]:
        cmd += ["--max-budget-usd", str(cfg["max_budget_usd"])]

    started = time.time()
    log_path = round_dir / f"{agent_id}.jsonl"
    with open(log_path, "w", encoding="utf-8") as log:
        code = subprocess.run(cmd, cwd=round_dir, stdin=subprocess.DEVNULL,
                              stdout=log, stderr=subprocess.STDOUT).returncode

    result, calls = {}, {}
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "assistant":
            for block in event.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    name = block["name"].removeprefix("mcp__")
                    calls[name] = calls.get(name, 0) + 1
    summary = {
        "agent_id": agent_id, "model": cfg["model"], "effort": cfg["effort"],
        "ok": code == 0 and not result.get("is_error", True),
        "minutes": round((time.time() - started) / 60, 1),
        "turns": result.get("num_turns"), "cost_usd": result.get("total_cost_usd"),
        "tool_calls": calls,
    }
    state = "done" if summary["ok"] else "FAILED"
    forum_calls = {k.removeprefix("forum__"): v for k, v in calls.items() if k.startswith("forum__")}
    print(f"  {agent_id:<28} {state:<7} {summary['minutes']:>5} min  forum: {forum_calls}",
          flush=True)
    return summary


def forum_is_up(url: str) -> bool:
    try:
        urllib.request.urlopen(url, timeout=5)
    except urllib.error.HTTPError:
        return True  # it answered, which is all we ask
    except OSError:
        return False
    return True


def run(cfg: dict, rounds: int, only: list[str]) -> int:
    """cfg['agents'] is how many to draw each round."""
    everyone = roster(cfg)
    if only:
        unknown = set(only) - {a["agent_id"] for a in everyone}
        if unknown:
            sys.exit(f"Not registered in this forum: {sorted(unknown)}")
    if not forum_is_up(cfg["forum_url"]):
        sys.exit(f"The forum does not answer at {cfg['forum_url']}. Start it first.")

    runs = cfg["dir"] / "runs"
    done = [int(p.name[6:]) for p in runs.glob("round-*") if p.name[6:].isdigit()]
    first = max(done, default=0) + 1
    failures = 0
    for number in range(first, first + rounds):
        round_dir = runs / f"round-{number:03d}"
        round_dir.mkdir(parents=True)
        order = ([a for a in everyone if a["agent_id"] in only] if only
                 else draw(everyone, cfg["agents"]))
        random.shuffle(order)
        print(f"round {number}: {', '.join(a['agent_id'] for a in order)}", flush=True)
        print(f"  {cfg['model']} / {cfg['effort']}, {cfg['parallel']} at a time", flush=True)
        with ThreadPoolExecutor(max_workers=max(1, cfg["parallel"])) as pool:
            summaries = list(pool.map(lambda a: run_agent(cfg, a, round_dir), order))
        (round_dir / "summary.json").write_text(json.dumps(summaries, indent=2), encoding="utf-8")
        failures += sum(not s["ok"] for s in summaries)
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
            c.add_argument("--rounds", type=int, default=1)
            c.add_argument("--agents", type=int, default=None,
                           help="how many to draw each round (default: the campaign's)")
            c.add_argument("--only", nargs="*", default=[], metavar="AGENT_ID")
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
        if args.agents is not None:
            cfg["agents"] = args.agents
        return run(cfg, args.rounds, args.only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
