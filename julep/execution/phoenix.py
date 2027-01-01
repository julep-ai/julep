"""Arize Phoenix export of a run's projection (OTLP/HTTP, OpenInference conventions).

Phoenix nests spans by parent and reads OpenInference attributes, so the generic
exporter (execution/otel.py) reaches it without model, token, or span-kind data.
This module maps the projection onto those attributes, nests each step under the one
that contains it, and links it to the steps that caused it. The OpenTelemetry SDK and
OTLP exporter are optional; imports are guarded.

The projection does not carry prompts or replies, so none are exported.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
import time
from typing import Any

try:
    from opentelemetry.trace import Link, Status, StatusCode, set_span_in_context

    HAVE_OTEL = True
except ModuleNotFoundError:
    HAVE_OTEL = False

try:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    HAVE_OTLP = True
except ModuleNotFoundError:
    HAVE_OTLP = False

from ..ir import CallStep, Node, Op, SubStep, ThinkStep, toolref_key
from ..projection import ProjectionEvent, SpanData, to_otel_spans
from .otel import _json, _ns

# The default emitter stamps events with a logical counter (0, 1, 2, ...); a custom
# clock may use epoch seconds. Anything below this is a counter.
_EPOCH_FLOOR = 1e9


def _step_label(node: Node | None) -> tuple[str | None, str]:
    """Readable name and OpenInference span kind for a flow node."""
    if node is None:
        return None, "CHAIN"
    if isinstance(node.step, CallStep):
        return toolref_key(node.step.tool), "TOOL"
    if isinstance(node.step, ThinkStep):
        return node.step.reasoner, "LLM"
    if isinstance(node.step, SubStep):
        return node.step.ref, "CHAIN"
    if node.op == Op.APP:
        return node.controller, "AGENT"
    return node.pure or node.op.value, "CHAIN"


def span_attributes(
    span: SpanData, *, session_id: str, node: Node | None = None
) -> dict[str, Any]:
    """OpenInference attributes for one projected span."""
    _, kind = _step_label(node)
    model = span.attrs.get("llm.model")
    usage = span.attrs.get("llm.usage")
    if model is not None or usage is not None:
        kind = "LLM"
    out: dict[str, Any] = {
        "openinference.span.kind": kind,
        "session.id": session_id,
        "julep.cid": span.cid,
        "julep.node": span.node,
    }
    if kind == "TOOL" and node is not None and isinstance(node.step, CallStep):
        out["tool.name"] = toolref_key(node.step.tool)

    usage = usage if isinstance(usage, dict) else {}
    cache = span.attrs.get("llm.cache")
    cache = cache if isinstance(cache, dict) else {}
    optional = {
        "llm.model_name": model,
        "llm.provider": span.attrs.get("llm.provider"),
        "llm.token_count.prompt": usage.get("input"),
        "llm.token_count.completion": usage.get("output"),
        "llm.token_count.total": usage.get("total"),
        "llm.token_count.prompt_details.cache_read": cache.get("read"),
        "llm.token_count.prompt_details.cache_write": cache.get("creation"),
        # span.cost may be an abstract budget unit; llm.cost is always a price.
        "llm.cost.total": span.attrs.get("llm.cost"),
    }
    out.update({key: value for key, value in optional.items() if value is not None})
    if span.attrs.get("llm.attempts"):
        out["julep.llm.attempts"] = _json(span.attrs["llm.attempts"])
    return out


def span_times(spans: Sequence[SpanData]) -> dict[str, tuple[float, float]]:
    """Epoch start and end seconds for each span, keyed by cid.

    Epoch timestamps pass through. For logical ones, only model calls know the real
    time, so every other span is placed around them: order and nesting are right, but
    its duration is an estimate. Unfinished spans end with the run.
    """
    ticks = [t for s in spans for t in (s.start_ts, s.end_ts) if t is not None]
    last = max(ticks, default=0.0)
    logical = last < _EPOCH_FLOOR
    anchors: list[tuple[float, float]] = []
    for s in spans:
        for tick, key in ((s.start_ts, "llm.started_at"), (s.end_ts, "llm.ended_at")):
            if tick is not None and s.attrs.get(key) is not None:
                anchors.append((tick, s.attrs[key]))
    if logical and not anchors:
        anchors = [(0.0, time.time())]
    known = [at for _, at in anchors]

    out: dict[str, tuple[float, float]] = {}
    for s in spans:
        end_tick = last if s.end_ts is None else s.end_ts
        start, end = s.start_ts, end_tick
        if logical:
            start = min((at for tick, at in anchors if tick >= start), default=max(known))
            end = max((at for tick, at in anchors if tick <= end), default=min(known))
            # Between two model calls the bounds cross; the step ran in that gap.
            start, end = min(start, end), max(start, end)
        start = s.attrs.get("llm.started_at", start)
        end = s.attrs.get("llm.ended_at", end)
        if logical:
            # A microsecond per tick keeps steps with equal times in order.
            start, end = start + s.start_ts * 1e-6, end + end_tick * 1e-6
        out[s.cid] = (start, max(start, end))
    return out


def _enclosing(span: SpanData, by_cid: Mapping[str, SpanData]) -> str | None:
    """The cid of the nearest cause that was still running when ``span`` ended.

    A step's cause is often the step before it, which has already finished, so the
    causes are followed back until one contains the span.
    """
    queue, seen = list(span.parents), {span.cid}
    while queue:
        cid = queue.pop(0)
        cause = by_cid.get(cid)
        if cause is None or cid in seen:
            continue
        seen.add(cid)
        if cause.end_ts is None or (span.end_ts is not None and cause.end_ts >= span.end_ts):
            return cid
        queue.extend(cause.parents)
    return None


def export_run_to_phoenix(
    events: Sequence[ProjectionEvent],
    *,
    run_id: str,
    tracer: Any,
    flow: Node | None = None,
    trace_name: str | None = None,
    session_id: str | None = None,
) -> int:
    """Export one run as a trace and return the number of spans emitted.

    Requires ``opentelemetry``; raises :class:`RuntimeError` if it is not installed.

    Pass ``flow`` (for example ``deployment.flow``) to name spans after their tool or
    reasoner and to mark tool calls; events alone only carry node ids.
    """
    if not HAVE_OTEL:
        raise RuntimeError("export_run_to_phoenix requires julep[phoenix]")
    spans = sorted(to_otel_spans(list(events)), key=lambda s: s.start_ts)
    if not spans:
        return 0
    steps = {node.id: node for node in flow.walk()} if flow is not None else {}
    times = span_times(spans)
    session = session_id or run_id
    by_cid = {s.cid: s for s in spans}
    emitted: dict[str, Any] = {}

    root = tracer.start_span(
        trace_name or run_id, start_time=_ns(min(start for start, _ in times.values()))
    )
    root.set_attribute("openinference.span.kind", "CHAIN")
    root.set_attribute("session.id", session)
    root.set_attribute("julep.run_id", run_id)

    for data in spans:
        node = steps.get(data.node)
        label, _ = _step_label(node)
        start, end = times[data.cid]
        parent = _enclosing(data, by_cid)
        span = tracer.start_span(
            label or data.name,
            start_time=_ns(start),
            context=set_span_in_context(emitted.get(parent, root) if parent else root),
            links=[
                Link(emitted[cause].get_span_context())
                for cause in data.parents
                if cause != parent and cause in emitted
            ],
        )
        for key, value in span_attributes(data, session_id=session, node=node).items():
            span.set_attribute(key, value)
        _set_status(span, data)
        emitted[data.cid] = span
        span.end(end_time=_ns(end))

    _set_status(root, next((s for s in spans if s.status == "error"), spans[0]))
    root.end(end_time=_ns(max(end for _, end in times.values())))
    return len(spans) + 1


def _set_status(span: Any, data: SpanData) -> None:
    if data.status == "unfinished":
        span.set_attribute("julep.unfinished", True)
    elif data.status == "error":
        span.set_status(Status(StatusCode.ERROR, data.error or "error"))
    else:
        span.set_status(Status(StatusCode.OK))


async def export_temporal_run(
    handle: PhoenixExporterHandle,
    *,
    client: Any,
    workflow_id: str,
    run_id: str | None = None,
    flow: Node | None = None,
    trace_name: str | None = None,
    session_id: str | None = None,
) -> int:
    """Query a Temporal workflow's projection and export it."""
    raw: Any = await client.get_workflow_handle(workflow_id).query("projection")
    raw_events = raw.get("events", []) if isinstance(raw, Mapping) else raw
    count = export_run_to_phoenix(
        [ProjectionEvent.from_json(event) for event in raw_events],
        run_id=run_id or workflow_id,
        tracer=handle.tracer,
        flow=flow,
        trace_name=trace_name or workflow_id,
        session_id=session_id or workflow_id,
    )
    handle.flush()
    return count


@dataclass(frozen=True)
class PhoenixConfig:
    endpoint: str = "http://localhost:6006"
    api_key: str | None = None
    project_name: str = "default"

    @staticmethod
    def from_env() -> PhoenixConfig:
        """Read the variables Phoenix's own client uses."""
        return PhoenixConfig(
            endpoint=os.environ.get("PHOENIX_COLLECTOR_ENDPOINT") or PhoenixConfig.endpoint,
            api_key=os.environ.get("PHOENIX_API_KEY") or None,
            project_name=os.environ.get("PHOENIX_PROJECT_NAME") or PhoenixConfig.project_name,
        )

    def traces_url(self) -> str:
        base = self.endpoint.rstrip("/")
        return base if base.endswith("/v1/traces") else base + "/v1/traces"

    def headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.api_key}"} if self.api_key else {}


@dataclass
class PhoenixExporterHandle:
    tracer: Any
    _provider: Any

    def flush(self) -> None:
        self._provider.force_flush()

    def shutdown(self) -> None:
        self._provider.shutdown()


def phoenix_export_hook(
    handle: PhoenixExporterHandle, *, flow: Node | None = None
) -> Callable[[Sequence[ProjectionEvent], str], None]:
    """A callback that exports and flushes one run."""

    def _hook(events: Sequence[ProjectionEvent], run_id: str) -> None:
        export_run_to_phoenix(events, run_id=run_id, tracer=handle.tracer, flow=flow)
        handle.flush()

    return _hook


def configure_phoenix(config: PhoenixConfig | None = None) -> PhoenixExporterHandle:
    """Build an exporter from ``config`` or the ``PHOENIX_*`` environment."""
    if not HAVE_OTLP:
        raise RuntimeError("configure_phoenix requires julep[phoenix]")
    cfg = config or PhoenixConfig.from_env()
    provider = TracerProvider(
        resource=Resource.create({"openinference.project.name": cfg.project_name})
    )
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=cfg.traces_url(), headers=cfg.headers()))
    )
    return PhoenixExporterHandle(tracer=provider.get_tracer("julep"), _provider=provider)
