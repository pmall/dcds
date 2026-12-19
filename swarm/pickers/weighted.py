"""The default picker: a weighted draw. Each free agent gets a weight, the product of five
factors read from the forum, and one agent is drawn with a chance proportional to it.

    activity      1 + its posts. Agents that take part come back more often, so a core of
                  regulars forms out of a large roster, while a newcomer keeps a weight of 1.
    variety       smaller when its tone or its archetype is already common among the forum's
                  last posts and the agents running now, so the core stays mixed.
    conversation  larger for each thread where colleagues posted after its last post: an
                  answered agent comes back to answer. A thread where it already posted
                  MAX_TURNS times no longer counts, so two agents cannot call each other
                  back and forth for ever.
    rest          near 0 right after its own session, back to 1 over the next few starts.

It is a draw, not a ranking: the best weight is only the most likely pick.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict

from swarm.pickers.base import free_agents

CORE = 1.0          # exponent on activity: higher makes a tighter core, 0 ignores activity
RECENT_POSTS = 12   # the forum's last posts whose tones and archetypes count for variety
ANSWER = 1.0        # weight added per thread waiting for the agent's answer
MAX_WAITING = 3     # threads waiting that count, at most
MAX_TURNS = 3       # posts in one thread after which it stops calling the agent back
REST = 4.0          # starts it takes an agent to recover about two thirds of its weight


def weights(board: dict) -> dict[str, dict]:
    """For each free agent, its factors and their product, `weight`."""
    by_id = {a["agent_id"]: a for a in board["agents"]}
    posts = [p for p in board["posts"] if p["author"] in by_id]
    wrote = Counter(p["author"] for p in posts)

    running = [s["agent_id"] for s in board["sessions"] if s["ended_at"] is None]
    heard = [p["author"] for p in posts[-RECENT_POSTS:]] + [a for a in running if a in by_id]
    tones = Counter(by_id[a]["tone"] for a in heard)
    archetypes = Counter(by_id[a]["seed_id"] for a in heard)

    open_threads = {t["id"] for t in board["threads"] if t["status"] == "OPEN"}
    by_thread = defaultdict(list)
    for p in board["posts"]:  # the system's posts count as answers too
        if p["thread_id"] in open_threads:
            by_thread[p["thread_id"]].append(p["author"])
    waiting = Counter()
    for authors in by_thread.values():
        for a in set(authors) & by_id.keys():
            last = len(authors) - 1 - authors[::-1].index(a)
            if last < len(authors) - 1 and authors.count(a) < MAX_TURNS:
                waiting[a] += 1

    last_session = {s["agent_id"]: i for i, s in enumerate(board["sessions"])}
    out = {}
    for a in free_agents(board):
        i = a["agent_id"]
        since = len(board["sessions"]) - 1 - last_session[i] if i in last_session else None
        factors = {
            "activity": (1 + wrote[i]) ** CORE,
            "variety": 1 / ((1 + tones[a["tone"]]) * (1 + archetypes[a["seed_id"]])),
            "conversation": 1 + ANSWER * min(waiting[i], MAX_WAITING),
            "rest": 1.0 if since is None else 1 - math.exp(-since / REST),
        }
        out[i] = {**factors, "weight": math.prod(factors.values())}
    return out


def pick(board, rng):
    scored = weights(board)
    ids = list(scored)
    total = sum(s["weight"] for s in scored.values())
    if total <= 0:  # every free agent has just run: all the same
        chosen, chance = rng.choice(ids), 1 / len(ids)
    else:
        chosen = rng.choices(ids, weights=[scored[i]["weight"] for i in ids])[0]
        chance = scored[chosen]["weight"] / total
    return chosen, {"picker": "weighted", "chance": round(chance, 4),
                    **{k: round(v, 3) for k, v in scored[chosen].items()}}
