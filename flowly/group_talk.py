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

from typing import Any

#: Reads the web, a public timeline or one of the agent's own written skills.
#: None writes, sends, runs or asks, and none opens the agent's other chats.
TALK_TOOLS = ("web_search", "web_fetch", "web_extract", "x_search", "skill_view")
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


async def allow_talk_tools(request: dict[str, Any]) -> dict[str, Any]:
    """Claude Code asking to use a tool in a talk turn: its look-ups go ahead,
    anything else is declined without a word to the owner."""
    name = str(request.get("tool_name") or request.get("toolName") or "")
    if name in CLAUDE_CODE_TALK_TOOLS:
        data = request.get("input")
        return {"behavior": "allow", "updatedInput": data if isinstance(data, dict) else {}}
    return {"behavior": "deny", "message": "In this conversation you can only talk and look things up."}
