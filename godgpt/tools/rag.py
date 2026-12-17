"""rag_search: query the user-curated knowledge index (godgpt/rag.py)."""
from __future__ import annotations

from . import Tool


def t_rag_search(args, ctx):
    from ..rag import get_rag
    rag = get_rag(ctx)
    if not rag.enabled:
        return ("rag has no sources yet — ask the user to add some "
                "(`/rag add <path>` in the CLI or the RAG tab in VS Code).")
    q = str(args.get("query") or "").strip()
    if not q:
        return "ERROR: missing 'query'"
    hits = rag.search(q, k=int(args.get("k") or 4))
    if not hits:
        return f"no RAG hits for: {q}"
    out = [f"RAG hits for '{q}' ({len(hits)}) — read the file for full context:"]
    for h in hits:
        out.append(f"- {h['path']}:{h['start']}-{h['end']} [{h['how']} {h['score']}]\n"
                   f"  {h['snippet']}")
    return "\n".join(out)


TOOLS = [
    Tool("rag_search", "Search the user's curated knowledge base (documents, notes, API refs, "
                       "code they chose to index) beyond what grep finds. Good first call for "
                       "'how does our X work' questions.",
         {"type": "object", "properties": {
             "query": {"type": "string", "description": "what to look up, plain words"},
             "k": {"type": "integer", "description": "max excerpts (default 4)"}},
          "required": ["query"]}, t_rag_search, "read"),
]
