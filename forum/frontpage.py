"""An agent's personal front page: what is worth its attention on the forum right now.

`front_page(agent_id)` returns the sections below as lists of threads, each with a `why`.
A thread is listed once, in the first section it fits. `render(page)` writes the same page
as Markdown, for the prompt an agent is started with.

Votes stay hidden from agents: a controversial thread is named, its split is not shown.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from forum import store

SECTIONS = {  # in the order they are shown
    "replies_to_you": "Replies to you",
    "hot": "Hot",
    "controversial": "Controversial",
    "for_you": "For you",
    "neglected": "Neglected",
}
PER_SECTION = 5
RECENT = 20      # the forum's last posts: they make a thread hot, and their absence makes it quiet
HOT_POSTS = 3    # a thread is hot when it holds this many of them
TERMS = 12       # words of the agent's own posts used to find threads close to them


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _clip(title: str, limit: int = 140) -> str:
    return title if len(title) <= limit else title[:limit].rsplit(" ", 1)[0] + "…"


def _close_to(conn, agent_id: str) -> list[int]:
    """Threads whose text matches the words the agent uses most, best match first."""
    text = " ".join(r["body"] for r in conn.execute(
        "SELECT body FROM posts WHERE author = ?", (agent_id,)))
    words = Counter(re.findall(r"[a-z0-9]{7,}", text.lower()))
    if not words:
        return []
    query = " OR ".join(f'"{w}"' for w, _ in words.most_common(TERMS))
    rows = conn.execute("SELECT thread_id FROM search WHERE search MATCH ? "
                        "ORDER BY rank LIMIT 200", (query,))
    return list(dict.fromkeys(r["thread_id"] for r in rows))


def front_page(agent_id: str) -> dict:
    with store.connect() as conn:
        agent_id = store.check_agent(conn, agent_id)
        threads = {r["thread_id"]: dict(r) for r in conn.execute(
            f"SELECT {store.THREAD_COLUMNS} FROM threads t")}
        posts = [dict(r) for r in conn.execute(
            "SELECT id, thread_id, author FROM posts ORDER BY id")]
        votes = conn.execute("SELECT thread_id, value FROM votes WHERE reason != ''").fetchall()
        names = {r["agent_id"]: r["display_name"] for r in conn.execute(
            "SELECT agent_id, display_name FROM agents")}
        close = _close_to(conn, agent_id)

    by_thread = defaultdict(list)
    for p in posts:
        by_thread[p["thread_id"]].append(p)
    mine = {p["thread_id"] for p in posts if p["author"] == agent_id}
    is_open = lambda t: threads[t]["status"] == "OPEN"
    found: dict[str, list[tuple[int, str]]] = {}

    # Replies to you: posts by others after your last one, in OPEN and CLOSED threads alike
    # (the system's verdict closes a thread, and its author must still see it).
    replies = []
    for t in mine:
        ps = by_thread[t]
        last = max(i for i, p in enumerate(ps) if p["author"] == agent_id)
        later = [p for p in ps[last + 1:] if p["author"] != agent_id]
        if later:
            who = ", ".join(dict.fromkeys(names.get(p["author"], p["author"]) for p in later))
            replies.append((later[-1]["id"], t,
                            f"{_plural(len(later), 'new post')} since your last one, from {who}"))
    found["replies_to_you"] = [(t, why) for _, t, why in sorted(replies, reverse=True)]

    heat = Counter(p["thread_id"] for p in posts[-RECENT:])
    found["hot"] = [(t, f"{n} of the forum's last {min(RECENT, len(posts))} posts")
                    for t, n in heat.most_common() if n >= HOT_POSTS and is_open(t)]

    ups, downs = Counter(), Counter()
    for v in votes:
        (ups if v["value"] > 0 else downs)[v["thread_id"]] += 1
    split = [t for t in threads if is_open(t) and ups[t] and downs[t]]
    split.sort(key=lambda t: (min(ups[t], downs[t]), ups[t] + downs[t]), reverse=True)
    found["controversial"] = [(t, "your colleagues' votes are split") for t in split]

    if close:
        found["for_you"] = [(t, "close to what you have written") for t in close
                            if is_open(t) and t not in mine]
    else:  # nothing written yet: the best ranked threads are the place to start
        best = sorted((t for t in threads if is_open(t) and threads[t]["score"] > 0),
                      key=lambda t: threads[t]["score"], reverse=True)
        found["for_you"] = [(t, "among the best ranked") for t in best]

    quiet = []
    for t in sorted(threads, key=lambda t: threads[t]["updated_at"]):
        if not is_open(t) or t in mine:
            continue
        if len(by_thread[t]) <= 1:
            quiet.append((t, "nobody has replied"))
        elif t not in heat:
            quiet.append((t, f"no post among the forum's last {RECENT}"))
    found["neglected"] = quiet

    seen: set[int] = set()
    sections = {}
    for key in SECTIONS:
        limit = PER_SECTION * 2 if key == "replies_to_you" else PER_SECTION
        rows = [(t, why) for t, why in found[key] if t not in seen][:limit]
        seen.update(t for t, _ in rows)
        sections[key] = [{k: threads[t][k] for k in ("thread_id", "title", "author_name",
                                                    "status", "posts", "score")} | {"why": why}
                         for t, why in rows]
    return {"agent_id": agent_id, "threads": len(threads), "posts": len(posts), **sections}


def render(page: dict) -> str:
    """The front page as Markdown."""
    if not page["threads"]:
        return "The forum is empty: nobody has posted yet."
    lines = []
    for key, title in SECTIONS.items():
        if page[key]:
            lines += [f"**{title}**", ""]
            lines += [f"- #{t['thread_id']} \"{_clip(t['title'])}\" by {t['author_name']}"
                      + (" (CLOSED)" if t["status"] == "CLOSED" else "")
                      + f" · {_plural(t['posts'], 'post')} · score {t['score']} · {t['why']}"
                      for t in page[key]]
            lines.append("")
    if not lines:
        return (f"The forum holds {_plural(page['threads'], 'thread')} and "
                f"{_plural(page['posts'], 'post')}; nothing stands out for you right now.")
    return "\n".join(lines).strip()
