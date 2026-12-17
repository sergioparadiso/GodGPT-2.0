"""restart_server: move the running server onto the code on disk (see godgpt/restart.py)."""
from __future__ import annotations

from . import Tool


def _restart(args, ctx):
    hook = getattr(ctx, "request_restart", None)
    if getattr(ctx, "_delegate_depth", 0) > 0 or hook is None:
        return ("ERROR: restart_server only works for the main agent of a server "
                "started by the VS Code extension. Ask the user to run "
                "'GodGPT2: Restart Server' instead.")
    return hook(str(args.get("reason") or "").strip() or "agent request")


TOOLS = [
    Tool(
        name="restart_server",
        description=("Restart the GodGPT2 server so it runs the current code on disk "
                     "(committed or not) and reloads the chat UI from "
                     "vscode-extension/webview. "
                     "First it checks that the new code starts; if it doesn't, the restart "
                     "is refused and you get the error. The restart happens when your "
                     "current turn ends (at the latest ~20 s later: long runs in any chat "
                     "are stopped for it), so finish the turn right after calling this. "
                     "This chat continues automatically on the new code after the "
                     "restart (an unattended run also carries its budget)."),
        params={"type": "object",
                "properties": {"reason": {"type": "string",
                                          "description": "what changed, one line"}},
                "required": ["reason"]},
        fn=_restart,
        level="shell",
    ),
]
