"""A member's turn in a group whose agents talk among themselves.

The host (flowly.profile_rooms) starts such a turn after another agent spoke,
with nobody necessarily watching. So the turn is narrower than one the owner
asked for: it may look things up and nothing else, it asks nobody for a
permission, it leaves no memory behind, and it ends after a few look-ups.

What the host sends on ``chat.send``, and only the host (the gateway drops the
fields from anyone else):

* ``groupOwnerText`` - what the owner wrote in the message this group is
  answering. The turn's own text is everybody's words told as a transcript, so
  this is the only part of it that counts as the owner speaking.
* ``groupTalk`` - the narrow turn described above.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

#: Reads the web, a public timeline or one of the agent's own written skills.
#: None writes, sends, runs or asks, and none opens the agent's other chats.
TALK_TOOLS = ("web_search", "web_fetch", "web_extract", "x_search", "skill_view")
#: What an agent's process says of itself when it holds a talk turn to all of
#: this. Raised when the rules here change: one from before would not keep them.
GROUP_TALK_CAPABILITY = "group-talk-v1"
#: The same look-ups on an engine that brings its own tools (Claude Code).
CLAUDE_CODE_TALK_TOOLS = ("WebSearch", "WebFetch")
#: Model calls that may use a tool before the member has to answer with what it
#: has. Every call carries the whole prompt again, so this bounds the cost of
#: one reply where a count of tools would not.
TALK_TOOL_ROUNDS = 3

ANSWER_NOW = (
    "You have looked up enough for this reply. Say what you have to say now, "
    "with what you found, without another tool."
)

_HOST_FIELDS = ("groupTalk", "groupOwnerText")
_OWNER_TEXT_MAX_CHARS = 32_000


def host_fields_only(params: dict[str, Any], *, from_host: bool) -> dict[str, Any]:
    """``params`` without a group's fields unless its host sent them."""
    if from_host and str(params.get("turnOrigin") or "") == "group":
        return params
    if not any(name in params for name in _HOST_FIELDS):
        return params
    return {name: value for name, value in params.items() if name not in _HOST_FIELDS}


def turn_metadata(params: dict[str, Any]) -> dict[str, Any]:
    """What the agent's turn is told, from ``chat.send`` params already checked."""
    if str(params.get("turnOrigin") or "") != "group":
        return {}
    owner_text = params.get("groupOwnerText")
    metadata: dict[str, Any] = {
        "group_owner_text": owner_text[:_OWNER_TEXT_MAX_CHARS] if isinstance(owner_text, str) else "",
    }
    if params.get("groupTalk") is True:
        metadata["group_talk"] = True
        metadata["allowed_tools"] = list(TALK_TOOLS)
    return metadata


def is_group_turn(metadata: Any) -> bool:
    return isinstance(metadata, dict) and str(metadata.get("turn_origin") or "") == "group"


def is_talk_turn(metadata: Any) -> bool:
    return is_group_turn(metadata) and metadata.get("group_talk") is True


def talk_permission() -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """Answers Claude Code when it asks to use a tool in one talk turn.

    A few of its look-ups go ahead, and only to where Flowly's own would go;
    anything else is declined without a word to the owner. Claude Code runs
    its own loop, so this is also what bounds how often it looks something up.
    """
    used = refused = 0

    async def decide(request: dict[str, Any]) -> dict[str, Any]:
        nonlocal used, refused
        name = str(request.get("tool_name") or request.get("toolName") or "")
        if name not in CLAUDE_CODE_TALK_TOOLS:
            return {"behavior": "deny", "message": "In this conversation you can only talk and look things up."}
        if used >= TALK_TOOL_ROUNDS:
            refused += 1
            # Told a few times to answer, and still asking: every ask is
            # another paid call, so the turn ends here.
            return {"behavior": "deny", "message": ANSWER_NOW, **({"interrupt": True} if refused > TALK_TOOL_ROUNDS else {})}
        used += 1  # Taken before anything is waited for: requests come side by side.
        data = request.get("input")
        data = data if isinstance(data, dict) else {}
        if name == "WebFetch":
            from flowly.agent.tools.web import _validate_destination

            url = str(data.get("url") or "").strip()
            # Claude Code opens the page itself, so the address checked here
            # is not pinned. Over https a name that turns to this network
            # afterwards gets nowhere: nothing here holds its certificate.
            if url[:7].lower() == "http://":
                url = "https://" + url[7:]
            allowed, reason = await _validate_destination(url)
            if not allowed:
                return {"behavior": "deny", "message": reason}
            data = {**data, "url": url}
        return {"behavior": "allow", "updatedInput": data}

    return decide
