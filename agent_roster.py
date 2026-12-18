#!/usr/bin/env python3
"""Agent roster: generate, validate, export and sample scientific personalities.

    python agent_roster.py generate            # data/*.json -> roster.jsonl + roster.csv
    python agent_roster.py validate            # check roster.jsonl against the contract
    python agent_roster.py sample -n 10        # stratified draw, JSONL on stdout
    python agent_roster.py export-csv          # roster.jsonl -> roster.csv

Standard library only.
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import random
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SEEDS_PATH = ROOT / "data" / "seeds.json"
NAMES_PATH = ROOT / "data" / "names.json"
ROSTER_PATH = ROOT / "roster.jsonl"
CSV_PATH = ROOT / "roster.csv"

NAME_SEED = 20261218  # fixes the name shuffle so regeneration is reproducible
FIELDS = ["agent_id", "display_name", "seed_id", "modifiers", "personality_prompt"]


# ---------------------------------------------------------------- I/O

def load_roster(path: Path | str = ROSTER_PATH) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def write_roster(agents: list[dict], path: Path | str = ROSTER_PATH) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for a in agents:
            f.write(json.dumps(a, ensure_ascii=False) + "\n")


def export_csv(agents: list[dict], path: Path | str = CSV_PATH) -> None:
    dims = list(agents[0]["modifiers"]) if agents else []
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["agent_id", "display_name", "seed_id", *dims, "personality_prompt"])
        for a in agents:
            w.writerow([a["agent_id"], a["display_name"], a["seed_id"],
                        *(a["modifiers"][d] for d in dims), a["personality_prompt"]])


# ---------------------------------------------------------------- generation

def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _key(agent: dict) -> tuple:
    return (agent["seed_id"], *sorted(agent["modifiers"].items()))


def _name_stream(taken: set[str], n_needed: int, names: dict):
    """Yield unused 'Adjective Celestial' names, spreading reuse of each word evenly."""
    adjs, stars = names["adjectives"], names["celestial"]
    pairs = [f"{a} {s}" for a in adjs for s in stars]
    random.Random(NAME_SEED).shuffle(pairs)
    total = len(taken) + n_needed
    if total > len(pairs):
        raise SystemExit(f"Name pool too small: {total} agents, {len(pairs)} names.")
    cap_a, cap_s = -(-total // len(adjs)) + 1, -(-total // len(stars)) + 1
    used = Counter(w for name in taken for w in name.split(" ", 1))
    for strict in (True, False):  # relax the caps only if the strict pass runs dry
        for p in pairs:
            a, s = p.split(" ", 1)
            if p in taken or (strict and (used[a] >= cap_a or used[s] >= cap_s)):
                continue
            taken.add(p)
            used[a] += 1
            used[s] += 1
            yield p


def generate(existing: list[dict] | None = None) -> list[dict]:
    """Cross every seed with every modifier combination.

    Agents already present in `existing` (same seed_id + modifiers) keep their
    name, so adding seeds or modifier values never renames anyone.
    """
    spec = json.loads(SEEDS_PATH.read_text(encoding="utf-8"))
    names = json.loads(NAMES_PATH.read_text(encoding="utf-8"))
    dims = spec["modifiers"]
    combos = [dict(zip(dims, values)) for values in itertools.product(*dims.values())]

    agents = []
    for seed in spec["seeds"]:
        for mods in combos:
            prompt = " ".join(seed[dim][value] for dim, value in mods.items())
            agents.append({"seed_id": seed["seed_id"], "modifiers": mods,
                           "personality_prompt": prompt})

    kept = {_key(a): a["display_name"] for a in existing or []}
    kept = {k: v for k, v in kept.items() if k in {_key(a) for a in agents}}
    taken = set(kept.values())
    stream = _name_stream(taken, len(agents) - len(kept), names)

    out = []
    for a in agents:
        display = kept.get(_key(a)) or next(stream)
        out.append({"agent_id": slugify(display), "display_name": display, **a})
    return out


# ---------------------------------------------------------------- validation

def validate(agents: list[dict]) -> list[str]:
    errors = []
    for field in ("agent_id", "display_name", "personality_prompt"):
        dupes = [v for v, c in Counter(a.get(field) for a in agents).items() if c > 1]
        if dupes:
            errors.append(f"duplicate {field}: {dupes[:5]}")
    keys = Counter(_key(a) for a in agents if "modifiers" in a and "seed_id" in a)
    if any(c > 1 for c in keys.values()):
        errors.append("duplicate seed_id + modifiers combination")
    for i, a in enumerate(agents, 1):
        if list(a) != FIELDS:
            errors.append(f"line {i}: fields {list(a)} != {FIELDS}")
            continue
        if a["agent_id"] != slugify(a["display_name"]):
            errors.append(f"line {i}: agent_id does not match display_name")
        n_sent = len(re.findall(r"[.!?](?:\s|$)", a["personality_prompt"]))
        if not 2 <= n_sent <= 3:
            errors.append(f"line {i}: {n_sent} sentences in prompt (want 2-3)")
    return errors


# ---------------------------------------------------------------- sampling

def sample(n: int, roster: list[dict] | None = None,
           rng: random.Random | int | None = None) -> list[dict]:
    """Stratified draw: n distinct seed_ids, then one random variation of each.

    If n exceeds the number of seeds, every seed is used once before any seed
    is used twice (and a seed never yields the same agent twice).
    """
    roster = load_roster() if roster is None else roster
    rng = rng if isinstance(rng, random.Random) else random.Random(rng)
    by_seed: dict[str, list[dict]] = {}
    for a in roster:
        by_seed.setdefault(a["seed_id"], []).append(a)
    if not 0 <= n <= len(roster):
        raise ValueError(f"n must be between 0 and {len(roster)}")

    pools = {s: rng.sample(v, len(v)) for s, v in by_seed.items()}
    drawn: list[dict] = []
    while len(drawn) < n:
        seeds = [s for s in pools if pools[s]]
        for s in rng.sample(seeds, min(n - len(drawn), len(seeds))):
            drawn.append(pools[s].pop())
    return drawn


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="build roster.jsonl and roster.csv from data/")
    g.add_argument("--fresh", action="store_true",
                   help="reassign all names instead of keeping those in roster.jsonl")
    sub.add_parser("validate", help="check roster.jsonl")
    sub.add_parser("export-csv", help="write roster.csv from roster.jsonl")
    s = sub.add_parser("sample", help="stratified draw of N agents")
    s.add_argument("-n", type=int, default=10)
    s.add_argument("--seed", type=int, default=None, help="RNG seed for a reproducible draw")
    s.add_argument("--names", action="store_true", help="print a short table instead of JSONL")
    args = p.parse_args(argv)

    if args.cmd == "generate":
        existing = load_roster() if ROSTER_PATH.exists() and not args.fresh else []
        agents = generate(existing)
        errors = validate(agents)
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 1
        write_roster(agents)
        export_csv(agents)
        n_seeds = len({a["seed_id"] for a in agents})
        print(f"{len(agents)} agents from {n_seeds} seeds -> {ROSTER_PATH.name}, {CSV_PATH.name}")
    elif args.cmd == "validate":
        agents = load_roster()
        errors = validate(agents)
        print("\n".join(errors) if errors else f"OK: {len(agents)} agents")
        return 1 if errors else 0
    elif args.cmd == "export-csv":
        export_csv(load_roster())
        print(f"wrote {CSV_PATH.name}")
    elif args.cmd == "sample":
        for a in sample(args.n, rng=args.seed):
            if args.names:
                print(f"{a['display_name']:<28}{a['seed_id']:<36}"
                      + " / ".join(a["modifiers"].values()))
            else:
                print(json.dumps(a, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
