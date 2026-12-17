"""memory_forget: the owner asked the agent to forget something, or said
something that replaces what it remembers.

Only the owner retires a memory: the call must quote their own words in this
conversation, as a save does, so a background run or a page the agent read
can never delete memory. Forgetting is the owner's own "no" (it does not come
back unless they say it again); replacing keeps the old memory in history
with the new one in its place. Registered only where memory is governed.
"""

from __future__ import annotations

from typing import Any

from flowly.agent.tools.base import Tool


class MemoryForgetTool(Tool):
    # It changes the agent's own memory, nothing outside the computer.
    effect = "local"

    def __init__(self, governor_fn: Any):
        self.governor_fn = governor_fn

    @property
    def name(self) -> str:
        return "memory_forget"

    @property
    def description(self) -> str:
        return (
            "Forget a memory because the OWNER asked you to (\"forget that\", \"that's "
            "wrong\"), or retire one their new statement replaces (\"I moved to İzmir\" "
            "replaces \"lives in İstanbul\": save the new one with memory_append first, "
            "then pass its id as replaced_by). Name the memory by memory_id when you "
            "have it (memory_append and memory_recall give ids), else describe it in "
            "query. Quote the owner's own words in owner_quote: without them nothing "
            "is forgotten."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string", "description": "The memory's id (m_…), when you have it."},
                "query": {"type": "string",
                          "description": "Else: words that say which memory, in the owner's language."},
                "owner_quote": {
                    "type": "string",
                    "description": "The owner's exact words in this conversation asking for it, or stating what changed.",
                },
                "replaced_by": {
                    "type": "string",
                    "description": "The id of the new memory that takes its place, when this is a correction.",
                },
            },
            "required": ["owner_quote"],
        }

    async def execute(self, owner_quote: str = "", memory_id: str = "", query: str = "",
                      replaced_by: str = "", **kwargs: Any) -> str:
        try:
            governor = self.governor_fn() if self.governor_fn is not None else None
        except Exception:  # noqa: BLE001
            governor = None
        if governor is None:
            return "Error: memory cannot be changed here."
        from flowly.agent.tool_context import current_tool_origin

        origin = current_tool_origin()
        session_key = origin.session_key if origin is not None else ""
        try:
            return governor.forget(session_key, owner_quote or "", memory_id=(memory_id or "").strip(),
                                   query=(query or "").strip(), replaced_by=(replaced_by or "").strip())
        except Exception as exc:  # noqa: BLE001 — a tool never raises into the turn
            return f"Error: {type(exc).__name__}: {exc}"
