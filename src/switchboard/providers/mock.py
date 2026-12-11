from __future__ import annotations

import asyncio
import json
import random
from collections.abc import AsyncIterator

from switchboard.errors import ProviderError
from switchboard.providers.base import Provider
from switchboard.schemas import (
    AssistantMessage,
    ChatCompletionChunk,
    ChatCompletionRequest,
    ChatCompletionResponse,
    Choice,
    ChunkChoice,
    Delta,
    DeltaToolCall,
    DeltaToolCallFunction,
    ToolCall,
    ToolCallFunction,
    Usage,
    new_completion_id,
)
from switchboard.tokens import estimate_tokens


class MockProvider(Provider):
    """Deterministic in-process provider.

    Echoes the last user message. ``latency_ms`` and ``failure_rate`` let you
    exercise fallback, circuit breaking and timeouts without real API keys.
    """

    async def _simulate(self) -> None:
        if self.config.latency_ms:
            await asyncio.sleep(self.config.latency_ms / 1000)
        if self.config.failure_rate and random.random() < self.config.failure_rate:
            raise ProviderError(self.name, "simulated upstream failure", status_code=503)

    def _reply(self, req: ChatCompletionRequest) -> tuple[str, int]:
        last = req.messages[-1]
        if last.role == "tool":
            text = f"echo: {last.text()}"
        else:
            last_user = next((m.text() for m in reversed(req.messages) if m.role == "user"), "")
            text = f"echo: {last_user}"
        prompt_tokens = sum(estimate_tokens(m.text()) for m in req.messages)
        return text, prompt_tokens

    @staticmethod
    def _tool_call(req: ChatCompletionRequest) -> ToolCall | None:
        """When tools are offered and the last turn isn't a tool result, call the first tool."""
        if not req.tools or req.messages[-1].role == "tool":
            return None
        name = req.tools[0].get("function", {}).get("name", "tool")
        last_user = next((m.text() for m in reversed(req.messages) if m.role == "user"), "")
        arguments = json.dumps({"echo": last_user})
        return ToolCall(
            id=f"call_{new_completion_id()[-8:]}",
            function=ToolCallFunction(name=name, arguments=arguments),
        )

    async def complete(self, req: ChatCompletionRequest, model: str) -> ChatCompletionResponse:
        await self._simulate()
        text, prompt_tokens = self._reply(req)
        if call := self._tool_call(req):
            return ChatCompletionResponse(
                model=model,
                choices=[
                    Choice(
                        message=AssistantMessage(content=None, tool_calls=[call]),
                        finish_reason="tool_calls",
                    )
                ],
                usage=Usage.of(prompt_tokens, estimate_tokens(call.function.arguments)),
            )
        return ChatCompletionResponse(
            model=model,
            choices=[Choice(message=AssistantMessage(content=text))],
            usage=Usage.of(prompt_tokens, estimate_tokens(text)),
        )

    async def stream(
        self, req: ChatCompletionRequest, model: str
    ) -> AsyncIterator[ChatCompletionChunk]:
        await self._simulate()
        text, prompt_tokens = self._reply(req)
        chunk_id = new_completion_id()
        yield ChatCompletionChunk(
            id=chunk_id, model=model, choices=[ChunkChoice(delta=Delta(role="assistant"))]
        )
        if call := self._tool_call(req):
            # Stream the call the way providers do: id and name first, then argument fragments.
            half = len(call.function.arguments) // 2
            pieces = [call.function.arguments[:half], call.function.arguments[half:]]
            starts = DeltaToolCall(
                index=0,
                id=call.id,
                type="function",
                function=DeltaToolCallFunction(name=call.function.name, arguments=""),
            )
            for fragment in [starts] + [
                DeltaToolCall(index=0, function=DeltaToolCallFunction(arguments=piece))
                for piece in pieces
            ]:
                if self.config.chunk_delay_ms:
                    await asyncio.sleep(self.config.chunk_delay_ms / 1000)
                yield ChatCompletionChunk(
                    id=chunk_id,
                    model=model,
                    choices=[ChunkChoice(delta=Delta(tool_calls=[fragment]))],
                )
            yield ChatCompletionChunk(
                id=chunk_id,
                model=model,
                choices=[ChunkChoice(delta=Delta(), finish_reason="tool_calls")],
                usage=Usage.of(prompt_tokens, estimate_tokens(call.function.arguments)),
            )
            return
        for word in text.split(" "):
            if self.config.chunk_delay_ms:
                await asyncio.sleep(self.config.chunk_delay_ms / 1000)
            yield ChatCompletionChunk(
                id=chunk_id, model=model, choices=[ChunkChoice(delta=Delta(content=word + " "))]
            )
        yield ChatCompletionChunk(
            id=chunk_id,
            model=model,
            choices=[ChunkChoice(delta=Delta(), finish_reason="stop")],
            usage=Usage.of(prompt_tokens, estimate_tokens(text)),
        )
