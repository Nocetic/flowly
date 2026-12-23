"""``code_session``: hand a coding task to Claude Code or Codex, on the owner's word.

A code session is a subagent thread whose turns Claude Code or Codex works
on in a folder (flowly.code_sessions). It starts only when the owner asked
for it: the agent quotes the owner's own words, and the runtime checks them
against what the owner wrote (flowly.agent.delegation). A turn the owner did
not write (a result arriving, a goal, a scheduled run) never starts one.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from flowly.agent.tools.base import Tool

if TYPE_CHECKING:
    from flowly.agent.subagent import SubagentManager

NOT_ASKED = ("A code session starts only when the owner asked for Claude Code or Codex. Pass their "
             "exact words asking for it as owner_request.")


OFFER_NOT_HERE = ("An offer is made only in a turn the owner wrote; nobody would see it here.")

OWNER_ONLY = ("Only this computer's owner can hand work to Claude Code or Codex; this turn is for "
              "someone they shared the agent with. Say so; don't start or offer one.")


def _for_a_shared_account() -> bool:
    """This turn runs for someone the owner shared voice or chat with, not the owner."""
    from flowly.live_voice.authority import current_request_owner

    owner = current_request_owner()
    return owner is not None and owner.uid is not None


NOT_IN_GOAL = ("A goal turn runs while the owner is away, so it never starts or offers a code session. "
               "Note what you would hand over in your reply; the owner can give it to Claude Code or Codex "
               "from the composer's + menu.")


def _refused(error: str, **extra: Any) -> str:
    return json.dumps({"status": "refused", "error": error, **extra}, ensure_ascii=False)


def owner_here() -> bool:
    """Whether the owner wrote this turn themselves, now.

    Not a goal continuation: its objective is the owner's, but nobody is
    there to see a code session start in one of their folders.
    """
    from flowly.agent.delegation import current_turn

    turn = current_turn()
    return turn is not None and turn.owner_authored and not turn.goal


def owner_asked(owner_request: str | None) -> bool:
    """Whether ``owner_request`` is the owner's own words in a turn they wrote now."""
    from flowly.agent.delegation import current_turn, owner_asked_recently

    return owner_here() and owner_asked_recently(owner_request, current_turn())


class CodeSessionTool(Tool):
    """Start a code session: Claude Code or Codex working on a task in a folder."""

    effect = "outward"

    def __init__(self, manager: "SubagentManager"):
        self._manager = manager

    def is_available(self) -> bool:
        """Offered only while the owner has code sessions on (read live: they turn it on and off without a restart)."""
        from flowly.code_sessions import enabled

        code_config = getattr(self._manager, "code_config", None)
        try:
            return enabled(code_config() if callable(code_config) else None)
        except Exception:
            return False

    @property
    def name(self) -> str:
        return "code_session"

    @property
    def description(self) -> str:
        return (
            "Hands a coding task to Claude Code or Codex in a folder on this computer. It runs in "
            "the background in its own session; its result reaches you as a message. Use it only "
            "when the owner asked for Claude Code or Codex, and pass their exact words as "
            "owner_request. The worker sees only `task`: it does not see this conversation, your "
            "memory or your tools, so put everything it needs into the task. `folder` is an "
            "absolute path. Pass `permission`, `model` or `effort` only when the owner named one. "
            "To give a running or finished code session another task, use agent_followup with "
            "its agent_id. If the owner did not ask but wants work done in a project folder that "
            "the tool would do better (not a question or a snippet), you may set offer=true "
            "instead, once: nothing starts, the owner gets a button to hand it over."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "A short title for the session (a few words)."},
                "task": {
                    "type": "string",
                    "description": ("The task, complete in itself: the goal, what to change or find, "
                                    "and anything the owner said that the worker needs."),
                },
                "engine": {"type": "string", "enum": ["claude_code", "codex"],
                           "description": "The worker the owner asked for."},
                "folder": {"type": "string", "description": "Absolute path of the project folder."},
                "owner_request": {
                    "type": "string",
                    "description": "The owner's exact words asking for this, copied from their message.",
                },
                "permission": {
                    "type": "string", "enum": ["auto", "ask"],
                    "description": ("Only when the owner said: 'ask' asks the owner for every step "
                                    "the worker would ask about; 'auto' lets the worker's own auto "
                                    "mode decide."),
                },
                "model": {"type": "string", "description": "Only when the owner named a model."},
                "effort": {"type": "string", "description": "Only when the owner named an effort level."},
                "offer": {"type": "boolean",
                          "description": "Offer instead of start (owner_request not needed)."},
            },
            "required": ["title", "task", "engine", "folder"],
        }

    async def execute(self, title: str, task: str, engine: str, folder: str, owner_request: str | None = None,
                      permission: str | None = None, model: str | None = None, effort: str | None = None,
                      offer: bool | None = None, **kwargs: Any) -> str:
        from flowly.agent.delegation import current_turn
        from flowly.agent.tool_context import current_tool_origin
        from flowly.code_sessions import ENGINE_NAMES, ENGINES, settings_error
        from flowly.code_sessions.availability import engine_reason
        from flowly.code_sessions.runner import UNAVAILABLE

        offering = offer is True
        if _for_a_shared_account():
            return _refused(OWNER_ONLY)
        turn = current_turn()
        if turn is not None and turn.goal:
            # A goal turn runs while the owner is away; a code session works
            # in their folder and asks them things, so it waits for them.
            return _refused(NOT_IN_GOAL)
        if offering:
            # Only in a turn the owner wrote: a scheduled run puts nothing over their composer.
            if not owner_here():
                return _refused(OFFER_NOT_HERE)
        elif not owner_asked(owner_request):
            return _refused(NOT_ASKED)
        engine = str(engine or "").strip()
        if engine not in ENGINES:
            return _refused("engine is claude_code or codex.")
        text = str(task or "").strip()
        if not text:
            return _refused("The task is empty.")
        effort = str(effort or "").strip()
        permission = str(permission or "").strip()
        model = str(model or "").strip()
        refused = settings_error(engine, model=model, effort=effort, permission=permission)
        if refused:
            return _refused(refused)
        reason = await engine_reason(self._manager.code_config(), engine)
        if reason:
            return _refused(UNAVAILABLE.get(reason, "{engine} can't run here.").format(
                engine=ENGINE_NAMES[engine]), code=reason)
        if offering:
            # The owner's press starts it (code.sessions.start), so the folder is checked now: an offer they
            # cannot take is never shown.
            from flowly.code_sessions.folders import FolderRefused, resolve_folder

            try:
                where = resolve_folder(str(folder or ""))
            except FolderRefused as refused:
                return _refused(str(refused), code=f"folder_{refused.code}")
            return json.dumps({"status": "offered", "engine": engine, "folder": str(where),
                               "title": str(title or "").strip()[:80],
                               "note": "Shown to the owner as a button. Say in a sentence what it would do; "
                                       "do not start it yourself."}, ensure_ascii=False)

        origin = current_tool_origin()
        turn = current_turn()
        session_key = (origin.session_key if origin else None) or (
            turn.session_key if turn and turn.session_key else None)
        if not session_key:
            return _refused("No conversation owns this call, so no code session can report to it.")
        started = json.loads(await self._manager.spawn(
            task=text, display_name=str(title or "").strip()[:80] or None, origin="owner",
            origin_channel=(turn.origin_channel if turn else "") or "cli",
            origin_chat_id=(turn.origin_chat_id if turn else "") or "direct",
            parent_session_key=session_key, batch_id=turn.turn_id if turn else "",
            engine=engine, cwd=str(folder or ""), permission=permission,
            engine_model=model, engine_effort=effort,
        ))
        if started.get("status") != "started":
            extra = {"code": started["code"]} if started.get("code") else {}
            return _refused(str(started.get("error") or "The code session could not start."), **extra)
        return json.dumps(started, ensure_ascii=False)
