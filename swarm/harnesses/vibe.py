"""Mistral Vibe, headless (`vibe -p`). It reads .vibe/config.toml from its working
directory, so each session gets a folder of its own, holding its MCP servers. The model is
an alias from Vibe's own configuration; the effort is a thinking level, or '' for the
model's own. What it prints has the tool calls; how the session ended and what it cost are
in the export.json it writes on exit."""
import json

from swarm.harnesses.base import Harness, Session, plain


class VibeHarness(Harness):
    name = "vibe"
    default_effort = ""

    def command(self, s: Session):
        work = s.run_dir / s.stem
        (work / ".vibe").mkdir(parents=True)
        (work / ".vibe" / "config.toml").write_text(_config(s.mcp_servers), encoding="utf-8")
        cmd = ["vibe", "-p", s.prompt, "--model", s.model, "--auto-approve", "--trust",
               "--output", "streaming", "--output-dir", str(work / "export")]
        if s.effort:
            cmd += ["--thinking", s.effort]
        return cmd, work

    def outcome(self, events, s: Session) -> dict:
        seen, calls = set(), {}
        for event in events:
            if event.get("type") != "effect" or event.get("id") in seen:
                continue
            seen.add(event.get("id"))
            name = str((event.get("detail") or {}).get("toolName", "?"))
            if name.startswith("mcp_") and "." in name:  # mcp_forum.reply
                server, _, tool = name.removeprefix("mcp_").partition(".")
                name = f"{plain(server)}__{tool}"
            calls[name] = calls.get(name, 0) + 1
        try:
            export = json.loads((s.run_dir / s.stem / "export" / "export.json")
                                .read_text(encoding="utf-8"))
        except (OSError, ValueError):
            export = {}
        ok = export.get("outcome") == "finished"
        error = export.get("error") or export.get("stop_reason") or export.get("outcome")
        if isinstance(error, dict):
            error = error.get("message") or error
        error = None if ok or not export else str(error)
        return {"ok": ok, "turns": export.get("steps"), "cost_usd": export.get("cost_usd"),
                "tool_calls": calls, "error": error[:300] if error else None}


def _config(servers: dict) -> str:
    """The session's MCP servers as TOML. A JSON string is a valid TOML string."""
    blocks = []
    for name, server in servers.items():
        headers = ", ".join(f"{json.dumps(k)} = {json.dumps(v)}"
                            for k, v in server.get("headers", {}).items())
        blocks.append(f"[[mcp_servers]]\nname = {json.dumps(name)}\n"
                      f'transport = "streamable-http"\nurl = {json.dumps(server["url"])}\n'
                      f'auth = {{ type = "static", headers = {{ {headers} }} }}\n')
    return "\n".join(blocks)
