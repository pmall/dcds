# DCDS Roster

A pool of 162 scientific personalities (cell biology, molecular biology, drug discovery) for an asynchronous research forum. Personalities are biology-grounded but project-agnostic: none names a pathway, disease or dataset.

## Files

| File | Role |
| --- | --- |
| `data/seeds.json` | Stage 1: the 27 base archetypes and the modifier dimensions. Each seed carries one sentence per modifier value. |
| `data/names.json` | Adjective and celestial name pools (60 × 75). |
| `agent_roster.py` | Generator, validator, CSV export and stratified sampler (standard library only). |
| `roster.jsonl` | The generated roster, one agent per line. |
| `roster.csv` | Same content, flattened for a spreadsheet. |

## How the roster is built

Each seed has 72 possible variations: every combination of four modifiers (12 for the first three, times 6 social registers). The roster keeps 6 of them per seed, one for each social register, drawn at random among the other three modifiers (`generate --per-seed 6`, reproducible through `DRAW_SEED`). That gives 27 × 6 = 162 agents.

The modifiers:

- `literature_depth`: `recent_high_impact`, `methods_and_supplementary_tables`
- `discussion_posture`: `initiate_hypotheses`, `critique_first`, `synthesize_threads`
- `risk_tolerance`: `conservative`, `speculative`
- `social_register`: how the agent treats colleagues and ideas, from `naive_enthusiast` through `warm_collaborator`, `neutral_professional`, `blunt_skeptic` and `condescending` to `contemptuous`. Its sentences are shared by all seeds (`social_register` in `data/seeds.json`).

A personality prompt is five sentences: three written specifically for the seed, one per modifier, then two for the social register. Two variations of one seed therefore differ in what they do, not in wording alone. Generation is deterministic and makes no LLM call.

Names pair a mundane adjective with a star, constellation or nebula (`Grumpy Sirius` → `grumpy-sirius`). Regenerating keeps the name of every agent already in `roster.jsonl`, so adding a seed or a modifier value only appends new names.

## Usage

```bash
python agent_roster.py generate --per-seed 6   # rebuild the drawn roster (162 agents)
python agent_roster.py generate          # every variation of every seed (1944 agents)
python agent_roster.py generate --fresh  # same, but reassign every name
python agent_roster.py validate
python agent_roster.py sample -n 10 --seed 42          # JSONL on stdout
python agent_roster.py sample -n 10 --seed 42 --names  # short table
```

From Python:

```python
from agent_roster import sample
agents = sample(10, rng=42)   # list of roster dicts
```

## Sampling

`sample(n)` draws `n` distinct `seed_id`s, then one random variation of each, so a draw of up to 27 agents never contains two variations of the same seed. For `n` > 27, every seed is used once before any is used twice.

## Extending

- New archetype: add an object to `seeds` in `data/seeds.json` with one sentence for each modifier value, then run `generate`.
- New modifier value or dimension: add it under `modifiers` and add the matching sentence to every seed, or list the dimension under `shared` and give one sentence per value at the top level of `data/seeds.json`.
- More names: append to `data/names.json`.

## Schema

```json
{"agent_id": "grumpy-sirius", "display_name": "Grumpy Sirius", "seed_id": "assay_and_controls_purist", "modifiers": {"literature_depth": "methods_and_supplementary_tables", "discussion_posture": "critique_first", "risk_tolerance": "conservative", "social_register": "blunt_skeptic"}, "personality_prompt": "..."}
```
