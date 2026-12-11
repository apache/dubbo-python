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

from collections.abc import Mapping
from types import TracebackType

import anyio
import pytest
from multidict import MultiDict
from opentelemetry import baggage, propagate, trace
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from dubbo import EndOfStream, Invocation, Method, Result, RpcError, Status
from dubbo.extension import extensions
from dubbo.filter import Filter
from dubbo.filter.otel import OtelClientTraceFilter, OtelServerTraceFilter
from dubbo.rpc.context import serving
from dubbo.rpc.definition import Parameter, RpcType
from dubbo.rpc.stream import BidiStream, ClientStream, ServerStream
from dubbo.url import URL

pytestmark = pytest.mark.anyio


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    memory = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(memory))
    propagator = CompositePropagator([TraceContextTextMapPropagator(), W3CBaggagePropagator()])
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(propagate, "get_global_textmap", lambda: propagator)
    return memory


def _stream_invocation(rpc_type: RpcType, method: str = "stream") -> Invocation:
    return Invocation(
        interface="com.example.UserService",
        method=method,
        definition=Method(name=method, request=(Parameter(name="request", type=str),), response=str, rpc_type=rpc_type),
    )


class _FakeStreamBase:
    def __init__(
        self,
        items: list[str] | None = None,
        *,
        response: str = "ok",
        fail_enter: Exception | None = None,
        fail_send: Exception | None = None,
        fail_end: Exception | None = None,
        fail_receive: Exception | None = None,
    ) -> None:
        self.sent: list[str] = []
        self.ended = False
        self.closed = False
        self._items = iter(items or [])
        self._response = response
        self._fail_enter = fail_enter
        self._fail_send = fail_send
        self._fail_end = fail_end
        self._fail_receive = fail_receive

    @property
    def response_attachments(self) -> Mapping[str, str | bytes]:
        return {}

    async def __aenter__(self):
        if self._fail_enter is not None:
            raise self._fail_enter
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.closed = True

    async def send(self, message: str) -> None:
        if self._fail_send is not None:
            raise self._fail_send
        self.sent.append(message)

    async def end(self) -> None:
        if self._fail_end is not None:
            raise self._fail_end
        self.ended = True

    async def receive(self) -> str:
        if self._fail_receive is not None:
            raise self._fail_receive
        try:
            return next(self._items)
        except StopIteration:
            raise EndOfStream from None


class _FakeServerStream(_FakeStreamBase, ServerStream[str]):
    pass


class _FakeClientStream(_FakeStreamBase, ClientStream[str, str]):
    async def receive(self) -> str:
        if self._fail_receive is not None:
            raise self._fail_receive
        return self._response


class _FakeBidiStream(_FakeStreamBase, BidiStream[str, str]):
    pass


def test_otel_filters_are_registered_as_filter_entry_points() -> None:
    assert extensions.get(Filter, "otel-client-trace") is OtelClientTraceFilter
    assert extensions.get(Filter, "otel-server-trace") is OtelServerTraceFilter


async def test_client_filter_records_attributes_and_injects_traceparent_without_mutating_input(
    url, ending, call, exporter
) -> None:
    target = url.update_parameters({"group": "g", "version": "1.0"})
    filter_ = OtelClientTraceFilter(target)
    invocation = call(custom="keep")
    end = ending(Result(value="u"))

    result = await filter_.invoke(end.invoke, invocation)

    assert result == Result(value="u")
    assert "traceparent" not in invocation.attachments
    [forwarded] = end.calls
    assert forwarded.attachments["custom"] == "keep"
    [span] = exporter.get_finished_spans()
    assert span.name == "com.example.UserService/getUser"
    assert span.kind is SpanKind.CLIENT
    assert span.status.status_code is StatusCode.UNSET
    assert dict(span.attributes or {}) == {
        "rpc.system": "apache_dubbo",
        "rpc.service": "com.example.UserService",
        "rpc.method": "getUser",
        "dubbo.group": "g",
        "dubbo.version": "1.0",
        "server.address": "127.0.0.1",
        "server.port": 50051,
    }
    traceparent = forwarded.attachments["traceparent"]
    assert isinstance(traceparent, str)
    assert f"{span.context.trace_id:032x}-{span.context.span_id:016x}" in traceparent


async def test_client_filter_omits_peer_attributes_on_consumer_url(ending, call, exporter) -> None:
    consumer_url = URL.parse("consumer://10.0.0.1/com.example.UserService")

    await OtelClientTraceFilter(consumer_url).invoke(ending(Result(value="a")).invoke, call())

    [span] = exporter.get_finished_spans()
    assert dict(span.attributes or {}) == {
        "rpc.system": "apache_dubbo",
        "rpc.service": "com.example.UserService",
        "rpc.method": "getUser",
    }


async def test_client_filter_replaces_stale_inherited_propagation_headers_case_insensitively(
    url, ending, call, exporter
) -> None:
    filter_ = OtelClientTraceFilter(url)
    invocation = call(
        Traceparent="00-11111111111111111111111111111111-2222222222222222-01",
        tracestate="vendor=stale",
        baggage="tenant=stale",
        keep="yes",
    )
    end = ending(Result(value="ok"))

    await filter_.invoke(end.invoke, invocation)

    [forwarded] = end.calls
    assert isinstance(forwarded.attachments, MultiDict)
    assert forwarded.attachments.getall("traceparent") == [forwarded.attachments["traceparent"]]
    assert "Traceparent" not in forwarded.attachments
    assert "tracestate" not in forwarded.attachments
    assert "baggage" not in forwarded.attachments
    assert forwarded.attachments["keep"] == "yes"
    [span] = exporter.get_finished_spans()
    assert f"{span.context.trace_id:032x}" in str(forwarded.attachments["traceparent"])


async def test_server_filter_extracts_parent_context_tracestate_baggage_and_peer(url, call, exporter) -> None:
    target = url.update_parameters({"group": "prod", "version": "2.0"})
    server_filter = OtelServerTraceFilter(target)
    parent_trace_id = "0af7651916cd43dd8448eb211c80319c"
    parent_span_id = "b7ad6b7169203331"
    invocation = call(
        Traceparent=f"00-{parent_trace_id}-{parent_span_id}-01",
        Tracestate="vendor=v1",
        Baggage="tenant=acme",
        **{"traceparent-bin": b"\x01\x02"},
    )
    seen_inside: list[tuple[int, int, str | None, object]] = []

    async def handler(_: Invocation) -> Result:
        current = trace.get_current_span().get_span_context()
        seen_inside.append(
            (current.trace_id, current.span_id, current.trace_state.get("vendor"), baggage.get_baggage("tenant"))
        )
        return Result(value="ok")

    with serving(invocation.attachments, peer="192.0.2.10:54321"):
        result = await server_filter.invoke(handler, invocation)

    assert result == Result(value="ok")
    [span] = exporter.get_finished_spans()
    assert span.name == "com.example.UserService/getUser"
    assert span.kind is SpanKind.SERVER
    assert span.parent is not None
    assert f"{span.context.trace_id:032x}" == parent_trace_id
    assert f"{span.parent.span_id:016x}" == parent_span_id
    assert seen_inside == [(span.context.trace_id, span.context.span_id, "v1", "acme")]
    assert dict(span.attributes or {}) == {
        "rpc.system": "apache_dubbo",
        "rpc.service": "com.example.UserService",
        "rpc.method": "getUser",
        "dubbo.group": "prod",
        "dubbo.version": "2.0",
        "network.peer.address": "192.0.2.10",
        "network.peer.port": 54321,
    }


async def test_server_filter_starts_a_root_span_when_no_parent_header_arrives(url, call, exporter) -> None:
    server_filter = OtelServerTraceFilter(url)

    async def handler(_: Invocation) -> Result:
        return Result(value="ok")

    with serving({}, peer=None):
        await server_filter.invoke(handler, call(**{"raw-bin": b"\x00\xff"}))

    [span] = exporter.get_finished_spans()
    assert span.parent is None
    assert span.kind is SpanKind.SERVER
    assert "network.peer.address" not in (span.attributes or {})


async def test_server_filter_parses_ipv6_peer_address(url, call, exporter) -> None:
    server_filter = OtelServerTraceFilter(url)

    async def handler(_: Invocation) -> Result:
        return Result(value="ok")

    with serving({}, peer="[::1]:54321"):
        await server_filter.invoke(handler, call())

    [span] = exporter.get_finished_spans()
    assert span.attributes is not None
    assert span.attributes["network.peer.address"] == "::1"
    assert span.attributes["network.peer.port"] == 54321


async def test_client_to_server_to_downstream_client_preserves_chain_tracestate_and_baggage(
    url, ending, call, exporter
) -> None:
    edge_client = OtelClientTraceFilter(url)
    mid_server = OtelServerTraceFilter(url)
    mid_client = OtelClientTraceFilter(url)
    leaf = ending(Result(value="done"))

    async def mid_handler(_: Invocation) -> Result:
        return await mid_client.invoke(leaf.invoke, call("getOrders"))

    async def call_mid(inv: Invocation) -> Result:
        with serving(inv.attachments, peer=None):
            return await mid_server.invoke(mid_handler, inv)

    root_in = call("getUser", traceparent="00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01")
    with serving(root_in.attachments, peer=None):
        await OtelServerTraceFilter(url).invoke(
            lambda _: edge_client.invoke(call_mid, call("getUser")),
            call(
                "entry",
                traceparent="00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
                tracestate="vendor=v2",
                baggage="tenant=beta",
            ),
        )

    downstream_span, mid_server_span, edge_client_span, entry_server_span = exporter.get_finished_spans()
    assert {
        entry_server_span.context.trace_id,
        edge_client_span.context.trace_id,
        mid_server_span.context.trace_id,
        downstream_span.context.trace_id,
    } == {0x0AF7651916CD43DD8448EB211C80319C}
    assert mid_server_span.parent is not None
    assert mid_server_span.parent.span_id == edge_client_span.context.span_id
    assert downstream_span.parent is not None
    assert downstream_span.parent.span_id == mid_server_span.context.span_id
    [leaf_inv] = leaf.calls
    assert leaf_inv.attachments["tracestate"] == "vendor=v2"
    assert leaf_inv.attachments["baggage"] == "tenant=beta"


@pytest.mark.parametrize(
    ("filter_cls", "expected_kind"),
    [(OtelClientTraceFilter, SpanKind.CLIENT), (OtelServerTraceFilter, SpanKind.SERVER)],
    ids=["client", "server"],
)
@pytest.mark.parametrize(
    "error",
    [RpcError(Status.NOT_FOUND, "missing"), RuntimeError("boom")],
    ids=["rpc-error", "plain-exception"],
)
async def test_filters_record_result_errors_on_the_span(
    filter_cls, expected_kind, error, url, ending, call, exporter
) -> None:
    filter_ = filter_cls(url)

    with serving({}, peer=None):
        result = await filter_.invoke(ending(Result(error=error)).invoke, call())

    assert result.error is error
    [span] = exporter.get_finished_spans()
    assert span.kind is expected_kind
    assert span.status.status_code is StatusCode.ERROR
    assert [event.name for event in span.events] == ["exception"]


@pytest.mark.parametrize("filter_cls", [OtelClientTraceFilter, OtelServerTraceFilter], ids=["client", "server"])
async def test_filters_record_raised_exceptions_and_re_raise(filter_cls, url, call, exporter) -> None:
    filter_ = filter_cls(url)

    async def failing(_: Invocation) -> Result:
        raise OSError("broken pipe")

    with serving({}, peer=None), pytest.raises(OSError, match="broken pipe"):
        await filter_.invoke(failing, call())

    [span] = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert [event.name for event in span.events] == ["exception"]


@pytest.mark.parametrize("filter_cls", [OtelClientTraceFilter, OtelServerTraceFilter], ids=["client", "server"])
async def test_filters_record_cancelled_calls_and_end_the_span(filter_cls, url, call, exporter) -> None:
    filter_ = filter_cls(url)

    async def cancelling(_: Invocation) -> Result:
        scope.cancel()
        await anyio.sleep_forever()
        return Result()

    with serving({}, peer=None), anyio.CancelScope() as scope:
        await filter_.invoke(cancelling, call())

    [span] = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "cancelled"


async def test_client_filter_keeps_server_stream_span_open_until_stream_exits(url, ending, exporter) -> None:
    filter_ = OtelClientTraceFilter(url)
    fake = _FakeServerStream(["a", "b"])
    inv = _stream_invocation(RpcType.SERVER_STREAM, "watch")

    result = await filter_.invoke(ending(Result(value=fake)).invoke, inv)

    assert isinstance(result.value, ServerStream)
    assert exporter.get_finished_spans() == ()
    assert trace.get_current_span() is trace.INVALID_SPAN

    async with result.value as stream:
        assert stream.response_attachments == {}
        received = [item async for item in stream]

    assert received == ["a", "b"]
    assert fake.closed is True
    [span] = exporter.get_finished_spans()
    assert span.name == "com.example.UserService/watch"
    assert span.status.status_code is StatusCode.UNSET


async def test_client_filter_tracks_client_stream_to_completion(url, ending, exporter) -> None:
    filter_ = OtelClientTraceFilter(url)
    fake = _FakeClientStream(response="sum=3")

    result = await filter_.invoke(
        ending(Result(value=fake)).invoke, _stream_invocation(RpcType.CLIENT_STREAM, "upload")
    )
    assert isinstance(result.value, ClientStream)
    async with result.value as stream:
        await stream.send("1")
        await stream.end()
        reply = await stream.receive()

    assert (reply, fake.sent, fake.ended, fake.closed) == ("sum=3", ["1"], True, True)
    [span] = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.UNSET


async def test_client_filter_records_bidi_stream_receive_error(url, ending, exporter) -> None:
    filter_ = OtelClientTraceFilter(url)
    fake = _FakeBidiStream([], fail_receive=RpcError(Status.INTERNAL, "stream broken"))

    result = await filter_.invoke(ending(Result(value=fake)).invoke, _stream_invocation(RpcType.BIDI_STREAM, "chat"))
    assert isinstance(result.value, BidiStream)
    async with result.value as stream:
        await stream.send("hi")
        await stream.end()
        with pytest.raises(RpcError, match="stream broken"):
            await stream.receive()

    [span] = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert [event.name for event in span.events] == ["exception"]


@pytest.mark.parametrize(
    ("rpc_type", "stream_factory", "action", "expected_message"),
    [
        (
            RpcType.CLIENT_STREAM,
            lambda: _FakeClientStream(fail_send=RpcError(Status.RESOURCE_EXHAUSTED, "full")),
            "send",
            "full",
        ),
        (
            RpcType.BIDI_STREAM,
            lambda: _FakeBidiStream([], fail_end=RpcError(Status.ABORTED, "aborted")),
            "end",
            "aborted",
        ),
    ],
    ids=["client-send", "bidi-end"],
)
async def test_client_stream_records_send_and_end_errors(
    rpc_type, stream_factory, action, expected_message, url, ending, exporter
) -> None:
    filter_ = OtelClientTraceFilter(url)

    result = await filter_.invoke(ending(Result(value=stream_factory())).invoke, _stream_invocation(rpc_type))
    async with result.value as stream:
        with pytest.raises(RpcError, match=expected_message):
            await (stream.send("chunk") if action == "send" else stream.end())

    [span] = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert [event.name for event in span.events] == ["exception"]


async def test_client_stream_ends_span_if_enter_raises(url, ending, exporter) -> None:
    filter_ = OtelClientTraceFilter(url)
    fake = _FakeServerStream(fail_enter=RuntimeError("open failed"))

    result = await filter_.invoke(ending(Result(value=fake)).invoke, _stream_invocation(RpcType.SERVER_STREAM, "watch"))
    with pytest.raises(RuntimeError, match="open failed"):
        async with result.value:
            pass

    [span] = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert [event.name for event in span.events] == ["exception"]


async def test_client_stream_records_body_exception_on_exit(url, ending, exporter) -> None:
    filter_ = OtelClientTraceFilter(url)
    fake = _FakeServerStream(["a"])

    result = await filter_.invoke(ending(Result(value=fake)).invoke, _stream_invocation(RpcType.SERVER_STREAM, "watch"))
    with pytest.raises(ValueError, match="caller aborted"):
        async with result.value:
            raise ValueError("caller aborted")

    [span] = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert [event.name for event in span.events] == ["exception"]


async def test_client_stream_records_cancellation_on_exit(url, ending, exporter) -> None:
    filter_ = OtelClientTraceFilter(url)
    fake = _FakeServerStream(["a"])

    result = await filter_.invoke(ending(Result(value=fake)).invoke, _stream_invocation(RpcType.SERVER_STREAM, "watch"))
    with anyio.CancelScope() as scope:
        async with result.value:
            scope.cancel()
            await anyio.sleep_forever()

    [span] = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "cancelled"
