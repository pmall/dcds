"""OpenCode, headless (`opencode run`). It reads opencode.json from its working directory,
so each session gets a folder of its own, holding its MCP servers and a rule that allows
every action. The model is `provider/model` (see `opencode models`); the effort is a model
variant, or '' for none."""
import json
import re

from swarm.harnesses.base import Harness, Session, plain


class OpenCodeHarness(Harness):
    name = "opencode"
    default_effort = ""

    def check(self, model: str, effort: str):
        if "/" not in model:
            return (f"opencode needs a model as provider/model (see `opencode models`), "
                    f"not '{model}'")

    def command(self, s: Session):
        work = s.run_dir / s.stem
        work.mkdir()
        servers = {name: {"type": "remote", **server} for name, server in s.mcp_servers.items()}
        config = {"mcp": {"servers": servers},
                  "permissions": [{"action": "*", "resource": "*", "effect": "allow"}]}
        (work / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
        model = s.model + (f"#{s.effort}" if s.effort else "")
        cmd = ["opencode", "run", "--standalone", "--auto", "--archived", "--format", "json",
               "--title", s.stem, "--model", model, s.prompt]
        return cmd, work

    def outcome(self, events, s: Session) -> dict:
        servers = "|".join(map(re.escape, s.mcp_servers))
        calls, steps, cost, error, reason = {}, 0, 0.0, None, None
        for event in events:
            part = event.get("part") or {}
            if event.get("type") == "error":
                error = error or str(event.get("error", {}).get("message", event.get("error")))
            elif event.get("type") == "step_finish":
                steps, cost, reason = steps + 1, cost + (part.get("cost") or 0), part.get("reason")
            elif event.get("type") == "tool_use":
                tool = str(part.get("tool", "?"))
                code = str((part.get("state") or {}).get("input", {}).get("code", ""))
                # Code Mode: the MCP tools are called from inside one `execute` tool, as
                # tools.forum.reply(...); count them from the code (a call in a loop counts once).
                nested = re.findall(rf"\btools(?:\.|\[[\"'])({servers})(?:[\"']\])?\.(\w+)\(",
                                    code) if tool == "execute" and servers else []
                names = [f"{plain(server)}__{name}" for server, name in nested] or [tool]
                for name in names:
                    if "_" in name and "__" not in name:  # a direct call: forum_reply
                        server, _, rest = name.partition("_")
                        name = f"{plain(server)}__{rest}" if server in s.mcp_servers else name
                    calls[name] = calls.get(name, 0) + 1
        return {"ok": error is None and reason == "stop", "turns": steps, "cost_usd": cost,
                "tool_calls": calls, "error": error}
