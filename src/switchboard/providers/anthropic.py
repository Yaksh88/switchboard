from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from switchboard.errors import InvalidRequestError, ProviderError
from switchboard.providers.base import HttpProvider
from switchboard.schemas import (
    AssistantMessage,
    ChatCompletionChunk,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    Choice,
    ChunkChoice,
    Delta,
    DeltaToolCall,
    DeltaToolCallFunction,
    FinishReason,
    ToolCall,
    ToolCallFunction,
    Usage,
    new_completion_id,
)

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 1024

_STOP_REASONS: dict[str, FinishReason] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


def _tool_input(arguments: object) -> dict[str, Any]:
    """OpenAI carries tool arguments as a JSON string; Anthropic wants the parsed object."""
    if isinstance(arguments, dict):
        return arguments
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else {}
    except ValueError as exc:
        raise InvalidRequestError(
            f"tool_calls[].function.arguments must be valid JSON: {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise InvalidRequestError("tool_calls[].function.arguments must be a JSON object")
    return parsed


def _blocks(msg: ChatMessage) -> tuple[str, list[dict[str, Any]]]:
    """The Anthropic role and content blocks for one OpenAI message."""
    if msg.role == "tool":
        # A tool's reply goes back as a user turn holding a tool_result block.
        return "user", [
            {"type": "tool_result", "tool_use_id": msg.tool_call_id or "", "content": msg.text()}
        ]
    blocks: list[dict[str, Any]] = []
    if text := msg.text():
        blocks.append({"type": "text", "text": text})
    if msg.role == "assistant":
        for call in msg.tool_calls or []:
            function = call.get("function", {})
            blocks.append(
                {
                    "type": "tool_use",
                    "id": call.get("id", ""),
                    "name": function.get("name", ""),
                    "input": _tool_input(function.get("arguments")),
                }
            )
    return ("assistant" if msg.role == "assistant" else "user"), blocks


def to_anthropic_messages(messages: list[ChatMessage]) -> tuple[str | None, list[dict[str, Any]]]:
    """Split out the system prompt and convert the rest to alternating Anthropic turns.

    Anthropic requires user and assistant turns to alternate, so consecutive messages with the
    same role are merged: several tool results become blocks of one user turn.
    """
    system_parts: list[str] = []
    turns: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role in ("system", "developer"):
            system_parts.append(msg.text())
            continue
        role, blocks = _blocks(msg)
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": blocks})

    for turn in turns:
        blocks = turn["content"]
        if all(b["type"] == "text" for b in blocks):
            turn["content"] = "\n\n".join(b["text"] for b in blocks)
    return ("\n\n".join(system_parts) or None), turns


def to_anthropic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted = []
    for tool in tools:
        function = tool.get("function", {})
        converted.append(
            {
                "name": function.get("name", ""),
                "description": function.get("description", ""),
                "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return converted


def to_anthropic_tool_choice(choice: str | dict[str, Any]) -> dict[str, Any] | None:
    """OpenAI's tool_choice as Anthropic's. ``None`` means "don't send any tools"."""
    if choice == "none":
        return None
    if choice == "required":
        return {"type": "any"}
    if isinstance(choice, dict):
        name = choice.get("function", {}).get("name")
        return {"type": "tool", "name": name} if name else {"type": "auto"}
    return {"type": "auto"}


class AnthropicProvider(HttpProvider):
    """Translates OpenAI chat requests to the Anthropic Messages API and back."""

    default_base_url = "https://api.anthropic.com/v1"

    def auth_headers(self) -> dict[str, str]:
        return {"x-api-key": self.config.api_key or "", "anthropic-version": ANTHROPIC_VERSION}

    def _payload(self, req: ChatCompletionRequest, model: str, *, stream: bool) -> dict[str, Any]:
        system, messages = to_anthropic_messages(req.messages)

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": req.max_tokens or DEFAULT_MAX_TOKENS,
            "stream": stream,
        }
        if system:
            payload["system"] = system
        if req.temperature is not None:
            # OpenAI's range is [0, 2]; Anthropic's is [0, 1].
            payload["temperature"] = min(req.temperature, 1.0)
        if req.top_p is not None:
            payload["top_p"] = req.top_p
        if stops := req.stop_list():
            payload["stop_sequences"] = stops
        if req.tools:
            choice = to_anthropic_tool_choice(req.tool_choice or "auto")
            if choice is not None:
                payload["tools"] = to_anthropic_tools(req.tools)
                payload["tool_choice"] = choice
        return payload

    async def complete(self, req: ChatCompletionRequest, model: str) -> ChatCompletionResponse:
        try:
            response = await self.client.post(
                "/messages", json=self._payload(req, model, stream=False)
            )
        except httpx.HTTPError as exc:
            raise self.map_transport_error(exc) from exc
        self.raise_for_status(response)
        body = response.json()
        blocks = body.get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b["type"] == "text")
        calls = [
            ToolCall(
                id=b["id"],
                function=ToolCallFunction(name=b["name"], arguments=json.dumps(b.get("input", {}))),
            )
            for b in blocks
            if b["type"] == "tool_use"
        ]
        usage = body.get("usage", {})
        return ChatCompletionResponse(
            model=body.get("model", model),
            choices=[
                Choice(
                    # OpenAI sends null content when the turn is only tool calls.
                    message=AssistantMessage(
                        content=text or (None if calls else ""), tool_calls=calls or None
                    ),
                    finish_reason=_STOP_REASONS.get(body.get("stop_reason") or "", "stop"),
                )
            ],
            usage=Usage.of(usage.get("input_tokens", 0), usage.get("output_tokens", 0)),
        )

    async def stream(
        self, req: ChatCompletionRequest, model: str
    ) -> AsyncIterator[ChatCompletionChunk]:
        chunk_id = new_completion_id()
        input_tokens = output_tokens = 0
        finish: FinishReason | None = None
        tool_index: dict[int, int] = {}  # Anthropic content-block index -> OpenAI tool-call index
        try:
            async with self.client.stream(
                "POST", "/messages", json=self._payload(req, model, stream=True)
            ) as response:
                if not response.is_success:
                    await response.aread()
                    self.raise_for_status(response)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[5:].strip())
                    match event["type"]:
                        case "message_start":
                            input_tokens = event["message"]["usage"].get("input_tokens", 0)
                            yield ChatCompletionChunk(
                                id=chunk_id,
                                model=model,
                                choices=[ChunkChoice(delta=Delta(role="assistant", content=""))],
                            )
                        case "content_block_delta" if event["delta"].get("type") == "text_delta":
                            yield ChatCompletionChunk(
                                id=chunk_id,
                                model=model,
                                choices=[ChunkChoice(delta=Delta(content=event["delta"]["text"]))],
                            )
                        case "content_block_start" if event["content_block"]["type"] == "tool_use":
                            block = event["content_block"]
                            tool_index[event["index"]] = len(tool_index)
                            yield self._tool_chunk(
                                chunk_id,
                                model,
                                DeltaToolCall(
                                    index=tool_index[event["index"]],
                                    id=block["id"],
                                    type="function",
                                    function=DeltaToolCallFunction(
                                        name=block["name"], arguments=""
                                    ),
                                ),
                            )
                        case "content_block_delta" if (
                            event["delta"].get("type") == "input_json_delta"
                            and event["index"] in tool_index
                        ):
                            yield self._tool_chunk(
                                chunk_id,
                                model,
                                DeltaToolCall(
                                    index=tool_index[event["index"]],
                                    function=DeltaToolCallFunction(
                                        arguments=event["delta"]["partial_json"]
                                    ),
                                ),
                            )
                        case "message_delta":
                            output_tokens = event.get("usage", {}).get("output_tokens", 0)
                            reason = event["delta"].get("stop_reason") or ""
                            finish = _STOP_REASONS.get(reason, "stop")
                        case "error":
                            raise self.stream_error(event)
        except httpx.HTTPError as exc:
            raise self.map_transport_error(exc) from exc

        yield ChatCompletionChunk(
            id=chunk_id,
            model=model,
            choices=[ChunkChoice(delta=Delta(), finish_reason=finish or "stop")],
            usage=Usage.of(input_tokens, output_tokens),
        )

    @staticmethod
    def _tool_chunk(chunk_id: str, model: str, call: DeltaToolCall) -> ChatCompletionChunk:
        return ChatCompletionChunk(
            id=chunk_id, model=model, choices=[ChunkChoice(delta=Delta(tool_calls=[call]))]
        )

    def stream_error(self, event: dict[str, Any]) -> ProviderError:
        err = event.get("error", {})
        overloaded = err.get("type") == "overloaded_error"
        return ProviderError(
            self.name, err.get("message", "stream error"), status_code=529 if overloaded else 502
        )
