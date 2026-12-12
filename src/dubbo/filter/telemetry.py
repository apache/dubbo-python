# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements. See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership. The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied. See the License for the
# specific language governing permissions and limitations
# under the License.

"""Application-local RPC observations. No exporter runs in the caller's task."""

import logging
import math
import random
import re
import secrets
import time
import typing
from collections import deque
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import anyio
import attrs
from anyio.streams.memory import MemoryObjectSendStream
from multidict import MultiDict

from dubbo.config import MetricsConfig, TracingConfig
from dubbo.exceptions import RpcError, Status
from dubbo.extension import ApplicationScope, extension_point, extensions
from dubbo.rpc.context import attachments_to_send, outgoing
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.url import APPLICATION_SCOPE, URL
from dubbo.utils import create_background_task_group

from .base import Filter

__all__ = [
    "Metric",
    "MetricExporter",
    "Span",
    "SpanExporter",
    "Telemetry",
    "center_failure",
    "observe",
    "queue_rejected",
]

_logger = logging.getLogger(__name__)
_PARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
_Key = tuple[str, str, str, str]


@attrs.frozen
class Metric:
    """Cumulative counter and latency histogram, with optional recent calls per second."""

    stage: str
    interface: str
    method: str
    status: str
    count: int
    seconds: float
    buckets: tuple[tuple[float, int], ...]
    qps: float | None = None
    percentiles: tuple[tuple[float, float], ...] = ()


@extension_point("apache_dubbo.metric_exporter")
class MetricExporter(typing.Protocol):
    """Receive snapshots from one application in a background task."""

    async def export(self, application: str, metrics: tuple[Metric, ...]) -> None:
        """Deliver cumulative metrics. Implementations must allow cancellation."""
        ...


@attrs.frozen
class Span:
    """One completed logical call, provider attempt or served call."""

    application: str
    stage: str
    interface: str
    method: str
    status: str
    trace_id: str
    span_id: str
    parent_id: str | None
    start_ns: int
    duration_ns: int


@extension_point("apache_dubbo.span_exporter")
class SpanExporter(typing.Protocol):
    """A non-blocking destination for spans, registered as apache_dubbo.span_exporter."""

    async def export(self, span: Span) -> None:
        """Deliver one span. Implementations must allow cancellation."""
        ...


@attrs.define
class _Count:
    buckets: list[int]
    count: int = 0
    elapsed: int = 0
    recent: deque[tuple[int, int]] = attrs.field(factory=deque)

    def advance(self, now: int, limit: int) -> None:
        while self.recent and self.recent[0][0] <= now - limit:
            self.recent.popleft()


class Telemetry:
    """One application's counters and bounded trace history, owned by its event loop."""

    def __init__(self, application: str, metrics: MetricsConfig, tracing: TracingConfig) -> None:
        self.application = application
        self.metrics = metrics
        self.tracing = tracing
        self.spans: deque[Span] = deque(maxlen=tracing.capacity)
        self._counts: dict[_Key, _Count] = {}
        self._queue: MemoryObjectSendStream[Span] | None = None
        self.dropped = 0
        self._pending = 0

    @asynccontextmanager
    async def open(self, scope: ApplicationScope) -> AsyncGenerator[None]:
        """Install before referral and drain exports after the last service closes."""
        enabled = self.tracing.enabled
        if enabled or self.metrics.enabled:
            scope.state[Telemetry] = self
        if self.metrics.enabled and self.metrics.exporter:
            exporter = extensions.get(MetricExporter, self.metrics.exporter)()
            async with create_background_task_group() as tasks:
                tasks.start_soon(self._export_metrics, exporter)
                try:
                    async with self._export_spans():
                        yield
                finally:
                    tasks.cancel_scope.cancel()
        else:
            async with self._export_spans():
                yield

    async def _export_metrics(self, exporter: MetricExporter) -> None:
        while True:
            await anyio.sleep(self.metrics.export_interval)
            try:
                with anyio.fail_after(self.metrics.export_timeout):
                    await exporter.export(self.application, self.snapshot())
            except Exception as error:
                _logger.warning("Cannot export metrics (%s)", type(error).__name__)

    @asynccontextmanager
    async def _export_spans(self) -> AsyncGenerator[None]:
        if not self.tracing.enabled or not self.tracing.exporter:
            yield
            return
        exporter = extensions.get(SpanExporter, self.tracing.exporter)()
        send, receive = anyio.create_memory_object_stream[Span](self.tracing.capacity)

        drained = anyio.Event()

        async def deliver() -> None:
            async with receive:
                async for span in receive:
                    try:
                        with anyio.fail_after(self.tracing.export_timeout):
                            await exporter.export(span)
                    except Exception as error:
                        self.dropped += 1
                        _logger.warning("Cannot export span (%s)", type(error).__name__)
                    self._pending -= 1
            drained.set()

        async with create_background_task_group() as tasks:
            tasks.start_soon(deliver)
            self._queue = send
            try:
                yield
            finally:
                self._queue = None
                send.close()
                with anyio.move_on_after(self.tracing.export_timeout):
                    await drained.wait()
                if not drained.is_set():
                    self.dropped += self._pending
                    tasks.cancel_scope.cancel()

    def record(self, span: Span) -> None:
        self.spans.append(span)
        if self._queue is not None:
            try:
                self._queue.send_nowait(span)
                self._pending += 1
            except (anyio.WouldBlock, anyio.BrokenResourceError, anyio.ClosedResourceError):
                self.dropped += 1

    def count(self, stage: str, interface: str, method: str, status: str, ns: int) -> None:
        level = self.metrics.rpc_level
        key = (stage, "" if level == "application" else interface, method if level == "method" else "", status)
        entry = self._counts.get(key)
        if entry is None:
            entry = self._counts[key] = _Count([0] * len(self.metrics.buckets_ms))
        entry.count += 1
        entry.elapsed += ns
        window = self.metrics.window_seconds
        if window and stage in ("client", "attempt", "server"):
            now = int(time.monotonic() * self.metrics.bucket_count / window)
            entry.advance(now, self.metrics.bucket_count)
            count = entry.recent.pop()[1] if entry.recent and entry.recent[-1][0] == now else 0
            entry.recent.append((now, count + 1))
        for index, bound in enumerate(self.metrics.buckets_ms):
            if ns <= bound * 1_000_000:
                entry.buckets[index] += 1

    def _rate(self, stage: str, item: _Count) -> float | None:
        window = self.metrics.window_seconds
        if not window or stage not in ("client", "attempt", "server"):
            return None
        item.advance(int(time.monotonic() * self.metrics.bucket_count / window), self.metrics.bucket_count)
        return sum(count for _, count in item.recent) / window

    def _percentiles(self, stage: str, item: _Count) -> tuple[tuple[float, float], ...]:
        if stage not in ("client", "attempt", "server") or not self.metrics.percentiles:
            return ()
        values = []
        for p in self.metrics.percentiles:
            rank = math.ceil(p * item.count)
            upper = next(
                (
                    bound / 1000
                    for bound, count in zip(self.metrics.buckets_ms, item.buckets, strict=True)
                    if count >= rank
                ),
                math.inf,
            )
            values.append((p, upper))
        return tuple(values)

    def snapshot(self) -> tuple[Metric, ...]:
        """Read counters without giving out mutable state."""
        return tuple(
            Metric(
                *key,
                item.count,
                item.elapsed / 1e9,
                tuple((ms / 1000, count) for ms, count in zip(self.metrics.buckets_ms, item.buckets, strict=True)),
                self._rate(key[0], item),
                self._percentiles(key[0], item),
            )
            for key, item in sorted(self._counts.items())
        )

    def prometheus(self) -> str:
        """Expose a scrape in Prometheus text format without opening a management port."""
        lines = ["# TYPE dubbo_rpc_duration_seconds histogram", "# TYPE dubbo_center_errors_total counter"]
        if self.metrics.enable_threadpool:
            lines.append("# TYPE dubbo_queue_rejections_total counter")
        if self.metrics.percentiles:
            lines.append("# TYPE dubbo_rpc_percentile_upper_seconds gauge")
        if self.metrics.window_seconds:
            lines.append("# TYPE dubbo_rpc_calls_per_second gauge")
        for item in self.snapshot():
            labels = f'application="{_escape(self.application)}",stage="{item.stage}"'
            if item.stage in ("registry", "metadata"):
                lines.append(f"dubbo_center_errors_total{{{labels}}} {item.count}")
                continue
            labels += f',interface="{_escape(item.interface)}",method="{_escape(item.method)}",status="{item.status}"'
            if item.stage in ("client_queue", "server_queue"):
                lines.append(f"dubbo_queue_rejections_total{{{labels}}} {item.count}")
                continue
            if item.qps is not None:
                lines.append(f"dubbo_rpc_calls_per_second{{{labels}}} {item.qps}")
            for percentile, bound in item.percentiles:
                value = "+Inf" if math.isinf(bound) else str(bound)
                lines.append(f'dubbo_rpc_percentile_upper_seconds{{{labels},quantile="{percentile}"}} {value}')
            for seconds, count in item.buckets:
                lines.append(f'dubbo_rpc_duration_seconds_bucket{{{labels},le="{seconds}"}} {count}')
            lines.append(f'dubbo_rpc_duration_seconds_bucket{{{labels},le="+Inf"}} {item.count}')
            lines.append(f"dubbo_rpc_duration_seconds_count{{{labels}}} {item.count}")
            lines.append(f"dubbo_rpc_duration_seconds_sum{{{labels}}} {item.seconds}")
        return "\n".join(lines) + "\n"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _telemetry(url: URL) -> Telemetry | None:
    scope = url.attributes.get(APPLICATION_SCOPE)
    return scope.state.get(Telemetry) if isinstance(scope, ApplicationScope) else None


def center_failure(url: URL, *, metadata: bool) -> None:
    """Count an unavailable center by role, without host, credentials or revision."""
    state = _telemetry(url)
    if state is None or not state.metrics.enabled:
        return
    if state.metrics.enable_metadata if metadata else state.metrics.enable_registry:
        state.count("metadata" if metadata else "registry", "", "", "UNAVAILABLE", 0)


def queue_rejected(url: URL, invocation: Invocation, *, consumer: bool) -> None:
    """Count a capacity rejection independently of RPC latency collection."""
    state = _telemetry(url)
    if state is not None and state.metrics.enabled and state.metrics.enable_threadpool:
        stage = "client_queue" if consumer else "server_queue"
        method = "$invoke" if invocation.generic else invocation.method
        state.count(stage, invocation.interface, method, "RESOURCE_EXHAUSTED", 0)


def observe(filters: list[Filter], url: URL, stage: str) -> list[Filter]:
    """Prepend the observer only when this application has enabled it."""
    state = _telemetry(url)
    if state is not None and (state.tracing.enabled or state.metrics.enable_rpc):
        filters.insert(0, _Observer(state, stage))
    return filters


class _Observer:
    def __init__(self, state: Telemetry, stage: str) -> None:
        self._state = state
        self._stage = stage

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        state, stage = self._state, self._stage
        status = Status.UNKNOWN
        sampled = False
        start = time.perf_counter_ns()
        try:
            if state.tracing.enabled:
                wall = time.time_ns()
                trace_id, parent_id, sampled = _parent(invocation, state.tracing.sampling_probability)
                span_id = secrets.token_hex(8)
                fields = attachments_to_send() if stage == "server" else MultiDict(invocation.attachments)
                _propagate(fields, state.tracing, f"00-{trace_id}-{span_id}-0{int(sampled)}")
                if stage == "server":
                    with outgoing(fields, inherit=False):
                        result = await call_next(invocation)
                else:
                    result = await call_next(attrs.evolve(invocation, attachments=fields))
            else:
                result = await call_next(invocation)
            error = result.error
            status = Status.OK if error is None else error.status if isinstance(error, RpcError) else Status.UNKNOWN
            return result
        except anyio.get_cancelled_exc_class():
            status = Status.CANCELLED
            raise
        finally:
            elapsed = time.perf_counter_ns() - start
            # Untrusted generic callers choose the method string.
            method = "$invoke" if invocation.generic else invocation.method
            if state.metrics.enabled and state.metrics.enable_rpc:
                state.count(stage, invocation.interface, method, status.name, elapsed)
            if sampled:
                state.record(
                    Span(
                        state.application,
                        stage,
                        invocation.interface,
                        method,
                        status.name,
                        trace_id,
                        span_id,
                        parent_id,
                        wall,
                        elapsed,
                    )
                )


def _parent(invocation: Invocation, probability: float) -> tuple[str, str | None, bool]:
    value = invocation.attachments.get("traceparent")
    if isinstance(value, str) and (match := _PARENT.fullmatch(value)):
        trace, parent, flags = match.groups()
        if int(trace, 16) and int(parent, 16):
            return trace, parent, bool(int(flags, 16) & 1)
    return secrets.token_hex(16), None, random.random() < probability


def _propagate(fields: MultiDict[str | bytes], tracing: TracingConfig, parent: str) -> None:
    fields["traceparent"] = parent
    if "baggage" in fields:
        items = [
            entry.strip()
            for value in fields.popall("baggage")
            if isinstance(value, str) and len(value) <= 8192
            for entry in value.split(",")
            if "=" in entry and entry.partition("=")[0].strip() in tracing.baggage_fields
        ]
        baggage = ",".join(items)
        if 0 < len(baggage) <= 8192:
            fields["baggage"] = baggage
