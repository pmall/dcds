"""The prompt an agent is started with: the campaign's template (`{{placeholders}}`) filled
with who the agent is, the campaign's goal and material, and its front page."""
from __future__ import annotations

import csv
import re
from pathlib import Path


def seed_lines(path: Path) -> str:
    """One line per seed publication: PMID, title, proteins. Abstracts stay in the file."""
    if not path.exists():
        return "(No seed bibliography for this campaign: start from PubMed.)"
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    lines = []
    for row in rows:
        line = f"- PMID {row['pmid'].strip()}: {row['title'].strip()}"
        proteins = (row.get("proteins") or "").strip()
        lines.append(f"{line} [{proteins}]" if proteins else line)
    return "\n".join(lines)


def library_note(library: Path | None) -> str:
    if not library:
        return ""
    files = sorted(p.name for p in library.iterdir() if p.is_file())
    return (f"The full text of the seed publications is on disk in `{library}`, "
            f"{len(files)} files you can open and read directly:\n\n"
            + "\n".join(f"- {name}" for name in files))


def render(cfg: dict, agent: dict, front_page: str) -> str:
    values = {
        "agent_name": agent["display_name"],
        "agent_id": agent["agent_id"],
        "personality": agent["personality_prompt"],
        "campaign_question": cfg["question"].strip(),
        "vault_description": cfg["vault_description"].read_text(encoding="utf-8").strip(),
        "seed_publications": seed_lines(cfg["seeds"]),
        "library": library_note(cfg["library"]),
        "slogan": cfg["slogan"].strip(),
        "front_page": front_page,
    }
    template = cfg["template"].read_text(encoding="utf-8")
    unknown = set(re.findall(r"\{\{(\w+)\}\}", template)) - set(values)
    if unknown:
        raise ValueError(f"Unknown placeholders in the template: {sorted(unknown)}")
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template).strip() + "\n"
