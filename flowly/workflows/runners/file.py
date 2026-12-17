"""The ``file`` step: reads, writes or adds to one file, on the disk of the agent the step names.

The work is done by that agent's own gateway through the host-only
``runtime.workflow.file`` (``flowly.workflows.file_work``), so its file rules
and its home apply, and the path is judged again there as the real place it
points to now. This runner fills in the text, asks the agent once and turns
its answer into the step's output:

- ``read``: ``files=[path]``; the text is the file's content when it is
  UTF-8 text of at most 1 MB (cut like any long output, the cut line naming
  the file itself), else one line naming it.
- ``write`` / ``append``: ``files=[path]`` and one line that says what was
  written. The text is the step's own ``text`` with its references filled
  in or, without it, the texts of the steps before (as a send step does);
  with neither, the step fails rather than empty the file.

A trial reads, but a write or an append only asks the agent to check it
(``dryRun``): nothing changes, there are no files, and the output says what
would have been written in ``detail.wouldWrite = {path, bytes, mode}``.

Every file is described in ``detail.media = [{name, mime, bytes}]``. A
failure carries the agent's sentence and, when it has one, its code
(``FILE_*`` in ``models.STEP_ERROR_CODES``).

A read or a write may be tried again when the agent could not be reached:
doing it twice changes nothing. An append is tried again only when the call
plainly never left: a lost answer may mean the text was added already.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from flowly.profile_host_contract import ProfileHostError
from flowly.workflows.file_rules import FILE_ACTIONS, clean_path
from flowly.workflows.models import MAX_OUTPUT_CHARS, STEP_ERROR_CODES, GraphError, Step, StepOutput
from flowly.workflows.prompts import _cut as cut_text
from flowly.workflows.refs import render
from flowly.workflows.runners.base import StepContext, StepFailed, TargetRpc
from flowly.workflows.runners.send import texts_before

FILE_METHOD = "runtime.workflow.file"
GONE = "This agent no longer exists."
NOTHING_TO_WRITE = (
    "There is nothing to write: the step has no text and the steps before it gave none. "
    "Write the text, or put a step that gives one before it."
)
_TIMEOUT = 60.0
_MAX_ERROR_CHARS = 500
# The call is known not to have reached the agent: nothing was done.
_NOT_SENT = frozenset({"PROFILE_OFFLINE", "PROFILE_NOT_RUNNING", "DEFAULT_PROFILE_UNAVAILABLE"})
_OLD_AGENT = frozenset({"UNKNOWN_METHOD", "METHOD_NOT_FOUND"})


def _size(count: int) -> str:
    if count >= 1024 * 1024:
        return f"{count / (1024 * 1024):.1f} MB"
    if count >= 1024:
        return f"{count / 1024:.1f} KB"
    return f"{count} bytes"


class FileRunner:
    """Runs ``file`` steps on the step's agent."""

    def __init__(self, target_rpc: TargetRpc, *, profiles: Callable[[], Iterable[str]] | None = None) -> None:
        self._rpc = target_rpc
        self._profiles = profiles

    async def run(self, ctx: StepContext) -> StepOutput:
        config = ctx.node.config
        profile = config.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            raise StepFailed("This file step has no agent: choose the agent whose disk it uses.")
        profile = profile.strip()
        action = config.get("action")
        if action not in FILE_ACTIONS:
            raise StepFailed("This file step needs an action: read, write or append.")
        path, why = clean_path(config.get("path"))
        if why:
            raise StepFailed(why, code="FILE_PATH_INVALID")
        if self._profiles is not None and profile not in set(self._profiles()):
            raise StepFailed(GONE)
        params: dict[str, Any] = {"action": action, "path": path, "dryRun": ctx.trial}
        if action != "read":
            params["text"] = _text(config, ctx.inputs)
        answer = await self._ask(profile, action, path, params)
        return _output(action, answer, trial=ctx.trial)

    async def _ask(self, profile: str, action: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            answer = await self._rpc(profile, FILE_METHOD, params, _TIMEOUT)
        except asyncio.CancelledError:
            raise
        except ProfileHostError as exc:
            if exc.code in _OLD_AGENT:
                raise StepFailed(
                    f'Agent "{profile}" runs an older Flowly that cannot do file steps. Restart it, '
                    "then run the step again."
                ) from exc
            raise _unreached(profile, action, path, exc.message, sent=exc.code not in _NOT_SENT,
                             retryable=exc.retryable or exc.code in _NOT_SENT) from exc
        except FileNotFoundError as exc:
            raise StepFailed(GONE) from exc
        except (asyncio.TimeoutError, ConnectionError, OSError) as exc:
            raise _unreached(profile, action, path, str(exc), sent=True, retryable=True) from exc
        if not isinstance(answer, Mapping) or not isinstance(answer.get("ok"), bool):
            raise StepFailed(f'Agent "{profile}" gave an answer to the file step that cannot be read.')
        if answer["ok"] is not True:
            said = answer.get("error")
            reason = " ".join(said.split())[:_MAX_ERROR_CHARS] if isinstance(said, str) and said.strip() else ""
            code = answer.get("code")
            raise StepFailed(
                reason or f"The file step failed on agent \"{profile}\".",
                code=code if isinstance(code, str) and code in STEP_ERROR_CODES else "",
            )
        return dict(answer)

    async def stop(self, step: Step) -> None:
        """A file step is one short call; there is nothing to stop."""

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """Nothing to follow after a restart: the owner chooses whether to run it again."""
        return None


def _text(config: Mapping[str, Any], inputs: Mapping[str, StepOutput]) -> str:
    raw = config.get("text")
    if raw is not None and not isinstance(raw, str):
        raise StepFailed("This file step's text must be text.")
    text = ""
    if raw and raw.strip():
        try:
            text = render(raw, inputs)
        except GraphError as error:
            raise StepFailed(error.message) from error
    if not text.strip():
        text = texts_before(inputs)
    if not text:
        raise StepFailed(NOTHING_TO_WRITE)
    return text


def _unreached(profile: str, action: str, path: str, said: str, *, sent: bool, retryable: bool) -> StepFailed:
    said = " ".join((said or "").split())[:_MAX_ERROR_CHARS]
    reason = f'Agent "{profile}" could not be reached for the file step' + (f": {said}" if said else ".")
    if action == "append" and sent:
        # The text may have been added before the answer was lost.
        return StepFailed(
            f"{reason.rstrip('.')}. The text may have been added to {path} already; check the file before "
            "running the step again."
        )
    return StepFailed(reason, retryable=retryable)


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _output(action: str, answer: dict[str, Any], *, trial: bool) -> StepOutput:
    path, size = answer.get("path"), answer.get("bytes")
    if (
        answer.get("action") != action
        or not isinstance(path, str)
        or not Path(path).is_absolute()
        or not _whole(size)
    ):
        raise StepFailed("The agent's answer to the file step cannot be read.")
    name = Path(path).name
    if action != "read" and trial:
        if answer.get("dryRun") is not True:
            raise StepFailed("The agent did not treat the trial as a trial, so the step stops here.")
        verb = "write" if action == "write" else "add"
        return StepOutput(
            text=f"Would {verb} {size} bytes to {path}. A trial writes nothing.",
            detail={"action": action, "wouldWrite": {"path": path, "bytes": size, "mode": action}},
        )
    mime = answer.get("mime")
    if not isinstance(mime, str) or not mime:
        raise StepFailed("The agent's answer to the file step cannot be read.")
    if action == "read":
        content = answer.get("text")
        if content is not None and not isinstance(content, str):
            raise StepFailed("The agent's answer to the file step cannot be read.")
        if content is None:
            text = f"Read {name} ({_size(size)}); it is not text, so it goes on as a file."
        elif len(content) > MAX_OUTPUT_CHARS:
            # The whole text is the file itself: the cut line names it.
            text = cut_text(content, MAX_OUTPUT_CHARS, Path(path))
        else:
            text = content
        return StepOutput(
            text=text,
            files=[path],
            detail={"action": "read", "path": path, "media": [{"name": name, "mime": mime, "bytes": size}]},
        )
    if answer.get("dryRun") is not False or not _whole(answer.get("size")) or not isinstance(
        answer.get("created"), bool
    ):
        raise StepFailed("The agent's answer to the file step cannot be read.")
    total = answer["size"]
    if action == "write":
        text = f"Wrote {size} bytes to {path}" + (" (a new file)." if answer["created"] else ".")
    else:
        text = f"Added {size} bytes to {path} (" + ("a new file" if answer["created"] else f"now {_size(total)}") + ")."
    return StepOutput(
        text=text,
        files=[path],
        detail={
            "action": action,
            "path": path,
            "bytes": size,
            "created": answer["created"],
            "media": [{"name": name, "mime": mime, "bytes": total}],
        },
    )
