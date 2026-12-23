"""What a step's turn costs before it does anything, and how it is kept small.

Every request of a step carries the agent's standing prompt and its tools.
Three things keep that to what the step needs, with nothing taken away:

* ``STEP_DEFERRED_TOOLS`` wait behind ``tool_search`` in a step's turn
  (flowly.agent.tools.discovery): they stay in the catalogue, can be found and
  called, and one that is called by name is direct from the next request.
* The step's task (``StepFacts.task``), not the whole message, decides which
  playbooks and tools come with the turn. The message also holds the host's
  own lines and what earlier steps read: a mail that says "computer" brought
  the desktop playbook, ~10K tokens, into every request.
* ``ends_on_answer``: a step whose values are all that is used from it is done
  once it gave them (``workflow_answer``), without a request more to say so.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from typing import Any

from flowly.workflows.models import Graph, Node, answer_fields, check_values, is_check_by_field
from flowly.workflows.refs import refs_in
from flowly.workflows.walk import downstream

#: Direct in a conversation, seldom of use in a step: what serves a person who
#: is there (a checklist over their message box, a reaction, a connection to
#: set up, a secret to type), the agent's own upkeep, and the browser, whose
#: schema alone is ~5K tokens. What a step is made of stays direct: files,
#: commands, mail, calendar, the web, pictures, the board, memory to read.
STEP_DEFERRED_TOOLS: frozenset[str] = frozenset({
    "browser_tab", "browser_plan",
    "flowlet", "plan", "react", "goal", "system",
    "request_secret", "mcp_connection", "google_connection",
    "session_search", "sessions_list", "skill_manage",
    "memory_append", "memory_forget",
    "agent_read", "agent_message", "agent_wait", "agent_close",
})

_BROWSER_TOOLS = frozenset({"browser_tab", "browser_plan"})
# Folded words. Wide on purpose: a match costs tokens, a miss costs a search.
_WEB_PAGE = re.compile(
    r"https?://|\bwww\.|(?<![@\w.-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|app|dev|ai|co|gov|edu|tr|es|de|uk|eu)\b"
    r"|\b(?:browser|web ?site|web ?page|page|site|tab|log ?in|sign ?in|click)s?\b"
    r"|\b(?:tarayici|site|sayfa|sekme|web|internet|giris yap|oturum ac|tikla)\w*"
    r"|\b(?:navegador|pagina|sitio|pestana|inicia\w* sesion|haz clic)\w*"
)


def _fold(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in plain if not unicodedata.combining(char)).replace("\u0131", "i")


def step_pins(task: str) -> frozenset[str]:
    """The deferred tools this task needs from its first request: the browser, when it is about a web page."""
    return _BROWSER_TOOLS if _WEB_PAGE.search(_fold(task)) else frozenset()


def step_task(node: Node) -> str:
    """What the owner wrote for a step that makes a turn; ``""`` for any other."""
    raw = node.config.get("question" if node.kind == "check" else "task")
    return raw.strip() if isinstance(raw, str) else ""


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _texts(item)


def _given_by_name_only(node: Node) -> bool:
    """Whether the step gets nothing of an earlier step but what its texts and checks name.

    An agent, a code step and a judged check are given every earlier step's
    output; a send or file step with no text of its own takes the nearest
    text. A kind that is not known here is taken to read everything.
    """
    if node.kind == "check":
        return is_check_by_field(node)
    if node.kind in ("send", "file"):
        text = node.config.get("text")
        return (isinstance(text, str) and bool(text.strip())) or node.config.get("action") == "read"
    return node.kind in ("ask", "image", "video")


def ends_on_answer(graph: Graph, node: Node) -> bool:
    """Whether the step's turn is over once its values were taken.

    Only when a later step uses the values and none can read the step's text:
    then the words after the answer are for nobody. A judged check answers
    with ``answer`` and ``reason``; its words count only where they are named.
    A step at the end of a flow keeps its reply: the owner reads it.
    """
    if not answer_fields(node):
        return False
    used = node.kind == "check"
    for later in map(graph.node, downstream(graph, node.id)):
        if later is None:
            continue
        if node.kind != "check" and not _given_by_name_only(later):
            return False
        named = [ref for text in _texts(later.config) for ref in refs_in(text)]
        if (node.ref, "") in named:
            return False
        if later.kind == "check" and is_check_by_field(later):
            named += [(str(item.get("ref") or "").strip(), "value") for item in check_values(later) if isinstance(item, dict)]
        used = used or any(ref == node.ref for ref, _field in named)
    return used


def sends_later(graph: Graph, node: Node) -> bool:
    """Whether a step after this one sends something: then sending is not this step's to do."""
    return any((later := graph.node(node_id)) is not None and later.kind == "send" for node_id in downstream(graph, node.id))
