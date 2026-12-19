"""Pickers: how a job chooses its agent. To add one, write a module with a `pick` function
(see base.py) and list it here; a campaign selects it with `picker = "name"`."""
from swarm.pickers import uniform, weighted
from swarm.pickers.base import NoAgent, Picker, free_agents

PICKERS: dict[str, Picker] = {
    "weighted": weighted.pick,
    "uniform": uniform.pick,
}
