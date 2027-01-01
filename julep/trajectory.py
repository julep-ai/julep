"""The trajectory plane (cross-run causal history, training-data plane).

The projection plane in :mod:`julep.projection` is the per-run
blueprint and observability view: a pomset of planned/did/failed activations
that explains how one workflow segment walked the IR.

::

    projection plane                         trajectory plane
    ----------------                         ----------------
    one run / segment                        root run + child runs
    IR activation pomset                     stitched causal history
    observability + debugging               exportable training examples
    values are refs into a store             values are refs into BlobStore

Trajectory capture is intentionally best-effort and belongs only in the
effect/sink layer. It must never be part of ``interpret()`` or workflow
``run()`` logic: replay determinism depends on workflow code deriving the same
decisions without consulting an observational sink. Large values are persisted
through the existing ``putBlob`` path (canonical JSON in
:mod:`julep.execution.effects`) keyed by ``tenant == root_run_id``;
this module records only those content-addressed refs and does not invent a
second addressing scheme.

``root_run_id`` is the root ``session_id``. ``segment_seq`` carries across
``continue_as_new`` and DBOS segments in the same spirit as principal and
``call_counts``: it is run context threaded forward, not sink state queried
back into deterministic execution.

The store is pluggable. :class:`InMemoryTrajectoryStore` backs tests and local
inspection, while :class:`PostgresTrajectoryStore` is the dependency-free
production seam. The host applies the SQL in
:mod:`julep.execution.trajectory_sql`; this module stays pure
Python and importable without a database driver.

Production value-level redaction for mem-mcp (hash-pointer style, covering
memory text, checkin, and brief content) lives in the mem-mcp repo and is
injected through ``WorkerContext(redactor=...)`` or
``TrajectoryRecorder(redactor=...)``. The framework default
``redact_secret_shaped`` is a secret-key floor, not a PII close.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, TypeVar, cast

from .validate import SECRET_KEY_RE

logger = logging.getLogger("julep.trajectory")

_BEST_EFFORT_FAILURES = 0
T = TypeVar("T")
Redactor = Callable[[Any], Any]

REDACTED_PLACEHOLDER = "[REDACTED]"

# validate.SECRET_KEY_RE governs ARR static-arg-key validation; do NOT mutate it.
# For trajectory redaction we build a SUPERSET that also catches auth headers.
# `authorization|bearer` are added; bare `key` is deliberately NOT matched
# (cache_key / primary_key false positives). Substring `.search()` semantics
# (same as validate.py) means e.g. "tokens"/"tokenRef" also match -- an accepted
# secrets-floor false positive.
SECRET_REDACT_KEY_RE = re.compile(
    SECRET_KEY_RE.pattern + r"|authorization|bearer",
    re.IGNORECASE,
)

# Sentinel: the redactor raised, so the value must be dropped (never written raw).
_REDACTION_DROP: Any = object()


@dataclass(frozen=True)
class RedactionConfig:
    key_patterns: tuple[str, ...] = ()
    path_patterns: tuple[str, ...] = ()
    disable_default: bool = False

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "RedactionConfig":
        allowed = {"key_patterns", "path_patterns", "disable_default"}
        unknown = set(data) - allowed
        if unknown:
            names = ", ".join(sorted(repr(key) for key in unknown))
            raise ValueError(f"unknown redaction config keys: {names}")

        def _patterns(name: str) -> tuple[str, ...]:
            value = data.get(name, ())
            if not isinstance(value, (list, tuple)) or not all(
                isinstance(pattern, str) for pattern in value
            ):
                raise ValueError(f"redaction {name} must be a list or tuple of strings")
            return tuple(value)

        key_patterns = _patterns("key_patterns")
        for pattern in key_patterns:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(
                    f"invalid redaction key_patterns regex {pattern!r}: {exc}"
                ) from exc

        path_patterns = _patterns("path_patterns")
        for pattern in path_patterns:
            if not pattern or any(not segment for segment in pattern.split(".")):
                raise ValueError(
                    "redaction path_patterns entries must be non-empty "
                    "dot-separated segments"
                )

        disable_default = data.get("disable_default", False)
        if not isinstance(disable_default, bool):
            raise ValueError("redaction disable_default must be a boolean")

        return cls(
            key_patterns=key_patterns,
            path_patterns=path_patterns,
            disable_default=disable_default,
        )

    @classmethod
    def from_json(cls, text: str) -> "RedactionConfig":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid redaction JSON: {exc.msg}") from exc
        if not isinstance(data, dict):
            raise ValueError("redaction JSON must be an object")
        return cls.from_mapping(data)


def build_redactor(config: RedactionConfig) -> Redactor:
    """Build a recursive config-based redactor.

    The default secret-key floor is part of the same walk unless explicitly
    disabled. The capture seam remains responsible for fail-closed handling.
    """
    custom_key_patterns = tuple(re.compile(pattern) for pattern in config.key_patterns)
    key_patterns = (
        custom_key_patterns
        if config.disable_default
        else (SECRET_REDACT_KEY_RE, *custom_key_patterns)
    )
    path_patterns = tuple(
        tuple(pattern.split(".")) for pattern in config.path_patterns
    )

    def _path_matches(path: tuple[Any, ...]) -> bool:
        return any(
            len(path) == len(pattern)
            and all(
                expected == "*" or actual == expected
                for actual, expected in zip(path, pattern, strict=True)
            )
            for pattern in path_patterns
        )

    def _walk(value: Any, path: tuple[Any, ...]) -> Any:
        if _path_matches(path):
            return REDACTED_PLACEHOLDER
        if isinstance(value, dict):
            out: dict[Any, Any] = {}
            for key, child in value.items():
                if isinstance(key, str) and any(
                    pattern.search(key) for pattern in key_patterns
                ):
                    out[key] = REDACTED_PLACEHOLDER
                else:
                    out[key] = _walk(child, (*path, key))
            return out
        if isinstance(value, (list, tuple)):
            return [_walk(child, (*path, "*")) for child in value]
        return value

    def redact(value: Any) -> Any:
        return _walk(value, ())

    return redact


def trajectory_best_effort_failures() -> int:
    return _BEST_EFFORT_FAILURES


def _best_effort(fn: Callable[[], T]) -> Optional[T]:
    global _BEST_EFFORT_FAILURES
    try:
        return fn()
    except Exception:
        _BEST_EFFORT_FAILURES += 1
        logger.warning("trajectory best-effort operation failed", exc_info=True)
        return None


def redact_secret_shaped(value: Any) -> Any:
    """Default redactor for secret-shaped dict keys.

    Recursively replaces any secret-shaped dict-key's value with
    ``[REDACTED]``. Returns a fresh structure and never mutates input.

    Non-secret payloads round-trip byte-identically under
    ``json.dumps(..., sort_keys=True)``. This is a secrets floor (key-name only);
    it cannot catch PII inside free-text values -- inject a value-level redactor
    for that.
    """
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, child in value.items():
            if isinstance(key, str) and SECRET_REDACT_KEY_RE.search(key):
                out[key] = REDACTED_PLACEHOLDER
            else:
                out[key] = redact_secret_shaped(child)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_secret_shaped(child) for child in value]
    return value


def redact_for_capture(redactor: Redactor, value: Any) -> Any:
    """Fail-closed redaction applier for the capture seam.

    Returns the redacted value, or ``_REDACTION_DROP`` when the redactor raised.
    The caller must then persist nothing for this value: a broken redactor must
    never fall back to writing raw. Increments the shared best-effort failure
    counter and logs.
    """
    global _BEST_EFFORT_FAILURES
    try:
        return redactor(value)
    except Exception:
        _BEST_EFFORT_FAILURES += 1
        logger.warning(
            "trajectory redactor raised; dropping value (fail-closed)", exc_info=True
        )
        return _REDACTION_DROP


@dataclass(frozen=True)
class TrajectoryRun:
    run_id: str
    root_run_id: str
    parent_run_id: Optional[str] = None
    backend: str = "memory"
    session_id: str = ""
    segment_seq: int = 0
    controller: Optional[str] = None
    flow_ref: Optional[str] = None
    status: str = "running"
    policy: Optional[dict[str, Any]] = None
    started_ts: float = 0.0
    finished_ts: Optional[float] = None
    logical_seq: int = 0

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "runId": self.run_id,
            "rootRunId": self.root_run_id,
            "backend": self.backend,
            "sessionId": self.session_id,
            "segmentSeq": self.segment_seq,
            "status": self.status,
            "startedTs": self.started_ts,
            "logicalSeq": self.logical_seq,
        }
        for key, value in (
            ("parentRunId", self.parent_run_id),
            ("controller", self.controller),
            ("flowRef", self.flow_ref),
            ("policy", self.policy),
            ("finishedTs", self.finished_ts),
        ):
            if value is not None:
                out[key] = value
        return out

    @staticmethod
    def from_json(d: dict[str, Any]) -> "TrajectoryRun":
        return TrajectoryRun(
            run_id=d["runId"] if "runId" in d else d["run_id"],
            root_run_id=d["rootRunId"] if "rootRunId" in d else d["root_run_id"],
            parent_run_id=d.get("parentRunId", d.get("parent_run_id")),
            backend=d.get("backend", "memory"),
            session_id=d.get("sessionId", d.get("session_id", "")),
            segment_seq=int(d.get("segmentSeq", d.get("segment_seq", 0))),
            controller=d.get("controller"),
            flow_ref=d.get("flowRef", d.get("flow_ref")),
            status=d.get("status", "running"),
            policy=d.get("policy"),
            started_ts=float(d.get("startedTs", d.get("started_ts", 0.0))),
            finished_ts=d.get("finishedTs", d.get("finished_ts")),
            logical_seq=int(d.get("logicalSeq", d.get("logical_seq", 0))),
        )


@dataclass(frozen=True)
class TrajectoryStep:
    step_id: str
    run_id: str
    root_run_id: str
    cid: str
    node_id: str
    op: str
    kind: str
    causes: tuple[str, ...] = ()
    status: str = "did"
    input_ref: Optional[str] = None
    output_ref: Optional[str] = None
    error: Optional[str] = None
    cost: Optional[float] = None
    attrs: dict[str, Any] = field(default_factory=dict)
    logical_seq: int = 0

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "stepId": self.step_id,
            "runId": self.run_id,
            "rootRunId": self.root_run_id,
            "cid": self.cid,
            "nodeId": self.node_id,
            "op": self.op,
            "kind": self.kind,
            "causes": list(self.causes),
            "status": self.status,
            "attrs": self.attrs,
            "logicalSeq": self.logical_seq,
        }
        for key, value in (
            ("inputRef", self.input_ref),
            ("outputRef", self.output_ref),
            ("error", self.error),
            ("cost", self.cost),
        ):
            if value is not None:
                out[key] = value
        return out

    @staticmethod
    def from_json(d: dict[str, Any]) -> "TrajectoryStep":
        return TrajectoryStep(
            step_id=d["stepId"] if "stepId" in d else d["step_id"],
            run_id=d["runId"] if "runId" in d else d["run_id"],
            root_run_id=d["rootRunId"] if "rootRunId" in d else d["root_run_id"],
            cid=d["cid"],
            node_id=d["nodeId"] if "nodeId" in d else d["node_id"],
            op=d["op"],
            kind=d["kind"],
            causes=tuple(d.get("causes", ())),
            status=d.get("status", "did"),
            input_ref=d.get("inputRef", d.get("input_ref")),
            output_ref=d.get("outputRef", d.get("output_ref")),
            error=d.get("error"),
            cost=d.get("cost"),
            attrs=dict(d.get("attrs") or {}),
            logical_seq=int(d.get("logicalSeq", d.get("logical_seq", 0))),
        )


@dataclass(frozen=True)
class TrajectoryValue:
    ref: str
    root_run_id: str
    step_id: str
    kind: str
    size: Optional[int] = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ref": self.ref,
            "rootRunId": self.root_run_id,
            "stepId": self.step_id,
            "kind": self.kind,
        }
        if self.size is not None:
            out["size"] = self.size
        return out

    @staticmethod
    def from_json(d: dict[str, Any]) -> "TrajectoryValue":
        return TrajectoryValue(
            ref=d["ref"],
            root_run_id=d["rootRunId"] if "rootRunId" in d else d["root_run_id"],
            step_id=d["stepId"] if "stepId" in d else d["step_id"],
            kind=d["kind"],
            size=d.get("size"),
        )


def reasoner_step_attrs(reasoner: str, *, transcript: bool = False) -> dict[str, Any]:
    """Attributes that let a captured model call be traced back to its prompt.

    ``transcript`` marks a call that also sent earlier turns, which the captured
    input does not include.
    """
    attrs: dict[str, Any] = {"reasoner": reasoner}
    if transcript:
        attrs["transcript"] = True
    return attrs


class TrajectorySink(Protocol):
    def start_run(self, run: TrajectoryRun) -> None: ...
    def append_steps(self, steps: list[TrajectoryStep]) -> None: ...
    def finish_run(self, run_id: str, status: str, finished_ts: float) -> None: ...
    def record_values(self, values: list[TrajectoryValue]) -> None: ...
    def get_trajectory_run(self, run_id: str) -> Optional[TrajectoryRun]: ...
    def list_trajectory_steps(
        self, run_id: str, include_children: bool = True
    ) -> list[TrajectoryStep]: ...
    def list_trajectory_values(
        self, run_id: str, refs: Optional[list[str]] = None
    ) -> list[TrajectoryValue]: ...
    def export_trajectory_jsonl(
        self, run_id: str, format: str = "supervised_turns"
    ) -> list[str]: ...
    async def export_trajectory_jsonl_hydrated(
        self,
        run_id: str,
        blob_store: Any,
        format: str = "supervised_turns",
        *,
        redactor: Optional[Redactor] = None,
        allow_raw: bool = False,
    ) -> list[str]: ...


class ProjectionTrajectorySink:
    """Materialize structural trajectory steps from projection DID/FAILED events.

    This sink is fully best-effort because projection tee sinks propagate
    exceptions. Effect leaves are captured by the effect boundary, so ``prim``
    events are intentionally ignored here.
    """

    def __init__(
        self,
        sink: TrajectorySink,
        *,
        run_id: str,
        root_run_id: str,
        segment_seq: int,
        node_ops: dict[str, str],
        redactor: Optional[Redactor] = None,
    ) -> None:
        self._sink = sink
        self._run_id = run_id
        self._root_run_id = root_run_id
        self._segment_seq = segment_seq
        self._node_ops = node_ops
        self._redactor = redactor

    def append(self, event: Any) -> None:
        def _append() -> None:
            from .projection import EventType

            if event.type not in (EventType.DID, EventType.FAILED):
                return
            op = self._node_ops.get(event.node)
            if op is None or (op == "prim" and event.type == EventType.DID):
                return
            status = "did" if event.type == EventType.DID else "failed"
            error = event.error
            attrs = dict(event.attrs or {})
            if self._redactor is not None:
                # AIDEV-NOTE: foreground structural events share the same
                # fail-closed persistence boundary as TrajectoryRecorder blobs.
                redacted_error = redact_for_capture(self._redactor, error)
                redacted_attrs = redact_for_capture(self._redactor, attrs)
                error = redacted_error if isinstance(redacted_error, str) else None
                attrs = (
                    dict(redacted_attrs)
                    if isinstance(redacted_attrs, Mapping)
                    else {}
                )
            step = TrajectoryStep(
                step_id=f"{self._run_id}:s{self._segment_seq}:{event.cid}",
                run_id=self._run_id,
                root_run_id=self._root_run_id,
                cid=event.cid,
                node_id=event.node,
                op=op,
                kind=op,
                causes=tuple(event.causes),
                status=status,
                cost=event.cost,
                error=error,
                attrs=attrs,
            )
            _best_effort(lambda: self._sink.append_steps([step]))

        _best_effort(_append)


class InMemoryTrajectoryStore:
    def __init__(self) -> None:
        self._runs: dict[str, TrajectoryRun] = {}
        self._steps: list[TrajectoryStep] = []
        self._values: list[TrajectoryValue] = []

    def start_run(self, run: TrajectoryRun) -> None:
        self._runs[run.run_id] = run

    def append_steps(self, steps: list[TrajectoryStep]) -> None:
        self._steps.extend(steps)

    def finish_run(self, run_id: str, status: str, finished_ts: float) -> None:
        run = self._runs.get(run_id)
        if run is not None:
            self._runs[run_id] = replace(run, status=status, finished_ts=finished_ts)

    def record_values(self, values: list[TrajectoryValue]) -> None:
        self._values.extend(values)

    def get_trajectory_run(self, run_id: str) -> Optional[TrajectoryRun]:
        return self._runs.get(run_id)

    def _descendant_run_ids(self, run_id: str) -> set[str]:
        seen = {run_id}
        frontier = [run_id]
        while frontier:
            current = frontier.pop()
            for child in self._runs.values():
                if child.parent_run_id == current and child.run_id not in seen:
                    seen.add(child.run_id)
                    frontier.append(child.run_id)
        return seen

    def list_trajectory_steps(
        self, run_id: str, include_children: bool = True
    ) -> list[TrajectoryStep]:
        target_runs = self._descendant_run_ids(run_id) if include_children else {run_id}
        return sorted(
            [step for step in self._steps if step.run_id in target_runs],
            key=lambda step: step.logical_seq,
        )

    def list_trajectory_values(
        self, run_id: str, refs: Optional[list[str]] = None
    ) -> list[TrajectoryValue]:
        step_ids = {
            step.step_id for step in self.list_trajectory_steps(run_id, include_children=True)
        }
        ref_filter = set(refs) if refs is not None else None
        values = [value for value in self._values if value.step_id in step_ids]
        if ref_filter is not None:
            values = [value for value in values if value.ref in ref_filter]
        return values

    def export_trajectory_jsonl(
        self, run_id: str, format: str = "supervised_turns"
    ) -> list[str]:
        if format != "supervised_turns":
            raise ValueError(f"unsupported trajectory export format: {format!r}")
        return [
            json.dumps(self._step_surface(step), sort_keys=True)
            for step in self.list_trajectory_steps(run_id, include_children=True)
        ]

    async def export_trajectory_jsonl_hydrated(
        self,
        run_id: str,
        blob_store: Any,
        format: str = "supervised_turns",
        *,
        redactor: Optional[Redactor] = None,
        allow_raw: bool = False,
    ) -> list[str]:
        if format != "supervised_turns":
            raise ValueError(f"unsupported trajectory export format: {format!r}")
        if allow_raw:
            logger.warning(
                "export_trajectory_jsonl_hydrated allow_raw=True: exporting hydrated "
                "trajectory blobs WITHOUT redaction (run_id=%s)",
                run_id,
            )

        from julep.execution.blobstore import parse_ref

        steps = self.list_trajectory_steps(run_id, include_children=True)
        refs: set[str] = set()
        for step in steps:
            if step.input_ref is not None:
                refs.add(step.input_ref)
            if step.output_ref is not None:
                refs.add(step.output_ref)
        step_ids = {step.step_id for step in steps}
        for value in self._values:
            if value.step_id in step_ids:
                refs.add(value.ref)

        hydrated: dict[str, Any] = {}
        resolved = redactor or redact_secret_shaped
        for ref in refs:
            tenant, _ = parse_ref(ref)
            value = json.loads(await blob_store.get(tenant, ref))
            if allow_raw:
                hydrated[ref] = value
            else:
                redacted = redact_for_capture(resolved, value)
                hydrated[ref] = None if redacted is _REDACTION_DROP else redacted

        lines: list[str] = []
        for step in steps:
            surface = self._step_surface(step)
            if step.input_ref is not None:
                surface.pop("inputRef", None)
                surface["input"] = hydrated.get(step.input_ref)
            if step.output_ref is not None:
                surface.pop("outputRef", None)
                surface["output"] = hydrated.get(step.output_ref)
            lines.append(json.dumps(surface, sort_keys=True))
        return lines

    def _step_surface(self, step: TrajectoryStep) -> dict[str, Any]:
        out: dict[str, Any] = {
            "stepId": step.step_id,
            "runId": step.run_id,
            "rootRunId": step.root_run_id,
            "cid": step.cid,
            "nodeId": step.node_id,
            "op": step.op,
            "kind": step.kind,
            "causes": list(step.causes),
            "status": step.status,
            "attrs": step.attrs,
            "logicalSeq": step.logical_seq,
        }
        if step.input_ref is not None:
            out["inputRef"] = step.input_ref
        if step.output_ref is not None:
            out["outputRef"] = step.output_ref
        if step.error is not None:
            out["error"] = step.error
        if step.cost is not None:
            out["cost"] = step.cost
        return out


class PostgresTrajectoryStore:
    INSERT_RUN_SQL = (
        "INSERT INTO trajectory_runs "
        "(run_id, root_run_id, parent_run_id, backend, session_id, segment_seq, "
        "controller, flow_ref, status, policy, started_ts, finished_ts, logical_seq) "
        "VALUES (%(runId)s, %(rootRunId)s, %(parentRunId)s, %(backend)s, "
        "%(sessionId)s, %(segmentSeq)s, %(controller)s, %(flowRef)s, %(status)s, "
        "%(policy)s, %(startedTs)s, %(finishedTs)s, %(logicalSeq)s)"
    )
    INSERT_STEP_SQL = (
        "INSERT INTO trajectory_steps "
        "(step_id, run_id, root_run_id, cid, node_id, op, kind, causes, status, "
        "input_ref, output_ref, error, cost, attrs, logical_seq) "
        "VALUES (%(stepId)s, %(runId)s, %(rootRunId)s, %(cid)s, %(nodeId)s, "
        "%(op)s, %(kind)s, %(causes)s, %(status)s, %(inputRef)s, %(outputRef)s, "
        "%(error)s, %(cost)s, %(attrs)s, %(logicalSeq)s)"
    )
    INSERT_VALUE_SQL = (
        "INSERT INTO trajectory_values (ref, root_run_id, step_id, kind, size) "
        "VALUES (%(ref)s, %(rootRunId)s, %(stepId)s, %(kind)s, %(size)s)"
    )

    def __init__(
        self,
        execute: Optional[Callable[[str, dict[str, Any]], None]] = None,
        fetch: Optional[Callable[[str, dict[str, Any]], Iterable[dict[str, Any]]]] = None,
    ) -> None:
        self._execute = execute
        self._fetch = fetch
        self._buffer: list[Any] = []

    def _require_execute(self) -> None:
        if self._execute is None:
            raise RuntimeError(
                "PostgresTrajectoryStore needs an `execute` callable; inject a DB cursor from "
                "julep.execution or use InMemoryTrajectoryStore in tests"
            )

    def _require_fetch(self) -> Callable[[str, dict[str, Any]], Iterable[dict[str, Any]]]:
        if self._fetch is None:
            raise RuntimeError(
                "PostgresTrajectoryStore needs a `fetch` callable; inject a DB cursor from "
                "julep.execution or use InMemoryTrajectoryStore in tests"
            )
        return self._fetch

    def start_run(self, run: TrajectoryRun) -> None:
        self._require_execute()
        assert self._execute is not None
        row = run.to_json()
        row.setdefault("parentRunId", None)
        row.setdefault("controller", None)
        row.setdefault("flowRef", None)
        row.setdefault("policy", None)
        row.setdefault("finishedTs", None)
        self._execute(self.INSERT_RUN_SQL, row)
        self._buffer.append(run)

    def append_steps(self, steps: list[TrajectoryStep]) -> None:
        self._require_execute()
        assert self._execute is not None
        for step in steps:
            row = step.to_json()
            row.setdefault("inputRef", None)
            row.setdefault("outputRef", None)
            row.setdefault("error", None)
            row.setdefault("cost", None)
            self._execute(self.INSERT_STEP_SQL, row)
            self._buffer.append(step)

    def finish_run(self, run_id: str, status: str, finished_ts: float) -> None:
        self._require_execute()
        assert self._execute is not None
        self._execute(
            "UPDATE trajectory_runs SET status=%(status)s, finished_ts=%(finishedTs)s "
            "WHERE run_id=%(runId)s",
            {"runId": run_id, "status": status, "finishedTs": finished_ts},
        )

    def record_values(self, values: list[TrajectoryValue]) -> None:
        self._require_execute()
        assert self._execute is not None
        for value in values:
            row = value.to_json()
            row.setdefault("size", None)
            self._execute(self.INSERT_VALUE_SQL, row)
            self._buffer.append(value)

    def get_trajectory_run(self, run_id: str) -> Optional[TrajectoryRun]:
        rows = list(
            self._require_fetch()(
                "SELECT * FROM trajectory_runs WHERE run_id=%(runId)s",
                {"runId": run_id},
            )
        )
        if not rows:
            return None
        return TrajectoryRun.from_json(rows[0])

    def list_trajectory_steps(
        self, run_id: str, include_children: bool = True
    ) -> list[TrajectoryStep]:
        fetch = self._require_fetch()
        if not include_children:
            rows = fetch(
                "SELECT * FROM trajectory_steps WHERE run_id=%(runId)s ORDER BY logical_seq",
                {"runId": run_id},
            )
            return [TrajectoryStep.from_json(row) for row in rows]

        run = self.get_trajectory_run(run_id)
        if run is None:
            return []

        run_rows = fetch(
            "SELECT * FROM trajectory_runs WHERE root_run_id=%(rootRunId)s",
            {"rootRunId": run.root_run_id},
        )
        runs = [TrajectoryRun.from_json(row) for row in run_rows]
        seen = {run_id}
        frontier = [run_id]
        while frontier:
            current = frontier.pop()
            for child in runs:
                if child.parent_run_id == current and child.run_id not in seen:
                    seen.add(child.run_id)
                    frontier.append(child.run_id)

        rows = fetch(
            "SELECT * FROM trajectory_steps WHERE run_id = ANY(%(runIds)s) "
            "ORDER BY logical_seq",
            {"runIds": list(seen)},
        )
        return sorted(
            [TrajectoryStep.from_json(row) for row in rows],
            key=lambda step: step.logical_seq,
        )

    def list_trajectory_values(
        self, run_id: str, refs: Optional[list[str]] = None
    ) -> list[TrajectoryValue]:
        rows = self._require_fetch()(
            "SELECT * FROM trajectory_values WHERE root_run_id=%(runId)s",
            {"runId": run_id, "refs": refs or []},
        )
        return [TrajectoryValue.from_json(row) for row in rows]

    def export_trajectory_jsonl(
        self, run_id: str, format: str = "supervised_turns"
    ) -> list[str]:
        if format != "supervised_turns":
            raise ValueError(f"unsupported trajectory export format: {format!r}")
        return [json.dumps(step.to_json(), sort_keys=True) for step in self.list_trajectory_steps(run_id)]

    async def export_trajectory_jsonl_hydrated(
        self,
        run_id: str,
        blob_store: Any,
        format: str = "supervised_turns",
        *,
        redactor: Optional[Redactor] = None,
        allow_raw: bool = False,
    ) -> list[str]:
        store = InMemoryTrajectoryStore()
        run = self.get_trajectory_run(run_id)
        if run is not None:
            store.start_run(run)
        store.append_steps(self.list_trajectory_steps(run_id))
        store.record_values(self.list_trajectory_values(run_id))
        return await store.export_trajectory_jsonl_hydrated(
            run_id,
            blob_store,
            format,
            redactor=redactor,
            allow_raw=allow_raw,
        )

    def buffer(self) -> list[Any]:
        return list(self._buffer)


@dataclass
class TrajectoryRecorder:
    """Local trajectory capture recorder with an injectable redactor.

    Durable backends capture through
    :func:`julep.execution.effects._capture_effect`; this is the
    equivalent seam for in-process/local recording. ``redactor`` defaults to
    :func:`redact_secret_shaped`. Redaction runs before every blob ``put`` and
    fails closed: a raising redactor drops the value.
    """

    sink: TrajectorySink
    blob_store: Any = None
    redactor: Optional[Redactor] = None

    async def _put(self, tenant: str, value: Any) -> Optional[str]:
        if self.blob_store is None:
            return None
        redactor = self.redactor or redact_secret_shaped
        redacted = redact_for_capture(redactor, value)
        if redacted is _REDACTION_DROP:
            return None
        try:
            return cast(
                str,
                await self.blob_store.put(
                    tenant, json.dumps(redacted, sort_keys=True).encode()
                ),
            )
        except Exception as exc:
            def _reraise(e: BaseException = exc) -> None:
                raise e

            _best_effort(_reraise)
            return None

    async def capture(
        self,
        *,
        step_id: str,
        run_id: str,
        root_run_id: str,
        cid: str,
        node_id: str,
        op: str,
        kind: str,
        input_value: Any,
        output_value: Any,
        causes: tuple[str, ...] = (),
        attrs: Optional[dict[str, Any]] = None,
    ) -> TrajectoryStep:
        input_ref = await self._put(root_run_id, input_value)
        output_ref = await self._put(root_run_id, output_value)
        step = TrajectoryStep(
            step_id=step_id,
            run_id=run_id,
            root_run_id=root_run_id,
            cid=cid,
            node_id=node_id,
            op=op,
            kind=kind,
            causes=tuple(causes),
            status="did",
            input_ref=input_ref,
            output_ref=output_ref,
            attrs=attrs or {},
        )
        _best_effort(lambda: self.sink.append_steps([step]))
        values: list[TrajectoryValue] = []
        if input_ref is not None:
            values.append(
                TrajectoryValue(
                    ref=input_ref,
                    root_run_id=root_run_id,
                    step_id=step_id,
                    kind="input",
                )
            )
        if output_ref is not None:
            values.append(
                TrajectoryValue(
                    ref=output_ref,
                    root_run_id=root_run_id,
                    step_id=step_id,
                    kind="output",
                )
            )
        if values:
            _best_effort(lambda: self.sink.record_values(values))
        return step
