from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from julep import app, deploy, think, tool
from julep.dotctx import Reasoner
from julep.execution.blobstore import InMemoryBlobStore
from julep.execution.chat_export import chat_examples
from julep.execution.effects import (
    InvokeReasonerInput,
    WorkerContext,
    configure,
    invokeReasoner,
    set_trajectory_sink,
)
from julep.execution.llm import complete_reasoner
from julep.registry import DEFAULT_REGISTRY, Registry
from julep.trajectory import InMemoryTrajectoryStore

CITY = {"type": "object", "properties": {"city": {"type": "string"}}}


@tool(effect="read", idempotent=True, name="weather.lookup")
def weather_lookup(city: Any) -> dict[str, Any]:
    """Current weather for a city."""
    return {"celsius": 30}


def _completion(content: str | None = None, call: tuple[str, str] | None = None) -> Any:
    calls = None
    if call is not None:
        function = SimpleNamespace(name=call[0], arguments=call[1])
        calls = [SimpleNamespace(id="c1", type="function", function=function)]
    message = SimpleNamespace(content=content, parsed=None, tool_calls=calls)
    return SimpleNamespace(model="m", choices=[SimpleNamespace(message=message)], usage=None)


def _parsed(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Messages with JSON content decoded: recordings sort keys, requests don't."""
    out = []
    for message in messages:
        try:
            out.append({**message, "content": json.loads(message["content"])})
        except ValueError:
            out.append(message)
    return out


class Recorded:
    """Runs a flow with a scripted model, keeping both the requests and the recording."""

    def __init__(
        self,
        reasoner: Reasoner,
        flow: Any,
        *replies: Any,
        tools: Any = (),
        registry: Registry | None = None,
    ) -> None:
        self.registry = registry or Registry()
        self.registry.reasoners[reasoner.name] = reasoner
        self.reasoner = reasoner
        self.deployment = deploy(flow, tools=tools, reasoners=(reasoner,))
        self.sent: list[dict[str, Any]] = []
        self.store = InMemoryTrajectoryStore()
        self.blobs = InMemoryBlobStore()
        self._replies = iter(replies)

    async def _complete(self, **kwargs: Any) -> Any:
        self.sent.append(kwargs)
        return next(self._replies)

    async def _call(self, value: Any) -> Any:
        tools = [dict(t) for n in self.deployment.flow.walk() for t in (n.tool_defs or ())]
        result = await complete_reasoner(
            self.reasoner,
            value,
            acompletion=self._complete,
            tools=tools or None,
            registry=self.registry,
        )
        return result.reply

    def run(self, value: Any) -> None:
        asyncio.run(
            self.deployment.adry_run(
                value,
                reasoners={self.reasoner.name: self._call},
                run_id="r1",
                trajectory_sink=self.store,
                trajectory_blob_store=self.blobs,
            )
        )

    def lines(self, **kwargs: Any) -> list[str]:
        return asyncio.run(
            self.store.export_trajectory_jsonl_hydrated("r1", self.blobs, **kwargs)
        )

    def examples(self) -> list[dict[str, Any]]:
        return chat_examples(self.lines(), flow=self.deployment.flow, registry=self.registry)

    def assert_matches_requests(self) -> list[dict[str, Any]]:
        examples = self.examples()
        rebuilt = [_parsed(e["messages"][:-1]) for e in examples]
        assert rebuilt == [_parsed(s["messages"]) for s in self.sent]
        assert [e.get("tools") for e in examples] == [s.get("tools") for s in self.sent]
        return examples


def _speak(ctx: Any) -> str:
    return f"Speak {ctx.get('lang')}."


def _greet(ctx: Any) -> str:
    return f"Greet {ctx.get('name')}."


def test_text_reply() -> None:
    run = Recorded(
        Reasoner("sum", "openai:gpt-4o", system="Be brief."), think("sum"), _completion("héllo")
    )
    run.run({"text": "a long story"})

    [example] = run.assert_matches_requests()
    assert example == {
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": '{"text": "a long story"}'},
            {"role": "assistant", "content": "héllo"},
        ],
        "run_id": "r1",
        "step_id": example["step_id"],
        "reasoner": "sum",
    }


@pytest.mark.parametrize("model", ["openai:gpt-4o", "gemini:gemini-2.5-flash"])
def test_schema_is_in_the_prompt_only_when_it_was_sent_there(model: str) -> None:
    run = Recorded(
        Reasoner("where", model, system="Find it.", reply=CITY),
        think("where"),
        _completion('{"city": "Pune"}'),
    )
    run.run("I live in Pune")

    [example] = run.assert_matches_requests()
    assert ("JSON Schema" in example["messages"][0]["content"]) is model.startswith("gemini")
    assert json.loads(example["messages"][-1]["content"]) == {"city": "Pune"}


def test_rendered_prompts_are_rebuilt() -> None:
    # deploy() resolves renderers from the default registry; conftest restores it.
    DEFAULT_REGISTRY.register_renderer("sys", _speak)
    DEFAULT_REGISTRY.register_renderer("usr", _greet)
    run = Recorded(
        Reasoner("greet", "openai:gpt-4o", system_render="sys", user_render="usr"),
        think("greet"),
        _completion("hi"),
        registry=DEFAULT_REGISTRY,
    )
    run.run({"lang": "Marathi", "name": "Asha"})

    [example] = run.assert_matches_requests()
    assert [m["content"] for m in example["messages"]] == ["Speak Marathi.", "Greet Asha.", "hi"]


def test_tool_calls_use_the_names_the_model_saw() -> None:
    run = Recorded(
        Reasoner("agent", "openai:gpt-4o", system="Use tools."),
        app("agent", tools=["weather.lookup"], max_rounds=3, native_tools=True),
        _completion(call=("weather_lookup", '{"city": "Pune"}')),
        _completion('{"output": "30C"}'),
        tools=(weather_lookup,),
    )
    run.run({"q": "Weather in Pune?"})

    first, last = run.assert_matches_requests()
    assert first["tools"][0]["function"]["name"] == "weather_lookup"
    assert first["messages"][-1] == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "type": "function",
                "function": {"name": "weather_lookup", "arguments": {"city": "Pune"}},
            }
        ],
    }
    assert last["messages"][-1]["content"] == '{"output": "30C"}'


def test_redaction_applies_to_examples() -> None:
    run = Recorded(
        Reasoner("sum", "openai:gpt-4o"), think("sum"), _completion("ok")
    )
    run.run({"api_key": "sk-live-123", "text": "hi"})

    assert "sk-live-123" in json.dumps(run.sent[0]["messages"])
    assert "sk-live-123" not in json.dumps(run.examples())


def _durable(run: Recorded, value: Any, **kwargs: Any) -> None:
    async def llm(reasoner: Any, value: Any, principal: Any, transcript: Any, dispatch: Any) -> Any:
        return await complete_reasoner(
            reasoner, value, acompletion=run._complete, transcript=transcript
        )

    DEFAULT_REGISTRY.reasoners[run.reasoner.name] = run.reasoner
    configure(WorkerContext(llm=llm, blob_store=run.blobs))
    set_trajectory_sink(run.store, run.blobs)
    try:
        asyncio.run(
            invokeReasoner(
                InvokeReasonerInput(
                    reasoner=run.reasoner.name,
                    value=value,
                    cid="r1-round-0",
                    run_id="r1",
                    root_run_id="r1",
                    **kwargs,
                )
            )
        )
    finally:
        configure(WorkerContext())
        set_trajectory_sink(None)


def test_worker_recording() -> None:
    run = Recorded(
        Reasoner("agent", "openai:gpt-4o", system="Go."), app("agent", tools=[]), _completion("ok")
    )
    _durable(run, {"input": "hi", "trace": []})

    run.assert_matches_requests()


def test_calls_with_unrecorded_history_are_skipped(caplog: pytest.LogCaptureFixture) -> None:
    run = Recorded(
        Reasoner("agent", "openai:gpt-4o"), app("agent", tools=[]), _completion("ok")
    )
    _durable(
        run,
        {"input": "hi", "trace": []},
        transcript=[{"role": "user", "content": "hi"}],
        ctx={"scope": "whole_session", "maxTokens": 1000},
    )

    with caplog.at_level(logging.WARNING):
        assert run.examples() == []
    assert "earlier turns" in caplog.text


def test_unknown_steps_are_skipped(caplog: pytest.LogCaptureFixture) -> None:
    run = Recorded(Reasoner("sum", "openai:gpt-4o"), think("sum"), _completion("ok"))
    run.run("hi")
    [line] = run.lines()
    old = json.loads(line)
    old["attrs"] = {}

    with caplog.at_level(logging.WARNING):
        assert chat_examples([json.dumps(old)], flow=run.deployment.flow) == []
        assert chat_examples([line], flow=think("other"), registry=run.registry) == []
    assert "before reasoner names" in caplog.text
    assert "not in the flow" in caplog.text
