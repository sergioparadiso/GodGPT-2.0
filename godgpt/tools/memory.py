"""remember / recall: the agent's persistent project memory.

Lessons survive across sessions in <root>/.godgpt/memory.json. The top entries
are auto-injected into the main system prompt (see memory.inject_block), so the
agent literally starts each session with what it learned in the last ones.
"""
from __future__ import annotations

from . import Tool


def _remember(args, ctx):
    from ..memory import get_memory
    text = str(args.get("text") or "").strip()
    if not text:
        return "ERROR: text is required — one durable sentence, e.g. 'tests need GODGPT_OFFLINE=1'"
    kind = str(args.get("kind") or "lesson").strip().lower()
    if kind not in ("lesson", "fact", "pref", "skill"):
        kind = "lesson"
    tags = args.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    try:
        ent = get_memory(ctx).add(text, kind=kind, tags=[str(t) for t in tags])
    except ValueError as e:
        return f"ERROR: {e}"
    try:    # keep the RAG index fresh; a broken RAG must never break remember
        from ..memory import schedule_rag_sync
        schedule_rag_sync(ctx)
    except Exception:
        pass
    return f"remembered #{ent['id']} [{ent['kind']}]: {ent['text']}"


def _recall(args, ctx):
    from ..memory import get_memory
    m = get_memory(ctx)
    query = str(args.get("query") or "").strip()
    if not query:
        ents = m.all()
        if not ents:
            return "memory is empty"
        return "\n".join(f"#{e['id']} [{e['kind']}] {e['text']}"
                         + (f"  ({', '.join(e['tags'])})" if e["tags"] else "")
                         for e in ents[-40:])
    hits = m.search(query, k=int(args.get("k") or 8))
    if not hits:
        return f"no memories match {query!r}"
    return "\n".join(f"#{e['id']} [{e['kind']}] {e['text']}"
                     + (f"  ({', '.join(e['tags'])})" if e["tags"] else "")
                     for e in hits)


TOOLS = [
    Tool("remember", "Store one durable lesson/fact/preference in project memory "
                     "(survives restarts, injected into future system prompts). "
                     "Write after fixing a tricky bug or learning a project rule; "
                     "never store secrets or task progress.",
         {"type": "object", "properties": {
             "text": {"type": "string",
                      "description": "one concrete, reusable sentence"},
             "kind": {"type": "string", "enum": ["lesson", "fact", "pref", "skill"],
                      "description": "lesson=gotcha from failure, fact=project truth, "
                                     "pref=user preference, skill=a working step-by-step "
                                     "procedure worth repeating (default lesson)"},
             "tags": {"type": "array", "items": {"type": "string"},
                      "description": "up to 6 keywords"}},
          "required": ["text"]}, _remember, "write"),   # persists + injected into future prompts: needs approval
    Tool("recall", "Search project memory (empty query lists everything). "
                   "Check it before repeating a mistake or re-deriving a known fact.",
         {"type": "object", "properties": {
             "query": {"type": "string", "description": "keywords; empty lists all"},
             "k": {"type": "integer", "description": "max hits (default 8)"}},
          "required": []}, _recall, "read"),
]
