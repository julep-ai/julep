import asyncio
import time

import pytest

pytest.importorskip("opentelemetry.sdk")

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from julep import deploy, flow, think, tool
from julep.execution.llm_result import LlmCallMeta, LlmResult
from julep.execution.phoenix import (
    PhoenixConfig,
    PhoenixExporterHandle,
    export_run_to_phoenix,
    export_temporal_run,
    phoenix_export_hook,
    span_times,
)
from julep.projection import EventType, InMemoryProjection, ProjectionEvent, SpanData


@tool(effect="read", idempotent=True)
def phoenix_lookup(ticket: str) -> dict[str, str]:
    return {"queue": "billing"}


@flow
def phoenix_triage(ticket: str) -> str:
    return think("phoenix_writer", phoenix_lookup(ticket))


def _reply(_value):
    return LlmResult(
        reply="ok",
        meta=LlmCallMeta(
            served_model="gpt-4o-mini",
            provider="openai",
            input_tokens=1200,
            output_tokens=340,
            total_tokens=1540,
            cache_read_tokens=200,
            cost=0.0004,
            started_at=1_800_000_000.0,
            ended_at=1_800_000_002.0,
        ),
    )


def _run(reasoner=_reply):
    deployment = deploy(phoenix_triage, tools=[phoenix_lookup], reasoners=["phoenix_writer"])
    projection = InMemoryProjection()
    try:
        deployment.dry_run("t", reasoners={"phoenix_writer": reasoner}, projection=projection)
    except ValueError:
        pass
    return deployment.flow, projection.events()


@pytest.fixture
def exported():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    handle = PhoenixExporterHandle(tracer=provider.get_tracer("test"), _provider=provider)
    return handle, lambda: {s.name: s for s in exporter.get_finished_spans()}


def test_flow_run_maps_to_openinference(exported):
    handle, spans = exported
    ir, events = _run()

    count = export_run_to_phoenix(
        events, run_id="run-1", tracer=handle.tracer, flow=ir, session_id="s1"
    )

    by_name = spans()
    assert count == len(by_name) == 4
    llm = by_name["phoenix_writer"].attributes
    assert llm["openinference.span.kind"] == "LLM"
    assert llm["llm.model_name"] == "gpt-4o-mini"
    assert llm["llm.provider"] == "openai"
    assert llm["llm.token_count.prompt"] == 1200
    assert llm["llm.token_count.completion"] == 340
    assert llm["llm.token_count.total"] == 1540
    assert llm["llm.token_count.prompt_details.cache_read"] == 200
    assert llm["llm.cost.total"] == 0.0004
    called = by_name["phoenix_lookup"].attributes
    assert called["openinference.span.kind"] == "TOOL"
    assert called["tool.name"] == "phoenix_lookup"
    # The tool's abstract budget cost is not a price.
    assert "llm.cost.total" not in called
    assert {s.attributes["session.id"] for s in by_name.values()} == {"s1"}
    assert len({s.context.trace_id for s in by_name.values()}) == 1
    assert [s.name for s in by_name.values() if s.parent is None] == ["run-1"]


def test_children_fall_inside_their_parents(exported):
    handle, spans = exported
    ir, events = _run()
    export_run_to_phoenix(events, run_id="run-1", tracer=handle.tracer, flow=ir)

    by_id = {s.context.span_id: s for s in spans().values()}
    assert by_id
    for span in by_id.values():
        assert span.start_time <= span.end_time
        if span.parent is not None:
            parent = by_id[span.parent.span_id]
            assert parent.start_time <= span.start_time
            assert span.end_time <= parent.end_time


def test_consecutive_steps_are_siblings_joined_by_a_link(exported):
    handle, spans = exported
    ir, events = _run()
    export_run_to_phoenix(events, run_id="run-1", tracer=handle.tracer, flow=ir)

    first, second = spans()["phoenix_lookup"], spans()["phoenix_writer"]
    assert first.parent.span_id == second.parent.span_id
    assert [link.context.span_id for link in second.links] == [first.context.span_id]


def test_failed_step_marks_itself_and_the_run(exported):
    handle, spans = exported

    def fail(_value):
        raise ValueError("overloaded")

    ir, events = _run(fail)
    export_run_to_phoenix(events, run_id="run-1", tracer=handle.tracer, flow=ir)

    by_name = spans()
    assert by_name["phoenix_writer"].status.status_code is StatusCode.ERROR
    assert "overloaded" in by_name["phoenix_writer"].status.description
    assert by_name["run-1"].status.status_code is StatusCode.ERROR
    assert by_name["phoenix_lookup"].status.status_code is StatusCode.OK


def test_without_a_flow_node_ids_are_used(exported):
    handle, spans = exported
    _, events = _run()
    phoenix_export_hook(handle)(events, "run-1")

    kinds = {s.name: s.attributes["openinference.span.kind"] for s in spans().values()}
    assert kinds == {"run-1": "CHAIN", "$": "CHAIN", "$.L": "CHAIN", "$.R": "LLM"}


def test_unfinished_step_is_exported(exported):
    handle, spans = exported
    events = [ProjectionEvent("e0", EventType.PLANNED, "n", "c0", 0.0)]
    export_run_to_phoenix(events, run_id="run-1", tracer=handle.tracer)
    assert spans()["n"].attributes["julep.unfinished"] is True


def test_no_events_exports_nothing(exported):
    handle, spans = exported
    assert export_run_to_phoenix([], run_id="run-1", tracer=handle.tracer) == 0
    assert spans() == {}


def _span(cid, start, end, **attrs):
    return SpanData(
        name=cid, cid=cid, node=cid, start_ts=start, end_ts=end, status="ok",
        parents=(), attrs={f"llm.{k}": v for k, v in attrs.items()},
    )


def test_logical_steps_are_placed_around_model_calls():
    base = 1_800_000_000.0
    times = span_times([
        _span("a", 0.0, 1.0, started_at=base, ended_at=base + 2),
        _span("between", 2.0, 3.0),
        _span("b", 4.0, 5.0, started_at=base + 5, ended_at=base + 6),
        _span("after", 6.0, 7.0),
    ])
    assert times["between"] == pytest.approx((base + 2, base + 5), abs=1e-3)
    assert times["after"] == pytest.approx((base + 6, base + 6), abs=1e-3)


def test_epoch_timestamps_pass_through():
    base = 1_800_000_000.0
    assert span_times([_span("a", base, base + 3)]) == {"a": (base, base + 3)}


def test_run_without_model_calls_uses_the_current_time():
    before = time.time()
    start, end = span_times([_span("a", 0.0, 1.0)])["a"]
    assert before <= start < end < before + 60


def test_export_temporal_run_queries_the_projection(exported):
    handle, spans = exported
    ir, events = _run()

    class Client:
        def get_workflow_handle(self, _workflow_id):
            return self

        async def query(self, name):
            assert name == "projection"
            return {"events": [e.to_json() for e in events]}

    asyncio.run(export_temporal_run(handle, client=Client(), workflow_id="wf-1", flow=ir))
    assert {"wf-1", "phoenix_lookup", "phoenix_writer"} <= set(spans())


def test_config_from_env(monkeypatch):
    for name in ("PHOENIX_COLLECTOR_ENDPOINT", "PHOENIX_API_KEY", "PHOENIX_PROJECT_NAME"):
        monkeypatch.delenv(name, raising=False)
    config = PhoenixConfig.from_env()
    assert config.traces_url() == "http://localhost:6006/v1/traces"
    assert config.headers() == {}
    assert config.project_name == "default"

    monkeypatch.setenv("PHOENIX_COLLECTOR_ENDPOINT", "https://phoenix.example/v1/traces")
    monkeypatch.setenv("PHOENIX_API_KEY", "k")
    monkeypatch.setenv("PHOENIX_PROJECT_NAME", "support")
    config = PhoenixConfig.from_env()
    assert config.traces_url() == "https://phoenix.example/v1/traces"
    assert config.headers() == {"authorization": "Bearer k"}
    assert config.project_name == "support"
