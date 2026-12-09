"""The provider object of an agent that runs on Claude Code.

An agent on Claude Code does not send its turns through ``chat()``: the agent
loop hands each turn to the Claude Code engine (``flowly/claude_code/``), which
runs the person's own ``claude`` program. Anthropic's terms allow that, and do
not allow using a Claude plan as a model API, so this object never calls Claude
itself.

Flowly's own background work (a chat's title, compacting a long history, goal
checks, the meeting coach, …) asks the agent's provider for a short completion.
That goes to ``background``: the provider Flowly would use with no explicit
choice (the Flowly account, then the person's API keys), on the model the agent
last chose there (owner's decision, 2026-12-09). With none connected the call
returns an error reply, which every such caller already treats as "skip".
"""

from __future__ import annotations

from typing import Any, AsyncIterator

from flowly.providers.base import LLMProvider, LLMResponse

#: Model names Claude Code takes for "the latest model of this family";
#: ``default`` leaves the choice to Claude Code.
CLAUDE_CODE_MODEL_ALIASES: tuple[str, ...] = ("default", "fable", "opus", "sonnet", "haiku")

NO_BACKGROUND_REPLY = (
    "Error calling LLM: this agent runs on Claude Code, and no other provider "
    "is connected for background work."
)


def claude_code_model_fits(model: str) -> bool:
    """True for a model name Claude Code takes: an alias or a full ``claude-…`` id."""
    m = (model or "").strip().lower()
    return m in CLAUDE_CODE_MODEL_ALIASES or m.startswith("claude-")


class ClaudeCodeProvider(LLMProvider):
    """Marks an agent as running on Claude Code; answers background calls
    through ``background``."""

    engine_only = True

    def __init__(self, *, config: Any, claude_bin: str, background: LLMProvider | None = None):
        super().__init__(api_key=None, api_base=None)
        self.config = config
        self.claude_bin = claude_bin
        self.background = background

    def get_default_model(self) -> str:
        return (getattr(self.config, "model", "") or "").strip() or "default"

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        timeout: float | None = None,
        purpose: str | None = None,
        reasoning: bool | None = None,
    ) -> LLMResponse:
        # ``model`` is the agent's Claude Code model ("sonnet"); the background
        # provider runs its own.
        del model
        if self.background is None:
            return LLMResponse(content=NO_BACKGROUND_REPLY, finish_reason="error")
        return await self.background.chat(
            messages=messages, tools=tools, model=None, max_tokens=max_tokens,
            temperature=temperature, timeout=timeout, purpose=purpose, reasoning=reasoning,
        )

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        tool_choice: str = "auto",
        reasoning: bool | None = None,
    ) -> AsyncIterator[LLMResponse]:
        del model
        if self.background is None:
            yield LLMResponse(content=NO_BACKGROUND_REPLY, finish_reason="error")
            return
        async for part in self.background.chat_stream(
            messages=messages, tools=tools, model=None, max_tokens=max_tokens,
            temperature=temperature, tool_choice=tool_choice, reasoning=reasoning,
        ):
            yield part
