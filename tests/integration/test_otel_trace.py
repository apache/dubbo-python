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

import typing

import pytest
from opentelemetry import propagate, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

import dubbo
from dubbo import BidiStream, ClientStream, Dubbo, ReceiveStream, RpcError, SendStream, ServerStream, Status, Stream
from dubbo.config import (
    ApplicationConfig,
    ConsumerConfig,
    ProtocolConfig,
    ProviderConfig,
    ReferenceConfig,
    ServiceConfig,
)

pytestmark = pytest.mark.anyio


@dubbo.service("com.example.Greeter")
class Greeter(typing.Protocol):
    async def greet(self, name: str) -> str: ...

    async def fail(self, name: str) -> str: ...


@dubbo.service("com.example.StreamGreeter")
class StreamGreeter(typing.Protocol):
    def watch(self, name: str) -> ServerStream[str]: ...

    def collect(self) -> ClientStream[str, str]: ...

    def chat(self) -> BidiStream[str, str]: ...


@dubbo.service("com.example.StreamGreeter")
class StreamGreeterServicer(typing.Protocol):
    async def watch(self, name: str, stream: SendStream[str]) -> None: ...

    async def collect(self, stream: ReceiveStream[str]) -> str: ...

    async def chat(self, stream: Stream[str, str]) -> None: ...


@dubbo.service("com.example.Gateway")
class Gateway(typing.Protocol):
    async def welcome(self, name: str) -> str: ...


class GreeterImpl(Greeter):
    def __init__(self, *, fail_first: int = 0, seen_traceparents: list[str] | None = None) -> None:
        self._remaining_failures = fail_first
        self._seen_traceparents = seen_traceparents

    async def greet(self, name: str) -> str:
        if self._seen_traceparents is not None:
            header = dubbo.incoming().attachments.get("traceparent")
            if isinstance(header, str):
                self._seen_traceparents.append(header)
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise RpcError(Status.UNAVAILABLE, "overloaded")
        return f"Hello, {name}!"

    async def fail(self, name: str) -> str:
        raise RpcError(Status.NOT_FOUND, f"unknown {name}")


class StreamGreeterImpl(StreamGreeterServicer):
    async def watch(self, name: str, stream: SendStream[str]) -> None:
        await stream.send(f"hi {name}")
        await stream.send(f"bye {name}")

    async def collect(self, stream: ReceiveStream[str]) -> str:
        names = [name async for name in stream]
        return ", ".join(names)

    async def chat(self, stream: Stream[str, str]) -> None:
        async for name in stream:
            await stream.send(f"echo {name}")


class GatewayImpl(Gateway):
    def __init__(self, greeter: Greeter) -> None:
        self._greeter = greeter

    async def welcome(self, name: str) -> str:
        return await self._greeter.greet(name)


@pytest.fixture
def otel_exporter(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(propagate, "get_global_textmap", TraceContextTextMapPropagator)
    return exporter


@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
async def test_otel_trace_propagates_across_protocol_calls(protocol: str, otel_exporter: InMemorySpanExporter) -> None:
    provider = Dubbo(
        application=ApplicationConfig(name="greeter-server"),
        protocols={protocol: ProtocolConfig(name=protocol, host="127.0.0.1", port=0)},
        provider=ProviderConfig(filters=("otel-server-trace",), group="g", version="1.0"),
        env_prefix=None,
    )
    provider.export(GreeterImpl(), config=ServiceConfig(serialization="hessian2"))

    async with provider:
        [exported] = [url for url in provider.exported_urls if url.path == "com.example.Greeter"]
        consumer = Dubbo(
            application=ApplicationConfig(name="greeter-client"),
            consumer=ConsumerConfig(
                attempt_filters=("otel-client-trace",),
                references={
                    "com.example.Greeter": ReferenceConfig(
                        urls=(f"{protocol}://127.0.0.1:{exported.port}/com.example.Greeter",),
                        group="g",
                        version="1.0",
                        serialization="hessian2",
                    )
                },
            ),
            env_prefix=None,
        )
        greeter = consumer.refer(Greeter)

        async with consumer:
            assert await greeter.greet("Dubbo") == "Hello, Dubbo!"
            with pytest.raises(RpcError, match="unknown Alice"):
                await greeter.fail("Alice")

    spans = otel_exporter.get_finished_spans()
    greet_spans = [span for span in spans if span.name == "com.example.Greeter/greet"]
    fail_spans = [span for span in spans if span.name == "com.example.Greeter/fail"]
    assert len(greet_spans) == 2
    assert len(fail_spans) == 2

    greet_client = next(span for span in greet_spans if span.kind is SpanKind.CLIENT)
    greet_server = next(span for span in greet_spans if span.kind is SpanKind.SERVER)
    assert greet_server.parent is not None
    assert greet_server.context.trace_id == greet_client.context.trace_id
    assert greet_server.parent.span_id == greet_client.context.span_id
    assert greet_client.attributes is not None
    assert greet_client.attributes["server.address"] == "127.0.0.1"
    assert greet_client.attributes["server.port"] == exported.port
    assert greet_client.attributes["dubbo.group"] == "g"
    assert greet_client.attributes["dubbo.version"] == "1.0"
    assert greet_server.attributes is not None
    assert greet_server.attributes["network.peer.address"] == "127.0.0.1"

    fail_client = next(span for span in fail_spans if span.kind is SpanKind.CLIENT)
    fail_server = next(span for span in fail_spans if span.kind is SpanKind.SERVER)
    assert fail_client.status.status_code is StatusCode.ERROR
    assert fail_server.status.status_code is StatusCode.ERROR


async def test_otel_trace_links_multi_hop_chain_over_triple(otel_exporter: InMemorySpanExporter) -> None:
    backend = Dubbo(
        application=ApplicationConfig(name="backend"),
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
        provider=ProviderConfig(filters=("otel-server-trace",)),
        env_prefix=None,
    )
    backend.export(GreeterImpl(), config=ServiceConfig(serialization="hessian2"))

    async with backend:
        [backend_url] = [url for url in backend.exported_urls if url.path == "com.example.Greeter"]
        gateway = Dubbo(
            application=ApplicationConfig(name="gateway"),
            protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
            provider=ProviderConfig(filters=("otel-server-trace",)),
            consumer=ConsumerConfig(attempt_filters=("otel-client-trace",)),
            env_prefix=None,
        )
        greeter = gateway.refer(
            Greeter,
            url=f"tri://127.0.0.1:{backend_url.port}/com.example.Greeter",
            config=ReferenceConfig(serialization="hessian2"),
        )
        gateway.export(GatewayImpl(greeter), config=ServiceConfig(serialization="hessian2"))

        async with gateway:
            [gateway_url] = [url for url in gateway.exported_urls if url.path == "com.example.Gateway"]
            caller = Dubbo(
                application=ApplicationConfig(name="caller"),
                consumer=ConsumerConfig(attempt_filters=("otel-client-trace",)),
                env_prefix=None,
            )
            gateway_ref = caller.refer(
                Gateway,
                url=f"tri://127.0.0.1:{gateway_url.port}/com.example.Gateway",
                config=ReferenceConfig(serialization="hessian2"),
            )
            async with caller:
                assert await gateway_ref.welcome("Alice") == "Hello, Alice!"

    spans = otel_exporter.get_finished_spans()
    assert len(spans) == 4
    by_role = {(span.name, span.kind): span for span in spans}
    caller_client = by_role[("com.example.Gateway/welcome", SpanKind.CLIENT)]
    gateway_server = by_role[("com.example.Gateway/welcome", SpanKind.SERVER)]
    gateway_client = by_role[("com.example.Greeter/greet", SpanKind.CLIENT)]
    backend_server = by_role[("com.example.Greeter/greet", SpanKind.SERVER)]

    assert len({span.context.trace_id for span in spans}) == 1
    assert gateway_server.parent is not None
    assert gateway_server.parent.span_id == caller_client.context.span_id
    assert gateway_client.parent is not None
    assert gateway_client.parent.span_id == gateway_server.context.span_id
    assert backend_server.parent is not None
    assert backend_server.parent.span_id == gateway_client.context.span_id


async def test_otel_trace_covers_triple_streaming_modes(otel_exporter: InMemorySpanExporter) -> None:
    provider = Dubbo(
        application=ApplicationConfig(name="stream-server"),
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
        provider=ProviderConfig(filters=("otel-server-trace",)),
        env_prefix=None,
    )
    provider.export(StreamGreeterImpl(), config=ServiceConfig(serialization="hessian2"))

    async with provider:
        [exported] = [url for url in provider.exported_urls if url.path == "com.example.StreamGreeter"]
        consumer = Dubbo(
            application=ApplicationConfig(name="stream-client"),
            consumer=ConsumerConfig(attempt_filters=("otel-client-trace",)),
            env_prefix=None,
        )
        ref = consumer.refer(
            StreamGreeter,
            url=f"tri://127.0.0.1:{exported.port}/com.example.StreamGreeter",
            config=ReferenceConfig(serialization="hessian2"),
        )

        async with consumer:
            async with ref.watch("Dubbo") as server_stream:
                watched = [item async for item in server_stream]

            async with ref.collect() as client_stream:
                await client_stream.send("Alice")
                await client_stream.send("Bob")
                await client_stream.end()
                collected = await client_stream.receive()

            async with ref.chat() as bidi_stream:
                await bidi_stream.send("Alice")
                await bidi_stream.send("Bob")
                await bidi_stream.end()
                chatted = [item async for item in bidi_stream]

    assert watched == ["hi Dubbo", "bye Dubbo"]
    assert collected == "Alice, Bob"
    assert chatted == ["echo Alice", "echo Bob"]

    spans = otel_exporter.get_finished_spans()
    for method in ("watch", "collect", "chat"):
        name = f"com.example.StreamGreeter/{method}"
        pair = [span for span in spans if span.name == name]
        assert len(pair) == 2
        client_span = next(span for span in pair if span.kind is SpanKind.CLIENT)
        server_span = next(span for span in pair if span.kind is SpanKind.SERVER)
        assert server_span.parent is not None
        assert server_span.context.trace_id == client_span.context.trace_id
        assert server_span.parent.span_id == client_span.context.span_id
        assert client_span.status.status_code is StatusCode.UNSET
        assert server_span.status.status_code is StatusCode.UNSET


async def test_otel_trace_separates_logical_call_and_retry_attempts(otel_exporter: InMemorySpanExporter) -> None:
    seen_traceparents: list[str] = []
    provider = Dubbo(
        application=ApplicationConfig(name="flaky"),
        protocols={"tri": ProtocolConfig(name="tri", host="127.0.0.1", port=0)},
        provider=ProviderConfig(filters=("otel-server-trace",)),
        env_prefix=None,
    )
    provider.export(
        GreeterImpl(fail_first=1, seen_traceparents=seen_traceparents),
        config=ServiceConfig(serialization="hessian2"),
    )

    async with provider:
        [exported] = [url for url in provider.exported_urls if url.path == "com.example.Greeter"]
        consumer = Dubbo(
            application=ApplicationConfig(name="retry-client"),
            consumer=ConsumerConfig(
                filters=("otel-client-trace",),
                attempt_filters=("otel-client-trace",),
                references={
                    "com.example.Greeter": ReferenceConfig(
                        urls=(f"tri://127.0.0.1:{exported.port}/com.example.Greeter",),
                        retries=1,
                        serialization="hessian2",
                    )
                },
            ),
            env_prefix=None,
        )
        greeter = consumer.refer(Greeter)

        async with consumer:
            assert await greeter.greet("Retry") == "Hello, Retry!"

    assert len(seen_traceparents) == 2
    assert seen_traceparents[0] != seen_traceparents[1]

    spans = otel_exporter.get_finished_spans()
    client_spans = [span for span in spans if span.kind is SpanKind.CLIENT]
    server_spans = [span for span in spans if span.kind is SpanKind.SERVER]
    [logical_span] = [span for span in client_spans if span.parent is None]
    attempt_spans = [span for span in client_spans if span.parent is not None]

    assert len({span.context.trace_id for span in spans}) == 1
    assert logical_span.status.status_code is StatusCode.UNSET
    assert len(attempt_spans) == 2
    assert len(server_spans) == 2
    assert {span.status.status_code for span in attempt_spans} == {StatusCode.ERROR, StatusCode.UNSET}
    assert all(
        span.parent is not None and span.parent.span_id == logical_span.context.span_id for span in attempt_spans
    )
    attempt_ids = {span.context.span_id for span in attempt_spans}
    assert {span.parent.span_id for span in server_spans if span.parent is not None} == attempt_ids
