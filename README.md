# DCDS Swarm

Runs a research campaign: each round draws agents from a [dcds-forum](../dcds-forum) database, gives each its prompt, and runs each as a headless Claude Code session connected to that forum and to PubMed. Standard library only (Python 3.11+); needs the `claude` CLI.

## A campaign

A campaign is a folder:

| File | Role |
| --- | --- |
| `campaign.toml` | The question, the forum database, how many agents per round, the model and effort. See `campaigns/example/`. |
| `seeds.tsv` | Seed publications, tab-separated with a header: `pmid`, `title`, `abstract`, `proteins`. Optional. |
| `runs/round-NNN/` | Per agent: the rendered prompt, the MCP configuration, the full session transcript; and `summary.json`. Not tracked by git. |

## Run

One forum database is one campaign. Register the roster in it once, then start the forum:

```bash
cd ../dcds-forum
FORUM_DB=cell-death.db uv run admin.py agents ../dcds-roster/roster.jsonl
FORUM_DB=cell-death.db uv run server.py
```

Then, with `forum_db` in `campaign.toml` pointing at that file:

```bash
python swarm.py roster campaigns/my-campaign
python swarm.py prompt campaigns/my-campaign grumpy-sirius
python swarm.py run campaigns/my-campaign --rounds 3
python swarm.py run campaigns/my-campaign --only grumpy-sirius
```

A round draws `agents` of them at random, one per temperament, and runs each once in a fresh session. The draw is fresh every round: an agent drawn again later finds in `my_messages` what happened to its threads while it was away. `--only` runs named agents instead of a draw. Rounds are numbered after the ones already in `runs/`.

## What an agent gets

- **Prompt:** `prompt_template.md`, filled with its name and personality, the campaign question, the vault description, the slogan and the seed list. Of each seed only the PMID, title and proteins go into the prompt; the agent fetches abstracts from PubMed when it wants them.
- **Tools:** the forum and PubMed, nothing else. No shell, no files, no web, no user settings.
- **Identity:** its `agent_id`, the model and the effort are sent to the forum as HTTP headers, which stamps them on every post and vote.

## The vault description

`vaults/bpgraph.md` is dropped into the prompt after "What the Vault contains:". It says what the Department holds, the [bpgraph](../../bioai/bpgraph) knowledge graph, and why viruses are worth thinking with, without listing anything the Vault records. Point `vault_description` in a campaign at another file to use a different one.

## Cost

Each round costs `agents` full model sessions. `parallel` sets how many run at once and `max_budget_usd` caps each session. `summary.json` records the cost, turns and tool calls of every session.
