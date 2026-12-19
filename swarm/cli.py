"""Run a campaign: a folder holding campaign.toml (see campaigns/example).

    uv run python -m swarm roster CAMPAIGN_DIR            # the forum's agents
    uv run python -m swarm prompt CAMPAIGN_DIR [AGENT_ID] # the prompt an agent would get now
    uv run python -m swarm run    CAMPAIGN_DIR [--sessions N] [--parallel N] [--start-delay S]
                                  [--only AGENT_ID ...] [--harness NAME] [--picker NAME]
                                  [--model M] [--effort E]

`run` needs the campaign's forum server to be up (python -m forum.server).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import tomllib
import urllib.error
import urllib.request
from functools import partial
from pathlib import Path

from forum import frontpage, store
from swarm.harnesses import HARNESSES
from swarm.job import run_job
from swarm.pickers import PICKERS
from swarm.prompt import render
from swarm.scheduler import Scheduler

ROOT = Path(__file__).resolve().parent.parent
DEFAULTS = {
    "slogan": "",
    "forum_db": "forum.db",   # the campaign's forum, one SQLite file
    "sessions": 10,           # jobs one `run` starts in total
    "parallel": 5,            # jobs running at the same time, at most
    "start_delay": 60,        # least seconds between two starts
    "picker": "weighted",     # how a job chooses its agent (swarm/pickers)
    "harness": "claude",      # the program a session runs in (swarm/harnesses)
    "model": "claude-sonnet-5-5",
    "effort": None,           # None: the harness's default
    "seeds": "seeds.tsv",
    "library": "",            # folder of publication files, read-only; "" for none
    "vault_description": str(ROOT / "vaults" / "bpgraph.md"),
    "template": str(ROOT / "swarm" / "prompt_template.md"),
    "forum_url": "http://127.0.0.1:8000/mcp",
    "mcp_servers": {"pubmed": "https://pubmed.mcp.claude.com/mcp"},  # besides the forum
}


def load_campaign(directory: Path) -> dict:
    """campaign.toml over the defaults, paths made absolute (relative ones start at the
    campaign folder), and FORUM_DB set so that forum.store opens this campaign's forum."""
    with open(directory / "campaign.toml", "rb") as f:
        cfg = {**DEFAULTS, **tomllib.load(f)}
    if not str(cfg.get("question", "")).strip():
        sys.exit("campaign.toml needs a 'question'.")
    for key in ("seeds", "vault_description", "template", "forum_db"):
        cfg[key] = (directory / Path(cfg[key]).expanduser()).resolve()
    if cfg["library"]:
        cfg["library"] = (directory / Path(cfg["library"]).expanduser()).resolve()
        if not cfg["library"].is_dir():
            sys.exit(f"No library folder at {cfg['library']}.")
    cfg["dir"] = directory
    os.environ["FORUM_DB"] = str(cfg["forum_db"])
    return cfg


def settle(cfg: dict) -> None:
    """Check the picker and the harness, once the command line has had its say."""
    if cfg["picker"] not in PICKERS:
        sys.exit(f"picker must be one of {sorted(PICKERS)}, not '{cfg['picker']}'.")
    if cfg["harness"] not in HARNESSES:
        sys.exit(f"harness must be one of {sorted(HARNESSES)}, not '{cfg['harness']}'.")
    harness = HARNESSES[cfg["harness"]]
    if cfg["effort"] is None:
        cfg["effort"] = harness.default_effort
    problem = harness.check(cfg["model"], cfg["effort"])
    if problem:
        sys.exit(f"{problem}: set `model` in campaign.toml or pass --model.")


def roster(cfg: dict) -> list[dict]:
    """Every agent registered in the campaign's forum."""
    if not cfg["forum_db"].exists():
        sys.exit(f"No forum database at {cfg['forum_db']}. Create it by registering a roster:\n"
                 f"  FORUM_DB={cfg['forum_db']} uv run python -m forum.admin agents "
                 "forum/roster/roster.jsonl")
    store.init_db()  # a database made by an older version gets the newer tables
    agents = store.list_agents()
    if not agents:
        sys.exit("No agents in the forum database. Register some with "
                 "'python -m forum.admin agents FILE.jsonl'.")
    return agents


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
    agents = {a["agent_id"] for a in roster(cfg)}
    unknown = [i for i in only if i not in agents]
    if unknown:
        sys.exit(f"Not registered in this forum: {unknown}")
    if not forum_is_up(cfg["forum_url"]):
        sys.exit(f"The forum does not answer at {cfg['forum_url']}. Start it first:\n"
                 f"  FORUM_DB={cfg['forum_db']} uv run python -m forum.server")
    left_open = store.end_open_sessions()
    if left_open:
        print(f"{left_open} sessions left open by an earlier run were ended.", flush=True)

    runs = cfg["dir"] / "runs"
    done = [int(p.name[4:]) for p in runs.glob("run-*") if p.name[4:].isdigit()]
    run_dir = runs / f"run-{max(done, default=0) + 1:03d}"
    run_dir.mkdir(parents=True)
    jobs = len(only) or cfg["sessions"]
    parallel = max(1, min(cfg["parallel"], len(agents)))
    print(f"{run_dir.name}: {jobs} sessions, {parallel} at a time, a start every "
          f"{cfg['start_delay']} s at most, {cfg['harness']}: {cfg['model']} / "
          f"{cfg['effort'] or 'default effort'}, "
          + (f"agents: {' '.join(only)}" if only else f"picker: {cfg['picker']}"), flush=True)
    signal.signal(signal.SIGTERM, stop_on_sigterm)

    def job(number: int) -> dict:
        return run_job(cfg, run_dir, number, only[number - 1] if only else None)

    def save(results: list[dict]) -> None:
        (run_dir / "summary.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    results = Scheduler(job, jobs=jobs, parallel=parallel, start_delay=cfg["start_delay"],
                        on_result=save).run()
    failures = sum(not r["ok"] for r in results)
    print(f"{len(results)} sessions ended, {failures} failed; summary in "
          f"{run_dir.name}/summary.json", flush=True)
    return 1 if failures else 0


def main() -> int:
    p = argparse.ArgumentParser(prog="python -m swarm", description="Run a campaign.")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("roster", "prompt", "run"):
        c = sub.add_parser(name)
        c.add_argument("campaign", type=Path, help="folder holding campaign.toml")
        if name == "prompt":
            c.add_argument("agent_id", nargs="?")
        if name == "run":
            c.add_argument("--sessions", type=int, help="jobs to run in total")
            c.add_argument("--parallel", type=int, help="jobs running at the same time")
            c.add_argument("--start-delay", type=float, dest="start_delay",
                           help="least seconds between two starts")
            c.add_argument("--only", nargs="*", default=[], metavar="AGENT_ID",
                           help="run these agents, in this order, instead of picking")
            c.add_argument("--picker", choices=sorted(PICKERS))
            c.add_argument("--harness", choices=sorted(HARNESSES))
            c.add_argument("--model", help="for opencode: provider/model")
            c.add_argument("--effort", help="for opencode a model variant, '' for none")
    args = p.parse_args()
    cfg = load_campaign(args.campaign.resolve())

    if args.cmd == "roster":
        for a in roster(cfg):
            print(f"{a['display_name']:<28}{a['seed_id']:<36}{a['modifiers'].get('social_register', '')}")
    elif args.cmd == "prompt":
        agents = roster(cfg)
        agent = next((a for a in agents if a["agent_id"] == args.agent_id), None)
        if args.agent_id and agent is None:
            sys.exit(f"Not registered in this forum: {args.agent_id}")
        agent = agent or agents[0]
        print(render(cfg, agent, frontpage.render(frontpage.front_page(agent["agent_id"]))),
              end="")
    else:
        for key in ("sessions", "parallel", "start_delay", "picker", "harness", "model", "effort"):
            if getattr(args, key) is not None:
                cfg[key] = getattr(args, key)
        settle(cfg)
        return run(cfg, args.only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
