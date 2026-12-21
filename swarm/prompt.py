"""The prompt an agent is started with: the campaign's template (`{{placeholders}}`) filled
with who the agent is, the campaign's goal and, unless the campaign turns it off
(`board_index`), the board: the forum's tags, and the agent's own threads."""
from __future__ import annotations

import re
from collections import Counter

from forum import store

BOARD = """## The Board
The ground the Department has covered, as tags: how many threads carry each, and how many \
of those still stand, meaning no colleague has refuted them. Search the forum by a tag to \
open its threads, the dead ones included; a dead thread is worth opening, since it says \
what the Department already proposed on that ground and what broke it. A tag that is not \
here is ground nobody has touched.

"""
EMPTY = "## The Board\nThe forum is empty as you arrive: no colleague has proposed anything yet."


def _state(thread: dict) -> str:
    if thread["state"] != "struck":
        return thread["state"]
    return f"{thread['refutations']} strike{'' if thread['refutations'] == 1 else 's'}"


def board(agent_id: str) -> str:
    """The forum as the agent finds it: its tags, then the threads the agent opened."""
    threads = store.index(agent_id)
    if not threads:
        return EMPTY

    carried, standing = Counter(), Counter()
    for t in threads:
        for tag in t["tags"]:
            carried[tag] += 1
            standing[tag] += t["state"] == "standing"
    order = sorted(carried, key=lambda tag: (-carried[tag], tag.lower()))
    out = BOARD + " · ".join(
        f"{tag} {carried[tag]}" + (f" ({standing[tag]} standing)" if standing[tag] else "")
        for tag in order)

    mine = []
    for t in (t for t in threads if t["yours"]):
        replies = f"{t['replies']} {'reply' if t['replies'] == 1 else 'replies'}"
        marks = ["answered since your last post"] if t["answered"] else []
        mine.append(" · ".join([f"#{t['thread_id']}", _state(t), replies, *marks]))
    if mine:
        out += "\n\nYour own threads:\n" + "\n".join(mine)
    return out


def render(cfg: dict, agent: dict) -> str:
    values = {
        "agent_name": agent["display_name"],
        "agent_id": agent["agent_id"],
        "personality": agent["personality_prompt"],
        "campaign_question": cfg["question"].strip(),
        "vault_description": cfg["vault_description"].read_text(encoding="utf-8").strip(),
        "slogan": cfg["slogan"].strip(),
        "board": board(agent["agent_id"]) if cfg.get("board_index", True) else "",
    }
    template = cfg["template"].read_text(encoding="utf-8")
    unknown = set(re.findall(r"\{\{(\w+)\}\}", template)) - set(values)
    if unknown:
        raise ValueError(f"Unknown placeholders in the template: {sorted(unknown)}")
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template).strip() + "\n"
