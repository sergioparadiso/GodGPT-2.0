"""ask_user: the agent's sanctioned way to hand a question back to the human.

Unattended runs treat questions as failures (the resume nudge says "pick the
sensible default"), and rightly so — a blocked autopilot helps nobody. But a
genuinely blocking ambiguity (two destructive-looking options, a credential
only the user has) is better asked than guessed. This tool asks WITHOUT
breaking the loop contract: it blocks on the UI (approval-style card in the
webview, stdin in the CLI), times out after 10 minutes with an explicit
"proceed with your best judgement" answer, and wakes early on Stop. The
model always gets a string back, so the turn continues either way.
"""
from __future__ import annotations

import time

from . import Tool


def _ask(args, ctx):
    question = " ".join(str(args.get("question") or "").split())
    if not question:
        return "ERROR: question is required"
    options = [str(o).strip()[:120] for o in (args.get("options") or []) if str(o).strip()][:6]
    asker = getattr(ctx.ui, "ask_user", None)
    if asker is None:
        # UI cannot answer (bench, silent harness): say so plainly so the
        # model proceeds with its best guess instead of retrying the tool.
        return ("(this interface cannot answer questions — pick the most "
                "reasonable option yourself and continue)")
    t0 = time.time()
    try:
        answer = asker(question, options)
    except Exception as e:
        return f"(asking failed: {type(e).__name__}: {e} — proceed with your best judgement)"
    if not str(answer or "").strip():
        return ("(no answer after 10 minutes — proceed with the most "
                "reasonable option and note the assumption)")
    return f"[user answer] {str(answer).strip()[:2000]}" + (
        "" if time.time() - t0 < 590 else " (answered at the timeout edge)")


TOOLS = [
    Tool("ask_user",
         "Ask the human ONE question and wait for the answer (max ~10 min, "
         "then you get a 'proceed with your best judgement' reply). Use only "
         "when a wrong guess is costly or the information exists only on the "
         "user's side; otherwise pick the sensible default and note it. "
         "Options are optional quick-picks (max 6).",
         {"type": "object", "properties": {
             "question": {"type": "string", "description": "one clear question"},
             "options": {"type": "array", "items": {"type": "string"},
                         "description": "optional quick-pick answers"}},
          "required": ["question"]},
         _ask, "read"),   # no approval: asking never mutates anything
]
