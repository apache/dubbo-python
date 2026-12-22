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

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio
import grpc
import pytest
from google.protobuf.wrappers_pb2 import StringValue

import dubbo
from dubbo import RpcError, Status
from dubbo._proto.google.rpc.status_pb2 import Status as StatusMessage
from dubbo.extension import ApplicationScope
from dubbo.filter import chain_filters
from dubbo.filter.activecount import ActiveCountFilter, active_counts
from dubbo.protocol.triple import TripleError, TripleProtocol
from dubbo.rpc import Invocation
from dubbo.rpc.client import proxy
from dubbo.url import APPLICATION_SCOPE, URL

from .conftest import EchoImpl

pytestmark = pytest.mark.anyio


async def test_unary_carries_attachments_both_ways(echo) -> None:
    with dubbo.outgoing({"Tenant": "t1"}) as call:
        assert await echo.say(StringValue(value="hi")) == StringValue(value="hi|t1")

    assert dict(call.response_attachments) == {"Served-By": "echo"}


async def test_calls_attach_the_token_of_the_provider(protocol: TripleProtocol, impl, export, refer) -> None:
    guarded = await refer(protocol, await export(protocol, impl), "?token=secret")

    with dubbo.outgoing() as call:
        await guarded.say(StringValue(value="hi"))

    assert call.response_attachments.getall("token") == ["secret"]


@pytest.mark.parametrize("query", ["?token=secret", ""], ids=["with-token", "without-token"])
async def test_a_call_may_not_attach_a_token(protocol: TripleProtocol, impl, export, refer, query) -> None:
    echo = await refer(protocol, await export(protocol, impl), query)
    # Connected first, as the refused call never waits for it: a server that closes while a client connects
    # leaves the socket to the garbage collector in CPython.
    await echo.say(StringValue(value="hi"))

    with dubbo.outgoing({"token": "mine"}), pytest.raises(RpcError) as caught:
        await echo.say(StringValue(value="hi"))

    assert caught.value.status is Status.INVALID_ARGUMENT


async def test_an_unknown_compressor_fails_the_reference(protocol: TripleProtocol, impl, export, refer) -> None:
    exporter = await export(protocol, impl)

    with pytest.raises(ValueError, match="'compressor'"):
        await refer(protocol, exporter, "?triple.compressor=snappy")


async def test_a_request_over_the_servers_limit_is_resource_exhausted(protocol, impl, export, refer):
    echo = await refer(protocol, await export(protocol, impl, "?triple.max-receive-message-size=8"))
    assert await echo.say(StringValue(value="hi")) == StringValue(value="hi|-")

    with pytest.raises(RpcError, match="larger than 8") as raised:
        await echo.say(StringValue(value="longer than eight"))

    assert raised.value.status is Status.RESOURCE_EXHAUSTED


async def test_a_response_over_the_callers_limit_is_resource_exhausted(protocol, impl, export, refer):
    exporter = await export(protocol, impl, "?triple.max-receive-message-size=8")
    echo = await refer(protocol, exporter, "?triple.max-receive-message-size=4")

    with pytest.raises(RpcError, match="larger than 4") as raised:
        await echo.say(StringValue(value="hi"))

    assert raised.value.status is Status.RESOURCE_EXHAUSTED


@pytest.mark.parametrize(
    ("text", "status", "message"),
    [("rpc", Status.ABORTED, "失败 100%"), ("crash", Status.UNKNOWN, "ValueError: broken")],
    ids=["rpc-error", "handler-exception"],
)
async def test_handler_errors_reach_the_caller_with_status_and_message(echo, text, status, message):
    with pytest.raises(RpcError, match=message) as raised:
        await echo.say(StringValue(value=text))

    assert (raised.value.status, raised.value.message) == (status, message)


async def test_handler_error_details_reach_the_caller(echo):
    with pytest.raises(TripleError, match="bad request") as raised:
        await echo.say(StringValue(value="details"))

    assert (raised.value.status, raised.value.message) == (Status.INVALID_ARGUMENT, "bad request")
    assert [detail.unpack(StringValue) for detail in raised.value.details] == [StringValue(value="value")]


_COMPRESSIONS = pytest.mark.parametrize("compression", ["", "?triple.compressor=gzip"], ids=["plain", "gzip"])


async def test_a_unary_call_round_trips_compressed(protocol, impl, export, refer):
    gzip = "?triple.compressor=gzip"
    echo = await refer(protocol, await export(protocol, impl, gzip), gzip)

    assert await echo.say(StringValue(value="hi")) == StringValue(value="hi|-")


class _Refusing(EchoImpl):
    def __init__(self, early: bool) -> None:
        super().__init__()
        self.early = early

    async def join(self, stream: dubbo.ReceiveStream[StringValue]) -> StringValue:
        await anext(stream)
        if self.early:
            return StringValue(value="enough")
        raise RpcError(Status.PERMISSION_DENIED, "no uploads")


async def _send_until_it_fails(upload) -> None:
    while True:
        await upload.send(StringValue(value="x" * 1024))


async def test_a_client_stream_the_server_fails_early_fails_the_next_send(protocol, export, refer):
    echo = await refer(protocol, await export(protocol, _Refusing(early=False)))

    async with echo.join() as upload:
        with anyio.fail_after(5), pytest.raises(RpcError) as raised:
            await _send_until_it_fails(upload)
        with pytest.raises(RpcError):
            await upload.receive()

    assert raised.value.status is Status.PERMISSION_DENIED


async def test_a_call_the_server_failed_fails_every_later_send_and_receive_as_it_ended_and_ends_quietly(
    protocol, export, refer
):
    echo = await refer(protocol, await export(protocol, _Refusing(early=False)))

    async with echo.join() as upload:
        with anyio.fail_after(5), pytest.raises(RpcError):
            await _send_until_it_fails(upload)

        # The status of the call is what each later operation reports; ending the sends is no failure of its own.
        await upload.end()
        for operation in (upload.send(StringValue(value="late")), upload.receive()):
            with pytest.raises(RpcError) as raised:
                await operation
            assert raised.value.status is Status.PERMISSION_DENIED


async def test_a_client_stream_the_server_answers_early_keeps_its_response(protocol, export, refer):
    echo = await refer(protocol, await export(protocol, _Refusing(early=True)))

    async with echo.join() as upload:
        with anyio.fail_after(5):
            # More than the flow-control window, so that sends go on after the server ended the call.
            for _ in range(256):
                await upload.send(StringValue(value="x" * 1024))
        await upload.end()
        assert await upload.receive() == StringValue(value="enough")


@_COMPRESSIONS
async def test_a_server_stream_round_trips(compression, protocol, impl, export, refer):
    echo = await refer(protocol, await export(protocol, impl, compression), compression)

    async with echo.count(StringValue(value="3")) as events:
        assert [event.value async for event in events] == ["0", "1", "2"]


@_COMPRESSIONS
async def test_a_client_stream_round_trips(compression, protocol, impl, export, refer):
    echo = await refer(protocol, await export(protocol, impl, compression), compression)

    async with echo.join() as upload:
        for chunk in "abc":
            await upload.send(StringValue(value=chunk))
        await upload.end()
        assert await upload.receive() == StringValue(value="a,b,c")


@_COMPRESSIONS
async def test_a_bidi_stream_round_trips(compression, protocol, impl, export, refer):
    echo = await refer(protocol, await export(protocol, impl, compression), compression)

    async with echo.chat() as chat:
        await chat.send(StringValue(value="q"))
        assert await chat.receive() == StringValue(value="Q")
        await chat.end()
        assert [answer async for answer in chat] == []


async def test_a_stream_ends_with_the_handler_error_after_its_messages(echo) -> None:
    received: list[str] = []

    async def collect() -> None:
        async with echo.count(StringValue(value="2")) as events:
            while True:
                received.append((await events.receive()).value)

    with dubbo.outgoing() as call, pytest.raises(RpcError, match="DATA_LOSS: stopped after 2"):
        await collect()

    assert received == ["0", "1"]
    assert dict(call.response_attachments) == {"counted": "2"}


async def test_a_stream_without_messages_ends_at_once(echo) -> None:
    async with echo.count(StringValue(value="0")) as events:
        assert [event async for event in events] == []


async def _counted(protocol: TripleProtocol, contract: type, port: int) -> tuple[Any, Callable[[], int]]:
    """Return a reference whose calls are counted, and a function that returns its ``Chat`` calls under way."""
    url = URL.parse(f"tri://127.0.0.1:{port}/test.Echo").replace(attributes={APPLICATION_SCOPE: ApplicationScope()})
    invoker = chain_filters(await protocol.refer(url, dubbo.get_definition(contract)), [ActiveCountFilter(url)])
    return proxy(contract, invoker.invoke), lambda: active_counts(url).get(url, "Chat")


async def _finish(chat) -> None:
    await chat.end()
    assert [answer async for answer in chat] == []


async def _leave(chat) -> None:
    pass


async def _fail(chat) -> None:
    await chat.send(StringValue(value="fail"))
    with pytest.raises(RpcError, match="DATA_LOSS"):
        await chat.receive()


async def _time_out(chat) -> None:
    with anyio.fail_after(0.05):
        await chat.receive()


async def _cancel(chat) -> None:
    with anyio.CancelScope() as scope:
        scope.cancel()
        await chat.receive()


@pytest.mark.parametrize("finish", [_finish, _leave, _fail, _time_out, _cancel])
async def test_a_stream_counts_as_under_way_until_it_exits_however_it_ends(
    finish, protocol, echo_contract, echo_impl_type, export
) -> None:
    class Failing(echo_impl_type):
        async def chat(self, stream):
            async for question in stream:
                if question.value == "fail":
                    raise RpcError(Status.DATA_LOSS, "stopped")
                await stream.send(question)

    exporter = await export(protocol, Failing())
    echo, under_way = await _counted(protocol, echo_contract, exporter.url.port)

    with contextlib.suppress(TimeoutError):
        async with echo.chat() as chat:
            await chat.send(StringValue(value="q"))
            await chat.receive()
            during = under_way()
            await finish(chat)

    assert (during, under_way()) == (1, 0)


async def test_a_stream_whose_connection_is_lost_no_longer_counts_as_under_way(protocol, echo_contract) -> None:
    transports: list[asyncio.WriteTransport] = []

    class Silent(asyncio.Protocol):
        """Opens an HTTP/2 connection with an empty SETTINGS frame, and answers nothing."""

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            assert isinstance(transport, asyncio.WriteTransport)
            transport.write(b"\x00\x00\x00\x04\x00\x00\x00\x00\x00")
            transports.append(transport)

    async def lose_connection() -> None:
        async with echo.chat() as chat:
            during.append(under_way())
            for transport in transports:
                transport.abort()
            await chat.receive()

    during: list[int] = []
    async with await asyncio.get_running_loop().create_server(Silent, "127.0.0.1", 0) as server:
        echo, under_way = await _counted(protocol, echo_contract, server.sockets[0].getsockname()[1])
        with pytest.raises(RpcError) as lost:
            await lose_connection()

    assert (lost.value.status, during, under_way()) == (Status.UNAVAILABLE, [1], 0)


async def test_the_deadline_reaches_the_server(echo, impl, on_time) -> None:
    start = anyio.current_time()
    with pytest.raises(TimeoutError), anyio.fail_after(0.2):
        await echo.say(StringValue(value="sleep"))

    with anyio.fail_after(5):
        await impl.cancelled.wait()
    # The handler ran within the deadline the caller sent, not only until the caller left.
    on_time(impl.deadline - start, 0.2)


async def test_a_call_that_its_provider_ends_at_its_deadline_ends_at_the_deadline_of_its_caller(
    protocol: TripleProtocol, impl, export, refer
) -> None:
    exporter = await export(protocol, impl)
    bounded = await refer(protocol, exporter, "?timeout=5000")
    timed = await refer(protocol, exporter, "?timeout=5000&Say.timeout=300")

    with pytest.raises(TimeoutError), anyio.fail_after(0.3):
        await bounded.say(StringValue(value="early"))
    with anyio.fail_after(5), pytest.raises(RpcError, match=r"Say did not complete within 0\.3 seconds"):
        await timed.say(StringValue(value="early"))


async def test_a_deadline_that_its_provider_reached_long_before_the_caller_ends_the_call_at_once(echo, on_time) -> None:
    start = anyio.current_time()

    with anyio.fail_after(5), pytest.raises(RpcError, match="the inventory did not answer in time"):
        await echo.say(StringValue(value="expired"))

    on_time(anyio.current_time() - start, 0)


@pytest.mark.memory_network
async def test_a_stream_takes_the_deadline_of_its_caller(echo, impl) -> None:
    start = anyio.current_time()
    with anyio.fail_after(5):
        async with echo.chat() as chat:
            await chat.send(StringValue(value="q"))
            assert await chat.receive() == StringValue(value="Q")
            await chat.end()

    assert impl.deadline - start == pytest.approx(5)


async def test_a_unary_call_ends_after_the_timeout_of_its_method(protocol: TripleProtocol, impl, export, refer) -> None:
    echo = await refer(protocol, await export(protocol, impl), "?timeout=5000&Say.timeout=50")

    with anyio.fail_after(5), pytest.raises(RpcError) as raised:
        await echo.say(StringValue(value="sleep"))

    assert raised.value.status is Status.DEADLINE_EXCEEDED
    with anyio.fail_after(5):
        await impl.cancelled.wait()


async def test_an_invoker_is_unavailable_after_it_fails_to_connect(protocol: TripleProtocol, echo_contract) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Windows takes about two seconds to refuse a connection, longer than the default timeout.
    invoker = await protocol.refer(
        URL.parse(f"tri://127.0.0.1:{port}/test.Echo?timeout=5000"), dubbo.get_definition(echo_contract)
    )

    with pytest.raises(RpcError, match="UNAVAILABLE"):
        await proxy(echo_contract, invoker.invoke).say(StringValue(value="x"))

    assert not invoker.available


@pytest.mark.parametrize("call", ["count", "join"], ids=["server-stream", "client-stream"])
async def test_a_streaming_call_that_fails_to_open_leaves_no_running_call_behind(
    protocol: TripleProtocol, echo_contract, call
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    invoker = await protocol.refer(
        URL.parse(f"tri://127.0.0.1:{port}/test.Echo?timeout=5000"), dubbo.get_definition(echo_contract)
    )
    echo = proxy(echo_contract, invoker.invoke)

    with pytest.raises(RpcError, match="UNAVAILABLE"):
        async with echo.count(StringValue(value="1")) if call == "count" else echo.join():
            pass

    # Closing waits for the running calls, and a call that never opened is none.
    with anyio.fail_after(5):
        await invoker.aclose()


async def test_a_call_of_a_method_the_service_does_not_have_is_unimplemented(
    protocol: TripleProtocol, impl, export, echo_contract
) -> None:
    exporter = await export(protocol, impl)
    definition = dubbo.get_definition(echo_contract)
    invoker = await protocol.refer(URL.parse(f"tri://127.0.0.1:{exporter.url.port}/test.Echo"), definition)
    # Connected first, as the refused call never waits for it: a server that closes while a client connects
    # leaves the socket to the garbage collector in CPython.
    await proxy(echo_contract, invoker.invoke).say(StringValue(value="hi"))

    result = await invoker.invoke(Invocation(interface="test.Echo", method="Missing", definition=definition.methods[0]))

    assert isinstance(result.error, RpcError)
    assert (result.error.status, result.error.message) == (
        Status.UNIMPLEMENTED,
        "the service has no method 'Missing'",
    )


@pytest.fixture
async def grpc_peer():
    seen: dict[str, object] = {}

    async def say(request: StringValue, context: grpc.aio.ServicerContext) -> StringValue:
        seen["metadata"] = dict(context.invocation_metadata() or ())
        seen["time_remaining"] = context.time_remaining()
        if request.value == "rpc":
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "失败 100%")
        if request.value == "details":
            status = StatusMessage(code=Status.INVALID_ARGUMENT, message="bad request")
            status.details.add().Pack(StringValue(value="value"))
            context.set_trailing_metadata((("grpc-status-details-bin", status.SerializeToString()),))
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "bad request")
        context.set_trailing_metadata((("served-by", "grpcio"),))
        return StringValue(value=request.value.upper())

    async def count(request: StringValue, context: grpc.aio.ServicerContext) -> AsyncIterator[StringValue]:
        for i in range(int(request.value)):
            yield StringValue(value=str(i))

    async def join(requests: AsyncIterator[StringValue], context: grpc.aio.ServicerContext) -> StringValue:
        return StringValue(value=",".join([request.value async for request in requests]))

    async def chat(
        requests: AsyncIterator[StringValue], context: grpc.aio.ServicerContext
    ) -> AsyncIterator[StringValue]:
        async for request in requests:
            yield StringValue(value=request.value.upper())

    options = {"request_deserializer": StringValue.FromString, "response_serializer": StringValue.SerializeToString}
    handlers = {
        "Say": grpc.unary_unary_rpc_method_handler(say, **options),
        "Count": grpc.unary_stream_rpc_method_handler(count, **options),
        "Join": grpc.stream_unary_rpc_method_handler(join, **options),
        "Chat": grpc.stream_stream_rpc_method_handler(chat, **options),
    }
    server = grpc.aio.server(compression=grpc.Compression.Gzip)
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler("test.Echo", handlers),))
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()

    try:
        yield port, seen
    finally:
        await server.stop(None)


async def _grpc_echo(protocol: TripleProtocol, port: int, echo_contract, query: str = ""):
    url = URL.parse(f"tri://127.0.0.1:{port}/test.Echo{query}")
    return proxy(echo_contract, (await protocol.refer(url, dubbo.get_definition(echo_contract))).invoke)


async def test_a_triple_unary_call_to_grpcio_carries_attachments_group_and_deadline(protocol, echo_contract, grpc_peer):
    port, seen = grpc_peer
    echo = await _grpc_echo(protocol, port, echo_contract, "?group=g")

    with dubbo.outgoing({"Tenant": "t1"}) as call, anyio.fail_after(5):
        assert await echo.say(StringValue(value="hi")) == StringValue(value="HI")

    assert dict(call.response_attachments) == {"served-by": "grpcio"}
    assert (seen["metadata"]["tenant"], seen["metadata"]["tri-service-group"]) == ("t1", "g")
    assert 0 < seen["time_remaining"] <= 5


async def test_triple_calls_a_grpcio_server_stream(protocol, echo_contract, grpc_peer):
    port, _seen = grpc_peer
    echo = await _grpc_echo(protocol, port, echo_contract)

    async with echo.count(StringValue(value="3")) as events:
        assert [event.value async for event in events] == ["0", "1", "2"]


async def test_triple_calls_a_grpcio_client_stream(protocol, echo_contract, grpc_peer):
    port, _seen = grpc_peer
    echo = await _grpc_echo(protocol, port, echo_contract)

    async with echo.join() as upload:
        await upload.send(StringValue(value="a"))
        await upload.send(StringValue(value="b"))
        await upload.end()
        assert await upload.receive() == StringValue(value="a,b")


async def test_triple_calls_a_grpcio_bidi_stream(protocol, echo_contract, grpc_peer):
    port, _seen = grpc_peer
    echo = await _grpc_echo(protocol, port, echo_contract)

    async with echo.chat() as chat:
        await chat.send(StringValue(value="x"))
        assert await chat.receive() == StringValue(value="X")
        await chat.end()
        assert [answer async for answer in chat] == []


async def test_triple_preserves_a_grpcio_error_status_and_message(protocol, echo_contract, grpc_peer):
    port, _seen = grpc_peer
    echo = await _grpc_echo(protocol, port, echo_contract)

    with pytest.raises(RpcError, match="失败 100%") as raised:
        await echo.say(StringValue(value="rpc"))

    assert (raised.value.status, raised.value.message) == (Status.PERMISSION_DENIED, "失败 100%")


async def test_triple_preserves_grpcio_error_details(protocol, echo_contract, grpc_peer):
    port, _seen = grpc_peer
    echo = await _grpc_echo(protocol, port, echo_contract)

    with pytest.raises(TripleError, match="bad request") as raised:
        await echo.say(StringValue(value="details"))

    assert (raised.value.status, raised.value.message) == (Status.INVALID_ARGUMENT, "bad request")
    assert [detail.unpack(StringValue) for detail in raised.value.details] == [StringValue(value="value")]


async def test_closing_an_invoker_waits_for_its_running_calls(
    protocol: TripleProtocol, impl, export, echo_contract
) -> None:
    exporter = await export(protocol, impl)
    invoker = await protocol.refer(
        URL.parse(f"tri://127.0.0.1:{exporter.url.port}/test.Echo"), dubbo.get_definition(echo_contract)
    )
    echo = proxy(echo_contract, invoker.invoke)
    results = []

    async def call() -> None:
        results.append(await echo.say(StringValue(value="wait")))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call)
        await impl.started.wait()
        tasks.start_soon(invoker.aclose)
        await anyio.wait_all_tasks_blocked()

        with pytest.raises(RpcError, match="UNAVAILABLE"):
            await echo.say(StringValue(value="late"))
        impl.release.set()

    assert results == [StringValue(value="wait|-")]
    assert protocol._clients._shares == {}


@pytest.mark.parametrize("limit", ["max-response-body-size", "max-send-message-size"])
async def test_response_limits_count_encoded_bytes_and_leave_the_next_call_usable(protocol, impl, export, refer, limit):
    echo = await refer(protocol, await export(protocol, impl, f"?triple.{limit}=6"))
    for text in ("h", "hi"):
        assert (await echo.say(StringValue(value=text))).value == text + "|-"
    with pytest.raises(RpcError, match="larger than 6") as raised:
        await echo.say(StringValue(value="hey"))
    assert raised.value.status is Status.RESOURCE_EXHAUSTED
    assert (await echo.say(StringValue(value="hi"))).value == "hi|-"


async def test_the_caller_checks_each_outgoing_message_before_sending(protocol, impl, export, refer):
    echo = await refer(protocol, await export(protocol, impl), "?triple.max-send-message-size=3")
    with pytest.raises(RpcError, match="larger than 3") as raised:
        await echo.say(StringValue(value="hi"))
    assert raised.value.status is Status.RESOURCE_EXHAUSTED
    async with echo.chat() as chat:
        with pytest.raises(RpcError, match="larger than 3"):
            await chat.send(StringValue(value="ab"))
        for text in "abc":
            await chat.send(StringValue(value=text))
            assert (await chat.receive()).value == text.upper()


async def test_response_limits_apply_per_stream_message(protocol, impl, export, refer):
    echo = await refer(protocol, await export(protocol, impl, "?triple.max-response-body-size=3"))
    async with echo.count(StringValue(value="11")) as events:
        for i in range(10):
            assert (await events.receive()).value == str(i)
        with pytest.raises(RpcError, match="larger than 3") as raised:
            await events.receive()
        assert raised.value.status is Status.RESOURCE_EXHAUSTED


async def test_triple_rejects_an_explicit_one_way_contract(protocol, impl, export, refer):
    exporter = await export(protocol, impl)
    with pytest.raises(ValueError, match="one-way"):
        await refer(protocol, exporter, "?Say.return=false")
