"""Claude Code, headless (`claude -p`), with every tool allowed: its built-in ones (shell,
file edits, web search...) and the MCP servers. Headless mode has nobody to ask, so
anything not allowed in advance would be refused."""
import json

from swarm.harnesses.base import Harness, Session


class ClaudeHarness(Harness):
    name = "claude"
    default_effort = "medium"

    def command(self, s: Session):
        servers = {name: {"type": "http", **server} for name, server in s.mcp_servers.items()}
        mcp_path = s.run_dir / f"{s.stem}.mcp.json"
        mcp_path.write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
        cmd = ["claude", "-p", s.prompt,
               "--model", s.model, "--effort", s.effort,
               "--mcp-config", str(mcp_path),
               "--permission-mode", "bypassPermissions",
               "--output-format", "stream-json", "--verbose"]
        for folder in s.read_dirs:
            cmd += ["--add-dir", str(folder)]
        return cmd, s.run_dir

    def outcome(self, events, s: Session) -> dict:
        result, calls = {}, {}
        for event in events:
            if event.get("type") == "result":
                result = event
            elif event.get("type") == "assistant":
                for block in event.get("message", {}).get("content", []):
                    if block.get("type") == "tool_use":
                        name = block["name"].removeprefix("mcp__")
                        calls[name] = calls.get(name, 0) + 1
        failed = result.get("is_error", True)
        return {"ok": not failed, "turns": result.get("num_turns"),
                "cost_usd": result.get("total_cost_usd"), "tool_calls": calls,
                "error": str(result.get("result", ""))[:300] if failed and result else None}
