"""The plainest picker: every free agent has the same chance."""
from swarm.pickers.base import free_agents


def pick(board, rng):
    free = free_agents(board)
    return rng.choice(free)["agent_id"], {"picker": "uniform", "chance": round(1 / len(free), 4)}
