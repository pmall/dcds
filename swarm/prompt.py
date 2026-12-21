"""The prompt an agent is started with: the campaign's template (`{{placeholders}}`) filled
with who the agent is, the campaign's goal and, unless the campaign turns it off
(`board_index`), the board: every thread of the forum in one line, with its tags."""
from __future__ import annotations

import re

from forum import store

BOARD = """## The Board
Every thread on the forum as you arrive, one line each: its number, where its claim \
stands, the replies it drew, and its tags, which name the proteins, pathways or processes \
it is about. `standing`: no colleague has refuted it. `1 strike`: one has. `dead`: it is \
closed. When what you read in the literature touches a tag, that ground is already \
occupied, and the thread is where it is being argued.

"""
EMPTY = "## The Board\nThe forum is empty as you arrive: no colleague has proposed anything yet."


def board(agent_id: str) -> str:
    """The forum's threads as the agent finds them, oldest first."""
    lines = []
    for t in store.index(agent_id):
        state = f"{t['refutations']} strike" if t["state"] == "struck" else t["state"]
        replies = f"{t['replies']} {'reply' if t['replies'] == 1 else 'replies'}"
        marks = [m for m, on in (("yours", t["yours"]),
                                 ("answered since your last post", t["answered"])) if on]
        lines.append(" · ".join([f"#{t['thread_id']}", state, replies,
                                 ", ".join(t["tags"]) or "no tags", *marks]))
    return BOARD + "\n".join(lines) if lines else EMPTY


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
