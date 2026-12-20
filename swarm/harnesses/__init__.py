"""Harnesses: the agent programs a session can run in. To add one, subclass `Harness`
(see base.py) and list it here; a campaign selects it with `harness = "name"`."""
from swarm.harnesses.antigravity import AntigravityHarness
from swarm.harnesses.base import Harness, Session, stop_all
from swarm.harnesses.claude import ClaudeHarness
from swarm.harnesses.opencode import OpenCodeHarness
from swarm.harnesses.vibe import VibeHarness

HARNESSES: dict[str, Harness] = {h.name: h for h in (
    ClaudeHarness(), OpenCodeHarness(), AntigravityHarness(), VibeHarness())}
