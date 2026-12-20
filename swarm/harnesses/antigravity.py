"""Google's Antigravity CLI, headless (`agy -p`). It reads .agents/mcp_config.json from its
working directory, so each session gets a folder of its own, holding its MCP servers. The
model is an id from `agy models`, which often carries the effort already
(gemini-4-neon-high); the effort is then '' for none. It prints token counts but no cost."""
import json

from swarm.harnesses.base import Harness, Session


class AntigravityHarness(Harness):
    name = "antigravity"
    default_effort = ""

    def command(self, s: Session):
        work = s.run_dir / s.stem
        (work / ".agents").mkdir(parents=True)
        servers = {name: {"serverUrl": server["url"], "headers": server.get("headers", {})}
                   for name, server in s.mcp_servers.items()}
        (work / ".agents" / "mcp_config.json").write_text(
            json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
        cmd = ["agy", "-p", s.prompt, "--model", s.model,
               "--dangerously-skip-permissions", "--output-format", "stream-json"]
        if s.effort:
            cmd += ["--effort", s.effort]
        return cmd, work

    def outcome(self, events, s: Session) -> dict:
        result, calls, turns = {}, {}, 0
        for event in events:
            step = event.get("step_update") or {}
            if event.get("event") == "result":
                result = event.get("result") or {}
            elif step.get("state") != "DONE":
                continue  # a step is printed when it starts and again when it ends
            elif step.get("step_type") == "agent_response":
                turns += 1
            elif step.get("step_type") == "tool":
                name = str(step.get("tool_name", "?"))
                asked = (step.get("tool_info") or {}).get("parameters") or {}
                if name == "call_mcp_tool":  # every MCP tool goes through this one
                    name = f"{asked.get('ServerName', '?')}__{asked.get('ToolName', '?')}"
                calls[name] = calls.get(name, 0) + 1
        ok = result.get("status") == "SUCCESS"
        error = None if ok or not result else str(result.get("error") or result.get("status"))
        return {"ok": ok, "turns": turns, "cost_usd": None, "tool_calls": calls,
                "error": error[:300] if error else None}
