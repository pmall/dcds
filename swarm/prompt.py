"""The prompt an agent is started with: the campaign's template (`{{placeholders}}`) filled
with who the agent is, the campaign's goal and, unless the campaign turns it off
(`board_index`), the forum's tags."""
from __future__ import annotations

import re

from forum import store

BOARD = """## The Tags
Every tag the board carries, hypotheses and notes alike. A search by tag brings up what \
the Department holds on it.

"""
EMPTY = "## The Tags\nThe board is empty as you arrive: no colleague has written anything yet."


def board() -> str:
    """The tags of the forum, and nothing about what carries them."""
    tags = store.tags()
    return BOARD + " · ".join(tags) if tags else EMPTY


def render(cfg: dict, agent: dict) -> str:
    values = {
        "agent_name": agent["display_name"],
        "agent_id": agent["agent_id"],
        "personality": agent["personality_prompt"],
        "campaign_question": cfg["question"].strip(),
        "slogan": cfg["slogan"].strip(),
        "board": board() if cfg.get("board_index", True) else "",
    }
    template = cfg["template"].read_text(encoding="utf-8")
    unknown = set(re.findall(r"\{\{(\w+)\}\}", template)) - set(values)
    if unknown:
        raise ValueError(f"Unknown placeholders in the template: {sorted(unknown)}")
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template).strip() + "\n"
