"""The ``agent`` and ``check`` steps.

An ``agent`` step is one turn of its agent (``config["profile"]``) in the
step's own conversation, sent through ``TurnRunner``. A ``check`` judged by an
agent is the same turn with two fixed fields, ``answer`` (yes / no) and an
optional ``reason``; its port is ``yes`` or ``no`` from ``answer``. A
``check`` that reads a field of an earlier step makes no turn at all: it
compares that value with ``config["is"]``.

A step with answer fields reads them from the last ``workflow_answer`` call
of its turn, or, when the turn made none, from the last fenced ```json object
in its reply. The values are checked by ``validate_answer``, strictly: a
required field that is missing or of the wrong type gets one repair turn in
the same conversation, and if it is still wrong the step fails with the
reason. A missing value is never stood in for by an empty one.

A turn that was cut by a restart is never sent again from here
(``reattach`` is always ``None``): part of it may have happened, so the
engine asks the owner.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from flowly.workflows.models import (
    CHECK_JOINS,
    CHECK_OPS,
    AnswerField,
    GraphError,
    Node,
    Step,
    StepOutput,
    answer_fields,
    check_values,
    is_check_by_field,
)
from flowly.workflows.prompts import cap_output, repair_prompt, step_prompt
from flowly.workflows.runners.base import StepContext, StepFailed
from flowly.workflows.step_binding import ANSWER_TAKEN, StepFacts
from flowly.workflows.step_tools import ends_on_answer, sends_later, step_task
from flowly.workflows.turns import TurnResult, TurnRunner
from flowly.workflows.walk import downstream

ANSWER_TOOL = "workflow_answer"
REPAIR_SUFFIX = "-repair"

STOPPED = "The step was stopped."
NO_AGENT = "This step has no agent. Choose the agent that does it."
NO_JUDGE = "This check has no agent to judge it. Choose the agent, or read a field of an earlier step."
NOT_SAVED = "The step's output could not be saved to disk, so the step cannot finish."
NO_ANSWER = f"The reply neither called {ANSWER_TOOL} nor ended with a ```json object."

_MAX_SHOWN_CHARS = 80
_MAX_VALUE_WORDS_CHARS = 200
_YES_WORDS = frozenset({"yes", "true"})
_NO_WORDS = frozenset({"no", "false"})
_NUMBER_TEXT = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_JSON_BLOCK = re.compile(
    r"(?P<fence>`{3,})[ \t]*json[ \t]*\r?\n(?P<body>.*?)\r?\n[ \t]*(?P=fence)(?!`)",
    re.DOTALL | re.IGNORECASE,
)

# A problem with the answer: the field it is about (None for the answer as a
# whole) and the sentence the agent and the owner read.
_Problem = tuple[str | None, str]


# ── reading an answer ───────────────────────────────────────────────


def _shown(value: Any) -> str:
    """A value as a short quotation for a problem sentence."""
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except ValueError:
        text = repr(value)
    if len(text) > _MAX_SHOWN_CHARS:
        text = text[: _MAX_SHOWN_CHARS - 1] + "…"
    return text


def _yes_no(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        word = value.strip().casefold()
        if word in _YES_WORDS:
            return True
        if word in _NO_WORDS:
            return False
    return None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if isinstance(value, int) or math.isfinite(value) else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _NUMBER_TEXT.match(text):
        return None
    try:
        if "." in text or "e" in text.lower():
            parsed: int | float = float(text)
            return parsed if math.isfinite(parsed) else None
        return int(text)
    except ValueError:  # more digits than Python will read as an int
        return None


def _check_field(item: AnswerField, value: Any) -> tuple[Any, str]:
    """``(clean value, "")`` or ``(None, problem)`` for one present value."""
    name = json.dumps(item.name)
    if item.type == "yes_no":
        parsed = _yes_no(value)
        if parsed is None:
            return None, f"{name} must be true or false, not {_shown(value)}."
        return parsed, ""
    if item.type == "number":
        number = _number(value)
        if number is None:
            return None, f"{name} must be a number, not {_shown(value)}."
        return number, ""
    if item.type == "list":
        if not isinstance(value, list):
            return None, f"{name} must be a list of texts, not {_shown(value)}."
        for index, entry in enumerate(value):
            if not isinstance(entry, str):
                return None, f"{name} must be a list of texts; item {index + 1} is {_shown(entry)}."
        return list(value), ""
    if item.type == "choice":
        options = ", ".join(json.dumps(option, ensure_ascii=False) for option in item.options)
        if isinstance(value, str):
            wanted = value.strip().casefold()
            for option in item.options:
                if option.casefold() == wanted:
                    return option, ""
        return None, f"{name} must be one of {options}, not {_shown(value)}."
    # text
    if not isinstance(value, str):
        return None, f"{name} must be text, not {_shown(value)}."
    text = value.strip()
    if not text:
        return None, f"{name} is empty."
    return text, ""


def _answer_problems(fields: tuple[AnswerField, ...], raw: Any) -> tuple[dict[str, Any], list[_Problem]]:
    if not isinstance(raw, Mapping):
        return {}, [(None, f"The answer must be an object holding the fields, not {_shown(raw)}.")]
    clean: dict[str, Any] = {}
    problems: list[_Problem] = []
    for item in fields:
        value = raw.get(item.name)
        if item.optional and (value is None or (item.type == "text" and isinstance(value, str) and not value.strip())):
            continue
        if value is None:
            problems.append((item.name, f"{json.dumps(item.name)} is missing."))
            continue
        parsed, problem = _check_field(item, value)
        if problem:
            problems.append((item.name, problem))
        else:
            clean[item.name] = parsed
    return clean, problems


def validate_answer(fields: tuple[AnswerField, ...], raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The clean values of ``raw`` for ``fields``, and every problem as a sentence.

    ``yes_no`` takes ``true`` / ``false`` or the words yes, no, true, false
    (any case); ``number`` takes a finite number or a numeric text (``"3"`` is
    3), never a yes / no; ``list`` takes a list of texts; ``choice`` takes one
    of its options in any case and returns the option as declared; ``text``
    takes non-empty text. An optional field may be missing or null (an empty
    optional text counts as missing). Keys that are not fields are dropped.
    A value with a problem is left out of the clean values, never blanked.
    """
    clean, problems = _answer_problems(fields, raw)
    return clean, [sentence for _name, sentence in problems]


def _json_answer(text: str) -> dict[str, Any] | None:
    """The last fenced ```json block of ``text`` that holds an object."""
    for match in reversed(list(_JSON_BLOCK.finditer(text or ""))):
        try:
            parsed = json.loads(match["body"])
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


# ── the runner ──────────────────────────────────────────────────────


class AgentRunner:
    """Runs ``agent`` steps and ``check`` steps (judged by an agent or by a field)."""

    def __init__(
        self,
        turns: TurnRunner,
        *,
        spill_dir: Path,
        flow_names: Callable[[str], str | None] | None = None,
    ) -> None:
        self._turns = turns
        self._spill_dir = Path(spill_dir)
        self._flow_names = flow_names

    async def run(self, ctx: StepContext) -> StepOutput:
        node = ctx.node
        if node.kind == "check" and is_check_by_field(node):
            return self._check_by_field(ctx)
        if node.kind not in ("agent", "check"):
            raise StepFailed(f'This runner does not run steps of kind "{node.kind}".')
        profile = node.config.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            raise StepFailed(NO_JUDGE if node.kind == "check" else NO_AGENT)
        profile = profile.strip()
        fields = answer_fields(node)
        ends = ends_on_answer(ctx.run.graph, node)
        sends = sends_later(ctx.run.graph, node)
        try:
            message = step_prompt(
                node,
                ctx.inputs,
                trial=ctx.trial,
                flow_name=self._flow_name(ctx.run.workflow_id),
                labels=_labels(ctx),
                ends_on_answer=ends,
                reply_to="send" if sends else "steps" if downstream(ctx.run.graph, node.id) else "",
            )
        except GraphError as error:
            raise StepFailed(error.message) from error
        facts = StepFacts(
            run_id=ctx.run.id, node_id=node.id, trial=ctx.trial, answer=fields,
            task=step_task(node), ends_on_answer=ends, sends_later=sends,
        )

        result = await self._turn(ctx, profile, message, ctx.idempotency_key, facts)
        text = result.text
        last = result
        values: dict[str, Any] = {}
        if fields:
            values, problems = await self._read_answer(profile, ctx.session_key, fields, result)
            if problems:
                last = await self._turn(
                    ctx,
                    profile,
                    repair_prompt(fields, [sentence for _name, sentence in problems]),
                    ctx.idempotency_key + REPAIR_SUFFIX,
                    facts,
                )
                values, problems = await self._read_answer(profile, ctx.session_key, fields, last)
                if problems:
                    raise StepFailed(_did_not_return(fields, problems))
                if not text:
                    text = last.text
            if text == ANSWER_TAKEN:
                # The turn ended on its answer: the values are what the step says.
                text = "\n".join(f"{name}: {_words(value)}" for name, value in values.items())

        port = "out"
        if node.kind == "check":
            port = "yes" if values.get("answer") is True else "no"
        output = StepOutput(
            text=text,
            fields=values,
            port=port,
            detail={"profile": profile, "turnRunId": last.run_id},
        )
        return self._capped(ctx, output)

    async def stop(self, step: Step) -> None:
        """Abort the turn the step is tied to. Never raises."""
        profile = step.tie.get("profile")
        run_id = step.tie.get("turnRunId")
        if not (isinstance(profile, str) and profile and isinstance(run_id, str) and run_id):
            return
        try:
            await self._turns.abort(profile, run_id)
        except Exception as exc:  # noqa: BLE001 - a stop is best effort and never fails its caller
            logger.warning("Workflow step: could not stop turn {} of agent {}: {}", run_id, profile, exc)

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """Always ``None``: a cut turn is never sent again here; the owner decides."""
        return None

    # ── a turn ──────────────────────────────────────────────────────

    async def _turn(
        self,
        ctx: StepContext,
        profile: str,
        message: str,
        idempotency_key: str,
        facts: StepFacts,
    ) -> TurnResult:
        async def started(run_id: str) -> None:
            await ctx.tie({"profile": profile, "sessionKey": ctx.session_key, "turnRunId": run_id})

        result = await self._turns.run(
            profile,
            session_key=ctx.session_key,
            message=message,
            idempotency_key=idempotency_key,
            facts=facts,
            on_started=started,
            report=ctx.report,
        )
        if result.state == "aborted":
            raise StepFailed(STOPPED)
        if result.state != "final":
            raise StepFailed(result.text or "The agent could not finish the step.", retryable=True)
        return result

    async def _read_answer(
        self,
        profile: str,
        session_key: str,
        fields: tuple[AnswerField, ...],
        result: TurnResult,
    ) -> tuple[dict[str, Any], list[_Problem]]:
        calls = await self._turns.tool_calls(profile, session_key, ANSWER_TOOL)
        if calls:
            return _answer_problems(fields, calls[-1])
        raw = _json_answer(result.text)
        if raw is not None:
            return _answer_problems(fields, raw)
        values, problems = _answer_problems(fields, {})
        if problems:
            problems.insert(0, (None, NO_ANSWER))
        return values, problems

    def _flow_name(self, workflow_id: str) -> str:
        if self._flow_names is None:
            return ""
        try:
            name = self._flow_names(workflow_id)
        except Exception as exc:  # noqa: BLE001 - a flow deleted under its run still runs
            logger.debug("Workflow step: no name for flow {}: {}", workflow_id, exc)
            return ""
        return name if isinstance(name, str) else ""

    def _capped(self, ctx: StepContext, output: StepOutput) -> StepOutput:
        try:
            return cap_output(output, self._spill_dir, f"{ctx.run.id}-{ctx.node.id}-{ctx.attempt}")
        except OSError as exc:
            logger.warning("Workflow step {}/{}: could not write its output: {}", ctx.run.id, ctx.node.id, exc)
            raise StepFailed(NOT_SAVED) from exc

    # ── a check by a field ──────────────────────────────────────────

    def _check_by_field(self, ctx: StepContext) -> StepOutput:
        config = ctx.node.config
        join = config.get("join", "and")
        if join not in CHECK_JOINS:
            raise StepFailed(f"This check joins its values with {_shown(join)}; use and or or.")
        values = check_values(ctx.node)
        said: list[str] = []
        met = join == "and"
        for entry in values:
            if not isinstance(entry, dict):
                raise StepFailed(f"This check has a value it cannot read: {_shown(entry)}.")
            ok, words = self._one_value(ctx, entry)
            said.append(words)
            if ok != met:
                # ``and`` is decided by the first value that is not met, ``or`` by the first that is.
                met = ok
                break
        port = "yes" if met else "no"
        first = values[0] if isinstance(values[0], dict) else {}
        detail: dict[str, Any] = {"ref": str(first.get("ref") or "").strip(), "field": str(first.get("field") or "").strip()}
        if len(values) > 1:
            detail["join"] = join
        return StepOutput(text=f" {join} ".join(said) + f" → {port}", port=port, detail=detail)

    @staticmethod
    def _one_value(ctx: StepContext, entry: dict[str, Any]) -> tuple[bool, str]:
        """Whether one compared value is met, and how the output says it."""
        ref = entry.get("ref")
        ref = ref.strip() if isinstance(ref, str) else ""
        name = str(entry.get("field") or "").strip()
        op = entry.get("op", "=")
        if op is None:
            op = "="
        if op not in CHECK_OPS:
            raise StepFailed(f"This check compares {name or 'a value'} with {_shown(op)}, which it does not know.")
        source = ctx.run.graph.by_ref(ref) if ref else None
        label = json.dumps(_label_of(source, ref) or "?", ensure_ascii=False)
        if not ref:
            raise StepFailed(f'This check reads "{name}" but does not say which step it comes from.')
        output = ctx.inputs.get(ref)
        value = output.fields.get(name) if output is not None else None
        if value is None:
            raise StepFailed(f'Step {label} gave no value for "{name}", so this check cannot decide.')
        expected = entry.get("is")
        where = f'"{ref}.{name}"'
        ok = _compares(value, op, expected, where)
        words = f"{name} is {_words(value)}"
        if op != "=":
            words += f", {_OP_WORDS[op]} {_words(expected)}"
        return ok, words


# ── helpers ─────────────────────────────────────────────────────────


def _label_of(node: Node | None, ref: str) -> str:
    if node is not None and node.name.strip():
        return node.name.strip()
    return ref


def _labels(ctx: StepContext) -> dict[str, str]:
    """Each input's step name by ref, for the prompt's data blocks."""
    return {ref: _label_of(ctx.run.graph.by_ref(ref), ref) for ref in ctx.inputs}


def _did_not_return(fields: tuple[AnswerField, ...], problems: list[_Problem]) -> str:
    named = {name for name, _sentence in problems if name is not None}
    names = [item.name for item in fields if item.name in named]
    if not names:
        names = [item.name for item in fields if not item.optional] or [item.name for item in fields]
    # What the agent was told is for the agent: only a sentence about a field helps its owner.
    said = " ".join(sentence for name, sentence in problems if name is not None)
    return (
        f"The agent did its work but did not give the values this step must return ({', '.join(names)})."
        f"{' ' + said if said else ''} Run the step again. If it happens again, say in the task what each "
        "value is, or give the step to an agent with a stronger model."
    )


def _words(value: Any) -> str:
    if isinstance(value, bool):
        text = "yes" if value else "no"
    elif isinstance(value, float) and value.is_integer():
        text = str(int(value))
    elif isinstance(value, (list, tuple)):
        text = ", ".join(_words(item) for item in value)
    else:
        text = str(value)
    if len(text) > _MAX_VALUE_WORDS_CHARS:
        text = text[: _MAX_VALUE_WORDS_CHARS - 1] + "…"
    return text


_OP_WORDS = {
    "!=": "not", ">": "more than", ">=": "at least", "<": "less than", "<=": "at most", "contains": "containing",
}


def _compares(value: Any, op: str, expected: Any, where: str) -> bool:
    """Whether an upstream field's ``value`` stands to ``expected`` as ``op`` says."""
    if op in ("=", "!="):
        return _matches(value, expected, where) is (op == "=")
    if op == "contains":
        if not isinstance(expected, str) or not expected.strip():
            raise StepFailed(f"This check looks for a text in {where} but says no text.")
        wanted = expected.strip().casefold()
        if isinstance(value, str):
            return wanted in value.casefold()
        if isinstance(value, list):
            return any(isinstance(item, str) and wanted in item.casefold() for item in value)
        raise StepFailed(f"This check looks for a text in {where}, which is {_shown(value)}, not a text.")
    limit = _number(expected)
    if limit is None:
        raise StepFailed(f"This check compares {where} with {_shown(expected)}; compare it with a number.")
    if isinstance(value, bool) or isinstance(value, list):
        raise StepFailed(f"This check compares {where}, which is {_shown(value)}, as a number.")
    number = value if isinstance(value, (int, float)) else _written_number(value)
    if number is None:
        raise StepFailed(f"This check compares {where} as a number, but it is {_shown(value)}.")
    return {">": number > limit, ">=": number >= limit, "<": number < limit, "<=": number <= limit}[op]


def _written_number(value: Any) -> float | None:
    """A number as a person writes it in a text: ``1200``, ``1,5``, ``1.250,50`` or ``1,250.50``."""
    if not isinstance(value, str):
        return None
    text = value.strip().replace(" ", "").replace("\u00a0", "")
    if "," in text and "." in text:
        decimal = "," if text.rindex(",") > text.rindex(".") else "."
        text = text.replace("." if decimal == "," else ",", "").replace(",", ".")
    elif text.count(",") == 1:
        text = text.replace(",", ".")
    number = _number(text)
    return None if number is None else float(number)


def _matches(value: Any, expected: Any, where: str) -> bool:
    """Whether an upstream field's ``value`` is ``expected`` (``config["is"]``)."""
    if expected is None:
        raise StepFailed(f"This check has no value of {where} that means yes.")
    if isinstance(value, bool):
        wanted = _yes_no(expected)
        if wanted is None:
            raise StepFailed(
                f"This check compares {where}, a yes / no value, with {_shown(expected)}; "
                "compare it with true or false."
            )
        return value is wanted
    if isinstance(value, (int, float)):
        number = _number(expected)
        if number is None:
            raise StepFailed(
                f"This check compares {where}, a number, with {_shown(expected)}; compare it with a number."
            )
        return value == number
    wanted_text = _words(expected).strip().casefold() if not isinstance(expected, str) else expected.strip().casefold()
    if isinstance(value, str):
        return value.strip().casefold() == wanted_text
    if isinstance(value, list):
        return any(isinstance(item, str) and item.strip().casefold() == wanted_text for item in value)
    raise StepFailed(f"This check cannot compare {where} ({_shown(value)}) with {_shown(expected)}.")
