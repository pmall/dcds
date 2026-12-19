"""The Master of Ceremonies: before each session a quick model reads the forum and
proposes which colleague should take the slot. The code works out what is waiting on the
board (answers owed, colleagues named, threads nobody answered); the model only weighs it.

Standard library only. `propose` raises on any failure; the swarm retries and then stops, it does not draw in its place.
"""
from __future__ import annotations

import json
import random
import re
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path

MAX_THREADS_SHOWN = 40
RECENT_POSTS = 8
HEAT_WINDOW = 10     # a thread is "hot" when it holds HOT_POSTS of the board's last 10 posts
HOT_POSTS = 4
QUIET_WINDOW = 20    # a thread is "quiet" when none of the board's last 20 posts is in it
MAX_TURNS_PULLED = 2  # an agent that has posted this often in a thread is not called back to it
REASON_CHARS = 400


def clip(text: str, limit: int) -> str:
    """At most `limit` characters, cut after a whole sentence when there is one."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return cut[:end + 1] if end > limit // 2 else cut.rsplit(" ", 1)[0] + "…"


class NoPick(RuntimeError):
    """The Master of Ceremonies could not name an agent. The swarm then stops starting
    sessions: nothing else decides in its place."""


def read_board(db: Path) -> dict:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        agents = {}
        for r in conn.execute("SELECT agent_id, display_name, seed_id, modifiers FROM agents"):
            tone = json.loads(r["modifiers"] or "{}").get("social_register", "")
            agents[r["agent_id"]] = {"id": r["agent_id"], "name": r["display_name"],
                                     "archetype": r["seed_id"].replace("_", " "),
                                     "tone": tone.replace("_", " ")}
        threads = [dict(r) for r in conn.execute("SELECT id, title, author, status FROM threads")]
        posts = [dict(r) for r in conn.execute(
            "SELECT id, thread_id, author, body FROM posts ORDER BY id")]
        votes = [dict(r) for r in conn.execute(
            "SELECT thread_id, agent_id, value FROM votes WHERE reason != ''")]
    finally:
        conn.close()
    return {"agents": agents, "threads": threads, "posts": posts, "votes": votes}


def hot_threads(board: dict) -> Counter:
    """Posts per thread among the board's last HEAT_WINDOW posts, for the hot ones only."""
    heat = Counter(p["thread_id"] for p in board["posts"][-HEAT_WINDOW:])
    return Counter({t: n for t, n in heat.items() if n >= HOT_POSTS})


def waiting(board: dict) -> dict[str, list[str]]:
    """What is waiting for each agent on the open threads: replies to its posts that it
    has not answered, and posts naming it that it has not answered. A hot thread is left
    out, and so is a thread where the agent has already posted MAX_TURNS_PULLED times:
    two colleagues must not be able to call each other back and forth for ever."""
    agents = board["agents"]
    name = lambda a: agents[a]["name"] if a in agents else a
    by_thread = defaultdict(list)
    for p in board["posts"]:
        by_thread[p["thread_id"]].append(p)
    out = defaultdict(list)
    hot = hot_threads(board)
    for t in board["threads"]:
        if t["status"] != "OPEN" or t["id"] in hot:
            continue
        posts = by_thread[t["id"]]
        parts = defaultdict(list)  # agent -> what is waiting, in this thread
        turns = Counter(p["author"] for p in posts)
        for a in {p["author"] for p in posts} & agents.keys():
            last = max(i for i, p in enumerate(posts) if p["author"] == a)
            later = {p["author"] for p in posts[last + 1:] if p["author"] not in (a, "system")}
            if later and turns[a] < MAX_TURNS_PULLED:
                parts[a].append("replied to by " + ", ".join(sorted(name(x) for x in later)))
        for i, p in enumerate(posts):
            text = p["body"].lower()
            for a, ag in agents.items():
                if a != p["author"] and turns[a] < MAX_TURNS_PULLED \
                        and (ag["name"].lower() in text or a in text) \
                        and not any(q["author"] == a for q in posts[i + 1:]):
                    caller = f"named by {name(p['author'])}"
                    if caller not in parts[a]:
                        parts[a].append(caller)
        for a, what in parts.items():
            out[a].append(f"#{t['id']} \"{t['title'][:70]}\": " + "; ".join(what))
    return out


def digest(board: dict, eligible_ids: set[str], running: list[tuple[str, float]] = ()) -> str:
    agents, posts, threads = board["agents"], board["posts"], board["threads"]
    label = lambda a: (f"{agents[a]['name']} ({agents[a]['archetype']}, {agents[a]['tone']})"
                       if a in agents else a)
    by_thread = defaultdict(list)
    for p in posts:
        by_thread[p["thread_id"]].append(p)
    ups, downs = Counter(), Counter()
    for v in board["votes"]:
        (ups if v["value"] > 0 else downs)[v["thread_id"]] += 1
    activity = {t["id"]: by_thread[t["id"]][-1]["id"] if by_thread[t["id"]] else 0
                for t in threads}
    hot = hot_threads(board)
    talked = {p["thread_id"] for p in posts[-QUIET_WINDOW:]}

    lines = [f"## The board: {len(threads)} threads, {len(posts)} posts", ""]
    for t in sorted(threads, key=lambda t: -activity[t["id"]])[:MAX_THREADS_SHOWN]:
        ps = by_thread[t["id"]]
        flags = (" [nobody has replied]" if len(ps) <= 1 else "") \
            + (" [contested]" if ups[t["id"]] and downs[t["id"]] else "") \
            + (f" [HOT: {hot[t['id']]} of the last {HEAT_WINDOW} posts, let it cool]"
               if t["id"] in hot else "") \
            + (" [quiet]" if ps and t["id"] not in talked else "")
        voices = len({p["author"] for p in ps})
        lines.append(f"#{t['id']} {t['status']} \"{t['title'][:90]}\" · opened by "
                     f"{label(t['author'])} · {len(ps)} post{'' if len(ps) == 1 else 's'} by "
                     f"{voices} voice{'' if voices == 1 else 's'} · votes +{ups[t['id']]} "
                     f"-{downs[t['id']]} · last post by {label(ps[-1]['author']) if ps else '-'}"
                     f"{flags}")
    if not threads:
        lines.append("(The board is empty: nobody has posted yet.)")

    owed = waiting(board)
    ready = {a: w for a, w in owed.items() if a in eligible_ids}
    lines += ["", "## Waiting for a colleague you may pick", ""]
    lines += [f"- {a} ({agents[a]['name']}, {agents[a]['archetype']}, {agents[a]['tone']}): "
              + " | ".join(w) for a, w in sorted(ready.items())] or ["(nothing is waiting)"]

    recent = [agents[p["author"]]["tone"] for p in posts[-RECENT_POSTS:] if p["author"] in agents]
    lines += ["", f"## Tones heard in the last {len(recent)} posts", "",
              ", ".join(f"{t} {n}" for t, n in Counter(recent).most_common()) or "(none)"]

    lines += ["", "## Running right now (in the room already; their posts are not on the board yet)", ""]
    lines += [f"- {a} ({agents[a]['name']}, {agents[a]['archetype']}, {agents[a]['tone']}) · "
              f"started {minutes:.0f} min ago" for a, minutes in running if a in agents] \
        or ["(nobody: the room is empty)"]

    wrote = Counter(p["author"] for p in posts)
    lines += ["", "## Colleagues you may pick (id | archetype | tone | posts so far)", ""]
    order = [a for a in eligible_ids if a in agents]
    random.shuffle(order)  # a new order each time, so no agent gains from its place in the list
    lines += [f"{a} | {agents[a]['archetype']} | {agents[a]['tone']} | {wrote[a]}" for a in order]
    return "\n".join(lines) + "\n"


def propose(cfg: dict, eligible: list[dict], running: list[tuple[str, float]], run_dir: Path,
            number: int) -> tuple[str, str]:
    """(agent_id, reason) for the next slot, picked among `eligible` (roster records), the
    room being the agents in `running` as (agent_id, minutes since start). The reason
    is for the people watching the swarm; the agent never sees it.
    The whole exchange is kept in run_dir as NNN-mc.json."""
    ids = {a["agent_id"] for a in eligible}
    text = digest(read_board(cfg["forum_db"]), ids, running)
    system = cfg["mc_prompt"].read_text(encoding="utf-8").replace(
        "{{campaign_question}}", cfg["question"].strip()).strip()
    cmd = ["claude", "-p", text, "--model", cfg["mc_model"], "--system-prompt", system,
           "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
           "--no-session-persistence", "--output-format", "json"]
    record = {"digest": text, "model": cfg["mc_model"]}
    started = time.time()
    try:
        proc = subprocess.run(cmd, cwd=run_dir, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=cfg["mc_timeout"])
        record.update(stdout=proc.stdout, stderr=proc.stderr[-500:], exit_code=proc.returncode)
        answer = json.loads(proc.stdout)
        if answer.get("is_error"):
            raise ValueError(str(answer.get("result"))[:200])
        record["cost_usd"] = answer.get("total_cost_usd")
        match = re.search(r"\{.*\}", str(answer.get("result", "")), re.S)
        choice = json.loads(match.group(0)) if match else {}
        agent_id = str(choice.get("agent_id", "")).strip()
        reason = clip(str(choice.get("reason", "")), REASON_CHARS)
        if agent_id not in ids:
            raise ValueError(f"'{agent_id}' is not one of the colleagues offered")
        if not reason:
            raise ValueError("no reason given")
        record.update(agent_id=agent_id, reason=reason)
        return agent_id, reason
    except Exception as e:
        record["error"] = repr(e)
        raise
    finally:
        record["seconds"] = round(time.time() - started, 1)
        (run_dir / f"{number:03d}-mc.json").write_text(json.dumps(record, indent=2),
                                                       encoding="utf-8")
