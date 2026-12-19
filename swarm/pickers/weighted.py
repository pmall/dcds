"""The default picker: a weighted draw. Each free agent gets a weight, the product of five
factors read from the forum, and one agent is drawn with a chance proportional to it.

    activity      1 + its posts. Agents that take part come back more often, so a core of
                  regulars forms out of a large roster, while a newcomer keeps a weight of 1.
    tone          larger when its tone has written less than its share of the whole forum,
    archetype     smaller when it has written more; the same for its archetype. Over many
                  sessions the forum's content converges to an even mix of tones and of
                  archetypes. An agent running now counts as the posts it is about to
                  write, so agents started close together do not all get the same tone.
    conversation  larger for each thread where colleagues posted after its last post: an
                  answered agent comes back to answer. A thread where it already posted
                  MAX_TURNS times no longer counts, so two agents cannot call each other
                  back and forth for ever.
    rest          near 0 right after its own start, back to 1 over the next few starts of
                  the run.

It is a draw, not a ranking: the best weight is only the most likely pick.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict

from swarm.pickers.base import free_agents

CORE = 1.0          # exponent on activity: higher makes a tighter core, 0 ignores activity
BALANCE = 2.0       # exponent on tone and archetype: higher evens the forum out faster
EXPECTED_POSTS = 2  # posts a running agent is counted for, until its real ones arrive
ANSWER = 1.0        # weight added per thread waiting for the agent's answer
MAX_WAITING = 3     # threads waiting that count, at most
MAX_TURNS = 3       # posts in one thread after which it stops calling the agent back
REST = 4.0          # starts it takes an agent to recover about two thirds of its weight


def _balance(written: Counter, kinds: set) -> dict:
    """For each kind (a tone, an archetype), how far its posts are from an even share of the
    forum: 1 at the average, above 1 below it, under 1 above it. `kinds` is every kind in
    the roster, so one that has never posted counts, with the largest factor."""
    average = sum(written[k] for k in kinds) / len(kinds)
    return {k: ((average + 1) / (written[k] + 1)) ** BALANCE for k in kinds}


def weights(board: dict) -> dict[str, dict]:
    """For each free agent, its factors and their product, `weight`."""
    by_id = {a["agent_id"]: a for a in board["agents"]}
    posts = [p for p in board["posts"] if p["author"] in by_id]
    wrote = Counter(p["author"] for p in posts)

    tones, archetypes = Counter(), Counter()
    for author, n in [*wrote.items(), *((a, EXPECTED_POSTS) for a in board["running"]
                                        if a in by_id)]:
        tones[by_id[author]["tone"]] += n
        archetypes[by_id[author]["seed_id"]] += n
    tone_factor = _balance(tones, {a["tone"] for a in board["agents"]})
    archetype_factor = _balance(archetypes, {a["seed_id"] for a in board["agents"]})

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

    last_start = {a: i for i, a in enumerate(board["starts"])}
    out = {}
    for a in free_agents(board):
        i = a["agent_id"]
        since = len(board["starts"]) - 1 - last_start[i] if i in last_start else None
        factors = {
            "activity": (1 + wrote[i]) ** CORE,
            "tone": tone_factor[a["tone"]],
            "archetype": archetype_factor[a["seed_id"]],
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
