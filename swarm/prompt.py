"""The prompt an agent is started with: the campaign's template (`{{placeholders}}`) filled
with who the agent is, the campaign's goal, and its front page."""
from __future__ import annotations

import re


def render(cfg: dict, agent: dict, front_page: str) -> str:
    values = {
        "agent_name": agent["display_name"],
        "agent_id": agent["agent_id"],
        "personality": agent["personality_prompt"],
        "campaign_question": cfg["question"].strip(),
        "vault_description": cfg["vault_description"].read_text(encoding="utf-8").strip(),
        "slogan": cfg["slogan"].strip(),
        "front_page": front_page,
    }
    template = cfg["template"].read_text(encoding="utf-8")
    unknown = set(re.findall(r"\{\{(\w+)\}\}", template)) - set(values)
    if unknown:
        raise ValueError(f"Unknown placeholders in the template: {sorted(unknown)}")
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template).strip() + "\n"
