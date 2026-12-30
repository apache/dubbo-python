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

import abc
import importlib.util
import json
import typing
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import attrs
import pytest
from google.protobuf.descriptor_pb2 import FieldDescriptorProto

import dubbo
from dubbo import HTTPError, RpcError, Status
from dubbo.protocol import Exporter
from dubbo.protocol.triple import TripleProtocol
from dubbo.rpc.client import proxy
from dubbo.rpc.server import ServiceInvoker
from dubbo.transport.http.h1.aio import AioH1Client
from dubbo.transport.http.h2.aio import AioH2Client
from dubbo.url import URL

pytestmark = pytest.mark.anyio

_CERTIFICATES = Path(__file__).resolve().parents[3] / "certificates"
_TLS = (
    f"&ssl-enabled=true&tls-cert-file={_CERTIFICATES / 'localhost-cert.pem'}"
    f"&tls-key-file={_CERTIFICATES / 'localhost-key.pem'}&triple.http3.enabled=true"
)
_SETTINGS = "triple.rest.enabled=true&triple.rest.cors.allowed-origins=*&triple.max-response-body-size=256"


@dubbo.service("test.Feed")
class Feed(typing.Protocol):
    @dubbo.route("/feed/{topic}", methods=["GET", "HEAD"])
    def watch(self, topic: str) -> dubbo.ServerStream[dict[str, int]]: ...

    def tail(self, topic: str) -> dubbo.ServerStream[dict[str, int]]: ...


@dubbo.service("test.Feed")
class FeedServicer(abc.ABC):
    @dubbo.route("/feed/{topic}", methods=["GET", "HEAD"])
    @abc.abstractmethod
    async def watch(self, topic: str, events: dubbo.SendStream[dict[str, int]]) -> None: ...

    @abc.abstractmethod
    async def tail(self, topic: str, events: dubbo.SendStream[dict[str, int]]) -> None: ...


class FeedImpl(FeedServicer):
    def __init__(self) -> None:
        self.called = 0
        self.started = anyio.Event()
        self.release = anyio.Event()
        self.cancelled = anyio.Event()

    async def watch(self, topic: str, events: dubbo.SendStream[dict[str, int]]) -> None:
        self.called += 1
        attachments = dubbo.incoming().response_attachments
        attachments["served-by"] = "feed"
        match topic:
            case "missing":
                raise RpcError(Status.NOT_FOUND, "no such topic")
            case "empty":
                return
            case "silent":
                await self._wait_forever()
        await events.send({"n": 0})
        attachments["sent-late"] = "1"
        match topic:
            case "paused":
                await self.release.wait()
                await events.send({"n": 1})
            case "gone":
                raise RpcError(Status.NOT_FOUND, "the topic is gone")
            case "conflict":
                raise HTTPError(409, detail={"order": 7})
            case "crash":
                raise ValueError("a secret of the server")
            case "large":
                await events.send({"n" * 256: 1})
            case "forever":
                await self._wait_forever()

    async def tail(self, topic: str, events: dubbo.SendStream[dict[str, int]]) -> None:
        await events.send({"n": 0})

    async def _wait_forever(self) -> None:
        self.started.set()
        try:
            await anyio.sleep_forever()
        finally:
            self.cancelled.set()


class _Response:
    """The response to one request, read as server-sent events."""

    def __init__(self, receive_head: Callable[[], Awaitable[tuple[int, dict[bytes, bytes]]]], receive: Any) -> None:
        self._receive_head = receive_head
        self._receive = receive
        self._buffer = b""

    async def head(self) -> tuple[int, dict[bytes, bytes]]:
        """Return the status and the header fields, names in lower case."""
        return await self._receive_head()

    async def body(self) -> bytes:
        """Return the rest of the body."""
        while chunk := await self._receive():
            self._buffer += chunk
        return self._buffer

    async def event(self) -> tuple[str, Any] | None:
        """Return the type and the JSON data of the next event; ``None`` once the body has ended."""
        while b"\n\n" not in self._buffer:
            chunk = await self._receive()
            if not chunk:
                assert not self._buffer
                return None
            self._buffer += chunk
        raw, _, self._buffer = self._buffer.partition(b"\n\n")
        fields = [line.partition(b": ") for line in raw.split(b"\n")]
        assert all(name in (b"event", b"data") and separator for name, separator, _ in fields)
        kind = next((value for name, _, value in fields if name == b"event"), b"message")
        return kind.decode(), json.loads(b"\n".join(value for name, _, value in fields if name == b"data"))


# Sends a request with a method, a target and header fields, and gives its response; leaving it abandons the request.
_Request = Callable[..., AbstractAsyncContextManager[_Response]]


@attrs.define
class _Served:
    """The feed served over one HTTP version."""

    impl: FeedImpl
    exporter: Exporter
    request: _Request


@asynccontextmanager
async def _h1(port: int, method: bytes, target: bytes, headers: tuple = ()) -> AsyncIterator[_Response]:
    async with (
        AioH1Client(URL(protocol="http", host="127.0.0.1", port=port)) as client,
        await client.request(method, target, ((b"host", b"127.0.0.1"), *headers), end_stream=True) as exchange,
    ):

        async def head() -> tuple[int, dict[bytes, bytes]]:
            response = await exchange.receive_response()
            return response.status, {name.lower(): value for name, value in response.headers}

        yield _Response(head, exchange.receive_data)


def _over_streams(client_type: Any, client_url: URL) -> _Request:
    @asynccontextmanager
    async def request(port: int, method: bytes, target: bytes, headers: tuple = ()) -> AsyncIterator[_Response]:
        fields = ((b":method", method), (b":scheme", b"http"), (b":authority", b"localhost"), (b":path", target))
        async with (
            client_type(client_url.replace(port=port)) as client,
            await client.open_stream((*fields, *headers), end_stream=True) as stream,
        ):

            async def head() -> tuple[int, dict[bytes, bytes]]:
                response = dict(await stream.receive_response())
                return int(response.pop(b":status")), response

            yield _Response(head, stream.receive_data)

    return request


@pytest.fixture(params=["h1", "h2", "h3"])
async def served(request: pytest.FixtureRequest, protocol: TripleProtocol) -> _Served:
    version = request.param
    tls = ""
    if version == "h1":
        send = _h1
    elif version == "h2":
        send = _over_streams(AioH2Client, URL(protocol="tri", host="127.0.0.1", port=0))
    else:
        if importlib.util.find_spec("ngquic") is None:
            pytest.skip("HTTP/3 needs ngquic")
        from dubbo.transport.http.h3.aio import AioH3Client

        tls = _TLS
        parameters = {"ssl-enabled": "true", "ca-cert-file": str(_CERTIFICATES / "localhost-cert.pem")}
        send = _over_streams(AioH3Client, URL(protocol="tri", host="localhost", port=0, parameters=parameters))

    impl = FeedImpl()
    url = URL.parse(f"tri://127.0.0.1:0/test.Feed?{_SETTINGS}&serialization=hessian2{tls}")
    invoker = ServiceInvoker.from_implementation(impl, url)
    exporter = await protocol.export(url, dubbo.get_definition(FeedServicer), invoker)
    port = exporter.url.port
    return _Served(impl, exporter, lambda *args, **kwargs: send(port, *args, **kwargs))


async def test_each_message_is_an_event_the_client_receives_when_it_is_sent(served: _Served) -> None:
    async with served.request(b"GET", b"/feed/paused") as response:
        status, headers = await response.head()

        assert status == 200
        assert (headers[b"content-type"], headers[b"cache-control"]) == (b"text/event-stream", b"no-cache")
        assert b"content-length" not in headers
        # The handler has not returned: it waits to be released.
        assert await response.event() == ("message", {"n": 0})
        served.impl.release.set()
        assert await response.event() == ("message", {"n": 1})
        assert await response.event() is None


async def test_the_attachments_set_before_the_first_message_are_fields_of_the_response(served: _Served) -> None:
    async with served.request(b"GET", b"/feed/paused") as response:
        _, headers = await response.head()
        served.impl.release.set()
        await response.body()

    assert headers[b"served-by"] == b"feed"
    assert b"sent-late" not in headers


async def test_the_response_of_a_stream_carries_the_cors_fields(served: _Served) -> None:
    async with served.request(b"GET", b"/feed/paused", ((b"origin", b"https://a.example"),)) as response:
        _, headers = await response.head()
        served.impl.release.set()
        await response.body()

    assert headers[b"access-control-allow-origin"] == b"*"


async def test_a_failure_before_the_first_message_is_answered_as_that_of_a_unary_method(served: _Served) -> None:
    async with served.request(b"GET", b"/feed/missing") as response:
        status, headers = await response.head()
        body = await response.body()

    assert (status, json.loads(body)) == (404, {"detail": "no such topic"})
    assert (headers[b"content-type"], headers[b"served-by"]) == (b"application/json", b"feed")


@pytest.mark.parametrize(
    ("topic", "error"),
    [
        (b"gone", {"status": 404, "detail": "the topic is gone"}),
        (b"conflict", {"status": 409, "detail": {"order": 7}}),
        (b"crash", {"status": 500, "detail": "Internal Server Error"}),
        (b"large", {"status": 500, "detail": "Internal Server Error"}),
    ],
)
async def test_a_failure_after_the_first_message_is_an_error_event_that_ends_the_response(
    served: _Served, topic, error
) -> None:
    async with served.request(b"GET", b"/feed/" + topic) as response:
        status, _ = await response.head()

        assert status == 200
        assert await response.event() == ("message", {"n": 0})
        assert await response.event() == ("error", error)
        assert await response.event() is None


@pytest.mark.parametrize("topic", [b"silent", b"forever"], ids=["before-the-response", "between-messages"])
async def test_the_handler_is_cancelled_when_the_client_goes_while_it_sends_nothing(served: _Served, topic) -> None:
    async with served.request(b"GET", b"/feed/" + topic):
        await served.impl.started.wait()
        assert not served.impl.cancelled.is_set()

    await served.impl.cancelled.wait()


async def test_a_stream_without_messages_answers_200_with_an_empty_body(served: _Served) -> None:
    async with served.request(b"GET", b"/feed/empty") as response:
        status, headers = await response.head()
        body = await response.body()

    assert (status, headers[b"content-type"], body) == (200, b"text/event-stream", b"")
    assert headers[b"served-by"] == b"feed"


async def test_a_head_request_gets_the_headers_of_the_stream_without_calling_the_method(served: _Served) -> None:
    async with served.request(b"HEAD", b"/feed/paused") as response:
        status, headers = await response.head()
        body = await response.body()

    assert (status, headers[b"content-type"], body) == (200, b"text/event-stream", b"")
    assert b"content-length" not in headers
    assert served.impl.called == 0


async def test_an_unexported_service_lets_its_running_stream_finish(served: _Served) -> None:
    closed = anyio.Event()

    async def close() -> None:
        await served.exporter.aclose()
        closed.set()

    async with served.request(b"GET", b"/feed/paused") as response, anyio.create_task_group() as task_group:
        await response.head()
        assert await response.event() == ("message", {"n": 0})
        task_group.start_soon(close)
        await anyio.wait_all_tasks_blocked()
        assert not closed.is_set()
        served.impl.release.set()

        assert await response.event() == ("message", {"n": 1})
        assert await response.event() is None
        await closed.wait()


@dubbo.service("test.Rooms")
class RoomsServicer(abc.ABC):
    @dubbo.method("Watch")
    @dubbo.get("/v1/{name=rooms/*}:watch", body=None, response_body="number")
    @abc.abstractmethod
    async def watch(self, request: FieldDescriptorProto, events: dubbo.SendStream[FieldDescriptorProto]) -> None: ...


class RoomsImpl(RoomsServicer):
    async def watch(self, request: FieldDescriptorProto, events: dubbo.SendStream[FieldDescriptorProto]) -> None:
        for number in range(request.number):
            await events.send(FieldDescriptorProto(name=request.name, number=number))
        raise RpcError(Status.ABORTED, request.name)


async def test_a_stream_of_protobuf_messages_takes_the_template_query_and_response_body_of_its_route(
    protocol: TripleProtocol,
) -> None:
    url = URL.parse("tri://127.0.0.1:0/test.Rooms?triple.rest.enabled=true")
    invoker = ServiceInvoker.from_implementation(RoomsImpl(), url)
    port = (await protocol.export(url, dubbo.get_definition(RoomsServicer), invoker)).url.port

    async with _h1(port, b"GET", b"/v1/rooms/7:watch?number=2") as response:
        status, _ = await response.head()
        events = [await response.event() for _ in range(4)]

    assert status == 200
    assert events == [("message", 0), ("message", 1), ("error", {"status": 409, "detail": "rooms/7"}), None]


async def test_a_streaming_method_without_a_route_is_called_over_grpc_alone(
    served: _Served, protocol: TripleProtocol
) -> None:
    async with served.request(b"GET", b"/test.Feed/tail?topic=a") as response:
        status, _ = await response.head()
        detail = json.loads(await response.body())["detail"]

    assert status == 501
    assert "a server-streaming one on a route it declares" in detail
    if not served.exporter.url.parameters.get("ssl-enabled"):
        url = URL.parse(f"tri://127.0.0.1:{served.exporter.url.port}/test.Feed?serialization=hessian2")
        feed = proxy(Feed, (await protocol.refer(url, dubbo.get_definition(Feed))).invoke)
        async with feed.tail("a") as events:
            assert [event async for event in events] == [{"n": 0}]


@pytest.mark.parametrize(
    ("content_types", "status"),
    [("application/grpc%2Bproto,application/json", 200), ("application/grpc%2Bproto", 415)],
    ids=["with-json", "without-json"],
)
async def test_the_routes_of_a_stream_are_served_when_the_content_types_name_json(
    protocol: TripleProtocol, content_types: str, status: int
) -> None:
    url = URL.parse(f"tri://127.0.0.1:0/test.Rooms?triple.rest.enabled=true&tri.content-types={content_types}")
    invoker = ServiceInvoker.from_implementation(RoomsImpl(), url)
    exporter = await protocol.export(url, dubbo.get_definition(RoomsServicer), invoker)

    async with _h1(exporter.url.port, b"GET", b"/v1/rooms/7:watch?number=1") as response:
        assert (await response.head())[0] == status

    # Callers choose among the published content types, none of which carries a stream as JSON.
    assert "json" not in exporter.url.parameters["tri.content-types"]
