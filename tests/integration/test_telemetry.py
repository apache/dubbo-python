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

from contextlib import asynccontextmanager

import anyio
import pytest

import dubbo
from dubbo import Dubbo, Result, RpcError, Status
from dubbo.config import ApplicationConfig, MetricsConfig, ProtocolConfig, ReferenceConfig, ServiceConfig, TracingConfig
from dubbo.extension import extensions
from dubbo.filter import Filter, MetricExporter, SpanExporter

pytestmark = pytest.mark.anyio


@dubbo.service("sample.Echo")
class Echo:
    async def echo(self, message: str) -> str:
        return message


def _server(**options):
    return Dubbo(
        protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0, serialization="hessian2")},
        application=ApplicationConfig(name="server"),
        **options,
    )


async def test_one_logical_call_has_two_attempts_and_distinct_server_spans(isolated_extensions):
    class Busy:
        def __init__(self, url):
            self.initial = True

        async def invoke(self, call_next, invocation):
            if self.initial:
                self.initial = False
                return Result(error=RpcError(Status.UNAVAILABLE, "try again"))
            return await call_next(invocation)

    extensions.register(Filter, "busy", Busy)
    tracing = TracingConfig(enabled=True)
    metrics = MetricsConfig(enabled=True, buckets_ms=(1, 1000))
    server = _server(metrics=metrics, tracing=tracing)
    server.export(Echo(), config=ServiceConfig(filters=("busy",)))
    client = Dubbo(application=ApplicationConfig(name="client"), metrics=metrics, tracing=tracing)
    async with server:
        echo = client.refer(
            Echo,
            url=str(server.exported_urls[0].replace(parameters={})),
            config=ReferenceConfig(serialization="hessian2", retries=1),
        )
        async with client:
            assert await echo.echo("private") == "private"

    assert {(m.stage, m.status): m.count for m in client.metrics} == {
        ("client", "OK"): 1,
        ("attempt", "UNAVAILABLE"): 1,
        ("attempt", "OK"): 1,
    }
    assert {(m.stage, m.status): m.count for m in server.metrics} == {("server", "UNAVAILABLE"): 1, ("server", "OK"): 1}
    output = client.prometheus()
    assert 'le="+Inf"' in output
    assert 'le="0.001"' in output
    assert 'application="client"' in output
    assert "private" not in output
    assert "127.0.0.1" not in output
    first, second, root = client.spans
    assert first.trace_id == second.trace_id == root.trace_id
    assert first.parent_id == second.parent_id == root.span_id
    assert [span.parent_id for span in server.spans] == [first.span_id, second.span_id]
    assert {span.trace_id for span in server.spans} == {root.trace_id}


async def test_sampled_context_and_baggage_do_not_leak_between_concurrent_calls():
    class Inspect(Echo):
        async def echo(self, message):
            await anyio.sleep(0)
            fields = dubbo.incoming().attachments
            assert fields["baggage"] == f"tenant={message}"
            assert fields["traceparent"].split("-")[1] == message
            return message

    tracing = TracingConfig(enabled=True, sampling_probability=0, baggage_fields=("tenant",))
    server = _server(tracing=tracing)
    server.export(Inspect())
    client = Dubbo(tracing=tracing)
    async with server:
        echo = client.refer(
            Echo,
            url=str(server.exported_urls[0].replace(parameters={})),
            config=ReferenceConfig(serialization="hessian2"),
        )

        async def send(key, sampled):
            identifier = key * 32
            with dubbo.outgoing(
                {
                    "baggage": f"tenant={identifier},private=hidden",
                    "traceparent": f"00-{identifier}-1234567890abcdef-0{sampled}",
                }
            ):
                assert await echo.echo(identifier) == identifier

        async with client, anyio.create_task_group() as tasks:
            tasks.start_soon(send, "a", 1)
            tasks.start_soon(send, "b", 0)
    assert [span.trace_id for span in client.spans] == ["a" * 32] * 2
    assert [span.trace_id for span in server.spans] == ["a" * 32]
    assert client.metrics == ()
    assert client.prometheus() == ""


async def test_failed_exporter_cannot_fail_calls_and_retained_history_is_bounded(isolated_extensions):
    class Broken:
        async def export(self, span):
            raise RuntimeError("offline")

    extensions.register(SpanExporter, "broken", Broken)
    client = Dubbo(tracing=TracingConfig(enabled=True, exporter="broken", capacity=1))
    client.export(Echo(), config=ServiceConfig(scope="local"))
    service = client.refer(Echo, config=ReferenceConfig(scope="local"))
    async with client:
        assert await service.echo("hello") == "hello"
    assert len(client.spans) == 1
    assert client.dropped_spans == 3


async def test_readiness_is_cleared_before_lifespan_teardown():
    lifecycle = []

    @asynccontextmanager
    async def lifespan(app):
        lifecycle.append((app.running, app.ready))
        yield
        lifecycle.append((app.running, app.ready))

    app = Dubbo(lifespan=lifespan)
    assert not app.ready
    assert not app.running
    async with app:
        assert app.ready
        assert app.running
    assert lifecycle == [(True, False), (True, False)]
    assert not app.ready
    assert not app.running


async def test_export_timeout_also_limits_total_shutdown_time(isolated_extensions):
    class Stalled:
        async def export(self, span):
            await anyio.sleep_forever()

    extensions.register(SpanExporter, "stalled", Stalled)
    client = Dubbo(tracing=TracingConfig(enabled=True, exporter="stalled", export_timeout=0.25))
    client.export(Echo(), config=ServiceConfig(scope="local"))
    echo = client.refer(Echo, config=ReferenceConfig(scope="local"))
    async with client:
        for _ in range(8):
            await echo.echo("hi")
        start = anyio.current_time()
    assert anyio.current_time() - start == pytest.approx(0.25)
    assert client.dropped_spans == len(client.spans) == 24


async def test_rpc_rate_expires_independently_of_cumulative_counts(monkeypatch):
    now = 100

    class Clock:
        monotonic = staticmethod(lambda: now)
        perf_counter_ns = staticmethod(lambda: 42)

    monkeypatch.setattr("dubbo.filter.telemetry.time", Clock)
    client = Dubbo(metrics=MetricsConfig(enabled=True, window_seconds=10, bucket_count=5))
    client.export(Echo(), config=ServiceConfig(scope="local"))
    echo = client.refer(Echo, config=ReferenceConfig(scope="local"))
    async with client:
        await echo.echo("first")
        now += 2
        await echo.echo("second")
        assert {item.qps for item in client.metrics} == {0.2}
        now += 8
        assert {item.qps for item in client.metrics} == {0.1}
        assert "dubbo_rpc_calls_per_second{" in client.prometheus()
        now += 2
        assert {(item.count, item.qps) for item in client.metrics} == {(2, 0.0)}


async def test_metric_delivery_recovers_and_stops_with_the_application(isolated_extensions, caplog):
    calls = []
    delivered = anyio.Event()

    class Collector:
        async def export(self, application, metrics):
            calls.append((application, metrics))
            if len(calls) == 1:
                raise RuntimeError("sensitive")
            if len(calls) == 2:
                await anyio.sleep_forever()
            delivered.set()

    extensions.register(MetricExporter, "collector", Collector)
    metrics = MetricsConfig(enabled=True, exporter="collector", export_interval=1, export_timeout=0.2)
    app = Dubbo(application=ApplicationConfig(name="test"), metrics=metrics, tracing=TracingConfig(enabled=True))
    app.export(Echo(), config=ServiceConfig(scope="local"))
    echo = app.refer(Echo, config=ReferenceConfig(scope="local"))
    async with app:
        assert await echo.echo("first") == "first"
        with anyio.fail_after(4):
            await delivered.wait()
        assert await echo.echo("second") == "second"
    await anyio.sleep(3)
    assert "sensitive" not in caplog.text
    assert len(calls) == 3
    assert calls[-1][0] == "test"
    assert {row.count for row in calls[-1][1]} == {1}
    assert {row.count for row in app.metrics} == {2}
    assert len(app.spans) == 6


async def test_histogram_percentiles_are_bucket_bounds_in_seconds():
    from dubbo.filter.telemetry import Telemetry

    with pytest.raises(ValueError, match="percentiles"):
        MetricsConfig(percentiles=(0.5,))
    with pytest.raises(ValueError, match="percentiles"):
        MetricsConfig(buckets_ms=(10,), percentiles=(1.1,))
    config = MetricsConfig(enabled=True, buckets_ms=(1, 10), percentiles=(0.5, 0.95))
    state = Telemetry("sample", config, TracingConfig())
    for ms in (1, 2, 5, 11):
        state.count("server", "catalog", "read", "OK", ms * 1_000_000)
    [metric] = state.snapshot()
    assert metric.percentiles == ((0.5, 0.01), (0.95, float("inf")))
    assert 'quantile="0.95"} +Inf' in state.prometheus()
