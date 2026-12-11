from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient

from switchboard.cache.keys import exact_key, semantic_namespace
from switchboard.cache.replay import replay_as_chunks
from switchboard.config import ProviderConfig
from switchboard.errors import InvalidRequestError
from switchboard.providers import AnthropicProvider, MockProvider, OpenAIProvider
from switchboard.providers.anthropic import (
    to_anthropic_messages,
    to_anthropic_tool_choice,
    to_anthropic_tools,
)
from switchboard.schemas import (
    AssistantMessage,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    Choice,
    ToolCall,
    ToolCallFunction,
    Usage,
)

WEATHER = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


def call(call_id: str, name: str, **arguments: Any) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def messages(*raw: dict[str, Any]) -> list[ChatMessage]:
    return [ChatMessage.model_validate(m) for m in raw]


def request(*raw: dict[str, Any], **extra: Any) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate({"model": "m", "messages": list(raw), **extra})


USER = {"role": "user", "content": "What's the weather in Paris?"}


class TestMessageTranslation:
    def test_a_tool_round_trip_becomes_tool_use_and_tool_result_blocks(self) -> None:
        system, turns = to_anthropic_messages(
            messages(
                {"role": "system", "content": "Be brief."},
                USER,
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [call("t1", "get_weather", city="Paris")],
                },
                {"role": "tool", "tool_call_id": "t1", "content": "18C and sunny"},
            )
        )
        assert system == "Be brief."
        assert turns == [
            {"role": "user", "content": "What's the weather in Paris?"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "get_weather",
                        "input": {"city": "Paris"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "18C and sunny"}
                ],
            },
        ]

    def test_several_tool_results_merge_into_one_user_turn(self) -> None:
        _, turns = to_anthropic_messages(
            messages(
                USER,
                {
                    "role": "assistant",
                    "tool_calls": [
                        call("a", "get_weather", city="Paris"),
                        call("b", "get_weather", city="Rome"),
                    ],
                },
                {"role": "tool", "tool_call_id": "a", "content": "sunny"},
                {"role": "tool", "tool_call_id": "b", "content": "rainy"},
            )
        )
        assert [t["role"] for t in turns] == ["user", "assistant", "user"]
        results = turns[2]["content"]
        assert [(r["tool_use_id"], r["content"]) for r in results] == [
            ("a", "sunny"),
            ("b", "rainy"),
        ]

    def test_assistant_text_comes_before_its_tool_calls(self) -> None:
        _, turns = to_anthropic_messages(
            messages(
                USER,
                {
                    "role": "assistant",
                    "content": "Let me check.",
                    "tool_calls": [call("t", "get_weather", city="Paris")],
                },
            )
        )
        assert [b["type"] for b in turns[1]["content"]] == ["text", "tool_use"]

    def test_plain_text_turns_still_merge_into_strings(self) -> None:
        _, turns = to_anthropic_messages(
            messages({"role": "user", "content": "hi"}, {"role": "user", "content": "there"})
        )
        assert turns == [{"role": "user", "content": "hi\n\nthere"}]

    @pytest.mark.parametrize("arguments", ["{not json", "[1, 2]"])
    def test_malformed_tool_arguments_are_a_client_error(self, arguments: str) -> None:
        bad = {"id": "t", "type": "function", "function": {"name": "f", "arguments": arguments}}
        with pytest.raises(InvalidRequestError, match="arguments"):
            to_anthropic_messages(messages(USER, {"role": "assistant", "tool_calls": [bad]}))

    def test_empty_tool_arguments_mean_no_arguments(self) -> None:
        empty = {"id": "t", "type": "function", "function": {"name": "f", "arguments": ""}}
        _, turns = to_anthropic_messages(
            messages(USER, {"role": "assistant", "tool_calls": [empty]})
        )
        assert turns[1]["content"][0]["input"] == {}


class TestToolDefinitions:
    def test_function_tools_become_anthropic_tools(self) -> None:
        assert to_anthropic_tools([WEATHER]) == [
            {
                "name": "get_weather",
                "description": "Current weather for a city",
                "input_schema": WEATHER["function"]["parameters"],  # type: ignore[index]
            }
        ]

    def test_a_tool_without_parameters_gets_an_empty_object_schema(self) -> None:
        converted = to_anthropic_tools([{"type": "function", "function": {"name": "ping"}}])
        assert converted[0]["input_schema"] == {"type": "object", "properties": {}}

    @pytest.mark.parametrize(
        ("choice", "expected"),
        [
            ("auto", {"type": "auto"}),
            ("required", {"type": "any"}),
            (
                {"type": "function", "function": {"name": "get_weather"}},
                {"type": "tool", "name": "get_weather"},
            ),
            ("none", None),
        ],
    )
    def test_tool_choice_mapping(self, choice: Any, expected: Any) -> None:
        assert to_anthropic_tool_choice(choice) == expected


def anthropic() -> AnthropicProvider:
    return AnthropicProvider("anthropic", ProviderConfig(type="anthropic", api_key="k"))


def sse(*events: dict[str, Any]) -> bytes:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


class TestAnthropicProvider:
    @respx.mock
    async def test_request_carries_tools_and_the_converted_conversation(self) -> None:
        route = respx.post("https://api.anthropic.com/v1/messages").respond(
            json={"content": [{"type": "text", "text": "ok"}], "usage": {}}
        )
        await anthropic().complete(
            request(
                USER,
                {"role": "assistant", "tool_calls": [call("t1", "get_weather", city="Paris")]},
                {"role": "tool", "tool_call_id": "t1", "content": "sunny"},
                tools=[WEATHER],
                tool_choice="required",
            ),
            "claude-x",
        )
        sent = json.loads(route.calls.last.request.content)
        assert sent["tools"][0]["name"] == "get_weather"
        assert sent["tool_choice"] == {"type": "any"}
        assert sent["messages"][-1]["content"][0]["type"] == "tool_result"

    @respx.mock
    async def test_tool_choice_none_sends_no_tools(self) -> None:
        route = respx.post("https://api.anthropic.com/v1/messages").respond(
            json={"content": [{"type": "text", "text": "ok"}], "usage": {}}
        )
        await anthropic().complete(request(USER, tools=[WEATHER], tool_choice="none"), "claude-x")
        sent = json.loads(route.calls.last.request.content)
        assert "tools" not in sent and "tool_choice" not in sent

    @respx.mock
    async def test_tool_use_blocks_become_tool_calls(self) -> None:
        respx.post("https://api.anthropic.com/v1/messages").respond(
            json={
                "model": "claude-x",
                "content": [
                    {"type": "text", "text": "Checking."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "get_weather",
                        "input": {"city": "Paris"},
                    },
                ],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 20, "output_tokens": 9},
            }
        )
        resp = await anthropic().complete(request(USER, tools=[WEATHER]), "claude-x")

        choice = resp.choices[0]
        assert choice.finish_reason == "tool_calls"
        assert choice.message.content == "Checking."
        (tool_call,) = choice.message.tool_calls or []
        assert (tool_call.id, tool_call.type, tool_call.function.name) == (
            "toolu_1",
            "function",
            "get_weather",
        )
        assert json.loads(tool_call.function.arguments) == {"city": "Paris"}
        assert resp.usage.total_tokens == 29

    @respx.mock
    async def test_a_turn_that_is_only_tool_calls_has_null_content(self) -> None:
        respx.post("https://api.anthropic.com/v1/messages").respond(
            json={
                "content": [{"type": "tool_use", "id": "t", "name": "get_weather", "input": {}}],
                "stop_reason": "tool_use",
                "usage": {},
            }
        )
        resp = await anthropic().complete(request(USER, tools=[WEATHER]), "claude-x")
        assert resp.choices[0].message.content is None

    @respx.mock
    async def test_streamed_tool_use_becomes_incremental_tool_call_chunks(self) -> None:
        respx.post("https://api.anthropic.com/v1/messages").respond(
            content=sse(
                {"type": "message_start", "message": {"usage": {"input_tokens": 11}}},
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Checking."},
                },
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_9",
                        "name": "get_weather",
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": '{"ci'},
                },
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "input_json_delta", "partial_json": 'ty": "Paris"}'},
                },
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 7},
                },
            )
        )
        chunks = [
            c
            async for c in anthropic().stream(
                request(USER, tools=[WEATHER], stream=True), "claude-x"
            )
        ]

        fragments = [f for c in chunks for ch in c.choices for f in ch.delta.tool_calls or []]
        assert (fragments[0].index, fragments[0].id, fragments[0].function.name) == (  # type: ignore[union-attr]
            0,
            "toolu_9",
            "get_weather",
        )
        arguments = "".join(f.function.arguments or "" for f in fragments if f.function)
        assert json.loads(arguments) == {"city": "Paris"}
        assert "".join(ch.delta.content or "" for c in chunks for ch in c.choices) == "Checking."
        assert chunks[-1].choices[0].finish_reason == "tool_calls"
        assert chunks[-1].usage == Usage.of(11, 7)


class TestOpenAIProvider:
    @respx.mock
    async def test_tools_and_tool_messages_pass_through_and_tool_calls_come_back(self) -> None:
        route = respx.post("https://api.openai.com/v1/chat/completions").respond(
            json={
                "id": "c",
                "model": "gpt",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [call("call_1", "get_weather", city="Rome")],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            }
        )
        provider = OpenAIProvider("openai", ProviderConfig(type="openai", api_key="k"))
        resp = await provider.complete(
            request(USER, {"role": "tool", "tool_call_id": "x", "content": "r"}, tools=[WEATHER]),
            "gpt",
        )

        sent = json.loads(route.calls.last.request.content)
        assert sent["tools"] == [WEATHER]
        assert sent["messages"][-1] == {"role": "tool", "tool_call_id": "x", "content": "r"}
        assert resp.choices[0].message.tool_calls[0].function.name == "get_weather"  # type: ignore[index]
        assert resp.choices[0].finish_reason == "tool_calls"


class TestMockProvider:
    def provider(self) -> MockProvider:
        return MockProvider("mock", ProviderConfig(type="mock"))

    async def test_calls_the_first_tool_when_tools_are_offered(self) -> None:
        resp = await self.provider().complete(request(USER, tools=[WEATHER]), "m")
        (tool_call,) = resp.choices[0].message.tool_calls or []
        assert tool_call.function.name == "get_weather"
        assert json.loads(tool_call.function.arguments) == {"echo": USER["content"]}
        assert resp.choices[0].finish_reason == "tool_calls"

    async def test_answers_in_text_once_it_has_a_tool_result(self) -> None:
        resp = await self.provider().complete(
            request(
                USER, {"role": "tool", "tool_call_id": "t", "content": "sunny"}, tools=[WEATHER]
            ),
            "m",
        )
        assert resp.text() == "echo: sunny" and not resp.choices[0].message.tool_calls

    async def test_streams_a_tool_call_in_fragments(self) -> None:
        chunks = [
            c
            async for c in self.provider().stream(request(USER, tools=[WEATHER], stream=True), "m")
        ]
        fragments = [f for c in chunks for ch in c.choices for f in ch.delta.tool_calls or []]
        assert len(fragments) == 3  # id and name, then two pieces of arguments
        assert json.loads("".join(f.function.arguments or "" for f in fragments if f.function)) == {
            "echo": USER["content"]
        }
        assert chunks[-1].choices[0].finish_reason == "tool_calls"


class TestCacheSupport:
    def test_requests_with_different_tools_never_share_a_cache_entry(self) -> None:
        plain = request(USER)
        with_tools = request(USER, tools=[WEATHER])
        other_tools = request(USER, tools=[{"type": "function", "function": {"name": "other"}}])
        forced = request(USER, tools=[WEATHER], tool_choice="required")

        keys = {exact_key(r) for r in (plain, with_tools, other_tools, forced)}
        assert len(keys) == 4
        namespaces = {
            semantic_namespace(request({"role": "system", "content": "s"}, USER, **extra))
            for extra in ({}, {"tools": [WEATHER]})
        }
        assert len(namespaces) == 2

    async def test_a_stored_tool_call_replays_as_a_stream(self) -> None:
        stored = ChatCompletionResponse(
            model="m",
            choices=[
                Choice(
                    message=AssistantMessage(
                        content=None,
                        tool_calls=[
                            ToolCall(
                                id="c1",
                                function=ToolCallFunction(
                                    name="get_weather", arguments='{"city":"Rome"}'
                                ),
                            )
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=Usage.of(3, 4),
        )
        chunks = [c async for c in replay_as_chunks(stored)]
        fragments = [f for c in chunks for ch in c.choices for f in ch.delta.tool_calls or []]
        assert (fragments[0].id, fragments[0].function.name, fragments[0].function.arguments) == (  # type: ignore[union-attr]
            "c1",
            "get_weather",
            '{"city":"Rome"}',
        )
        assert chunks[-1].choices[0].finish_reason == "tool_calls" and chunks[-1].usage == Usage.of(
            3, 4
        )


class TestApi:
    def body(self, **extra: Any) -> dict[str, Any]:
        return {"model": "mock", "messages": [USER], "tools": [WEATHER], **extra}

    def test_non_streaming_response_carries_tool_calls(self, client: TestClient) -> None:
        data = client.post("/v1/chat/completions", json=self.body()).json()
        choice = data["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        assert choice["message"]["content"] is None
        assert choice["message"]["tool_calls"][0]["function"]["name"] == "get_weather"

    def test_streaming_response_carries_tool_call_fragments(self, client: TestClient) -> None:
        with client.stream("POST", "/v1/chat/completions", json=self.body(stream=True)) as resp:
            events = [
                json.loads(line[6:])
                for line in resp.iter_lines()
                if line.startswith("data: ") and line != "data: [DONE]"
            ]
        fragments = [
            f for e in events for c in e["choices"] for f in c["delta"].get("tool_calls", [])
        ]
        assert fragments[0]["function"]["name"] == "get_weather" and fragments[0]["id"]
        assert json.loads("".join(f["function"].get("arguments", "") for f in fragments))["echo"]
        assert events[-1]["choices"][0]["finish_reason"] == "tool_calls"

    def test_a_malformed_tool_call_in_history_is_a_400_for_the_anthropic_provider(
        self, make_client: Callable[..., TestClient]
    ) -> None:
        client = make_client(
            providers={"anthropic": {"type": "anthropic", "api_key": "k"}},
            models={"claude": {"targets": [{"provider": "anthropic", "model": "claude-x"}]}},
        )
        bad = {"id": "t", "type": "function", "function": {"name": "f", "arguments": "{oops"}}
        resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "claude",
                "messages": [USER, {"role": "assistant", "tool_calls": [bad]}],
            },
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["type"] == "invalid_request_error"
