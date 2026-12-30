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
import errno
import socket
import ssl
import sys
from pathlib import Path

import anyio
import pytest

from dubbo.extension import extensions
from dubbo.transport.http import HttpServer
from dubbo.transport.http.aio import AioHttpServer
from dubbo.transport.http.h1.aio import AioH1Client
from dubbo.transport.http.h2.aio import AioH2Client
from dubbo.url import URL

pytestmark = pytest.mark.anyio

_CERTIFICATES = Path(__file__).resolve().parents[4] / "certificates"
_SERVER_TLS = {
    "ssl-enabled": "true",
    "tls-cert-file": str(_CERTIFICATES / "localhost-cert.pem"),
    "tls-key-file": str(_CERTIFICATES / "localhost-key.pem"),
}
_CLIENT_TLS = {"ssl-enabled": "true", "ca-cert-file": str(_CERTIFICATES / "localhost-cert.pem")}
_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
_H1_REQUEST = b"GET / HTTP/1.1\r\nHost: a\r\n\r\n"
_H2_REQUEST = ((b":method", b"GET"), (b":scheme", b"http"), (b":authority", b"a"), (b":path", b"/"))


def url(port: int = 0, *, host: str = "127.0.0.1", tls: dict[str, str] | None = None, **parameters: str) -> URL:
    """Underscores in parameter names stand for hyphens."""
    return URL(
        protocol="tri",
        host=host,
        port=port,
        parameters=(tls or {}) | {name.replace("_", "-"): value for name, value in parameters.items()},
    )


async def h1_ok(exchange) -> None:
    await exchange.send_response(200, ((b"content-length", b"2"),))
    await exchange.send_data(b"h1", end_stream=True)


async def h2_ok(stream) -> None:
    await stream.send_response(((b":status", b"200"),))
    await stream.send_data(b"h2", end_stream=True)


async def h1_get(port: int, tls: dict[str, str] | None = None):
    async with (
        AioH1Client(url(port, host="localhost", tls=tls)) as client,
        await client.request(b"GET", b"/", ((b"host", b"a"),), end_stream=True) as exchange,
    ):
        response = await exchange.receive_response()
        body = await exchange.receive_data_exactly(2)
        return response, body


async def h2_get(port: int, tls: dict[str, str] | None = None):
    request = ((b":method", b"GET"), (b":scheme", b"https" if tls else b"http"), *_H2_REQUEST[2:])
    async with AioH2Client(url(port, host="localhost", tls=tls)) as client:
        stream = await client.open_stream(request, end_stream=True)
        async with stream:
            response = await stream.receive_response()
            body = await stream.receive_data_exactly(2)
            return response, body


async def raw(port: int, data: bytes, *, tls: ssl.SSLContext | None = None):
    reader, writer = await asyncio.open_connection(
        "127.0.0.1", port, ssl=tls, server_hostname="localhost" if tls else None
    )
    writer.write(data)
    await writer.drain()
    return reader, writer


def test_aio_is_the_default_server() -> None:
    assert extensions.get(HttpServer, None) is AioHttpServer


def test_a_server_needs_a_handler() -> None:
    with pytest.raises(ValueError, match="at least one HTTP version"):
        AioHttpServer(url())


@pytest.mark.parametrize("address", [{"host": "127.0.0.1"}, {}], ids=["no-port", "no-address"])
def test_a_server_needs_a_host_and_a_port(address) -> None:
    with pytest.raises(ValueError, match="needs a host and a port"):
        AioHttpServer(URL(protocol="tri", **address), h1=h1_ok)


async def test_http1_and_prior_knowledge_http2_share_a_cleartext_port() -> None:
    async with AioHttpServer(url(), h1=h1_ok, h2=h2_ok) as server:
        port = server.address[1]
        response, body = await h1_get(port)
        assert (response.status, body) == (200, b"h1")
        response, body = await h2_get(port)
        assert ((b":status", b"200") in response, body) == (True, b"h2")


async def test_alpn_chooses_the_version_over_tls() -> None:
    async with AioHttpServer(url(tls=_SERVER_TLS), h1=h1_ok, h2=h2_ok) as server:
        port = server.address[1]
        response, body = await h1_get(port, _CLIENT_TLS)
        assert (response.status, body) == (200, b"h1")
        response, body = await h2_get(port, _CLIENT_TLS)
        assert ((b":status", b"200") in response, body) == (True, b"h2")


@pytest.mark.parametrize(("data", "answer"), [(_PREFACE, b"HTTP/1.1 400 "), (_H1_REQUEST, b"HTTP/1.1 200 ")])
async def test_a_tls_connection_without_alpn_gets_http1_whatever_its_first_bytes(data, answer) -> None:
    context = ssl.create_default_context(cafile=_CERTIFICATES / "localhost-cert.pem")
    async with AioHttpServer(url(tls=_SERVER_TLS), h1=h1_ok, h2=h2_ok) as server:
        reader, writer = await raw(server.address[1], data, tls=context)
        assert writer.get_extra_info("ssl_object").selected_alpn_protocol() is None
        assert await reader.readexactly(len(answer)) == answer
        writer.close()


async def test_the_bytes_read_to_choose_reach_the_chosen_version() -> None:
    received = []

    async def handler(exchange) -> None:
        received.append(await exchange.receive_data_exactly(5))
        await h1_ok(exchange)

    async with AioHttpServer(url(), h1=handler, h2=h2_ok) as server:
        # "POST" shares its first byte with the preface; the request arrives a byte at a time.
        request = b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 5\r\n\r\nhello"
        reader, writer = await raw(server.address[1], request[:1])
        for byte in request[1:]:
            await asyncio.sleep(0)
            writer.write(bytes((byte,)))
        assert (await reader.readuntil(b"h1")).startswith(b"HTTP/1.1 200 ")
        assert received == [b"hello"]
        writer.close()


async def test_a_peer_that_stops_partway_through_the_preface_is_closed_without_an_answer() -> None:
    async with AioHttpServer(url(), h1=h1_ok, h2=h2_ok) as server:
        reader, writer = await raw(server.address[1], _PREFACE[:10])
        writer.write_eof()
        assert await reader.read() == b""
        writer.close()


@pytest.mark.memory_network
async def test_a_connection_slow_to_choose_closes_after_the_timeouts() -> None:
    async with AioHttpServer(url(idle_timeout="1000", request_header_timeout="100"), h1=h1_ok, h2=h2_ok) as server:
        port = server.address[1]
        started = anyio.current_time()
        silent_reader, silent_writer = await raw(port, b"")
        slow_reader, slow_writer = await raw(port, _PREFACE[:10])
        # The preface has begun, so it gets the time of a request head.
        assert await slow_reader.read() == b""
        assert anyio.current_time() - started == pytest.approx(0.1)
        assert await silent_reader.read() == b""
        assert anyio.current_time() - started == pytest.approx(1)
        silent_writer.close()
        slow_writer.close()


async def test_a_preface_that_arrives_in_pieces_is_taken_for_http2() -> None:
    async with AioHttpServer(url(), h1=h1_ok, h2=h2_ok) as server:
        reader, writer = await raw(server.address[1], b"")
        for piece in (_PREFACE[:5], _PREFACE[5:10], _PREFACE[10:]):
            writer.write(piece)
            await writer.drain()
            await anyio.sleep(0.01)
        with anyio.fail_after(5):
            header = await reader.readexactly(9)
        writer.close()
    # The first frame of an HTTP/2 server is its SETTINGS.
    assert header[3] == 0x04


async def test_a_connection_may_stay_silent_when_the_idle_timeout_is_off() -> None:
    async with AioHttpServer(url(idle_timeout="0"), h1=h1_ok, h2=h2_ok) as server:
        reader, writer = await raw(server.address[1], b"")
        await anyio.sleep(5)
        assert not reader.at_eof()
        writer.write(_H1_REQUEST)
        with anyio.fail_after(5):
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200 ")
        writer.close()


@pytest.mark.parametrize(
    ("handlers", "tls"),
    [({"h2": h2_ok}, False), ({"h2": h2_ok}, True), ({"h1": h1_ok, "h2": h2_ok}, True)],
    ids=["http2-alone", "http2-alone-over-tls", "http2-by-alpn-beside-http1"],
)
@pytest.mark.memory_network
async def test_an_http2_connection_slow_to_send_its_preface_closes_after_the_timeouts(handlers, tls) -> None:
    context = None
    if tls:
        context = ssl.create_default_context(cafile=_CERTIFICATES / "localhost-cert.pem")
        context.set_alpn_protocols(["h2"])
    address = url(idle_timeout="1000", request_header_timeout="100", tls=_SERVER_TLS if tls else None)
    async with AioHttpServer(address, **handlers) as server:
        port = server.address[1]
        silent_reader, silent_writer = await raw(port, b"", tls=context)
        slow_reader, slow_writer = await raw(port, _PREFACE[:10], tls=context)
        started = anyio.current_time()
        # Nothing but HTTP/2 can follow, so the whole preface has the time of the first bytes.
        with contextlib.suppress(ConnectionResetError):
            await slow_reader.read()
        assert anyio.current_time() - started == pytest.approx(1)
        with contextlib.suppress(ConnectionResetError):
            await silent_reader.read()
        assert anyio.current_time() - started == pytest.approx(1)
        silent_writer.close()
        slow_writer.close()


async def test_a_client_that_sends_the_magic_of_the_preface_but_no_settings_is_closed_after_the_header_timeout(
    on_time,
) -> None:
    async with AioHttpServer(url(idle_timeout="5000", request_header_timeout="100"), h1=h1_ok, h2=h2_ok) as server:
        reader, writer = await raw(server.address[1], _PREFACE)
        started = anyio.current_time()
        with anyio.fail_after(2), contextlib.suppress(ConnectionResetError):
            await reader.read()
        elapsed = anyio.current_time() - started
        writer.close()

    on_time(elapsed, 0.1)


async def test_closing_the_server_closes_the_connections_still_choosing() -> None:
    server = AioHttpServer(url(), h1=h1_ok, h2=h2_ok)
    async with server:
        reader, writer = await raw(server.address[1], _PREFACE[:10])
        await asyncio.sleep(0.01)
        assert server._detecting
    with anyio.fail_after(1):
        assert await reader.read() == b""
    writer.close()


async def test_a_server_serving_only_http2_over_tls_still_requires_alpn() -> None:
    context = ssl.create_default_context(cafile=_CERTIFICATES / "localhost-cert.pem")
    async with AioHttpServer(url(tls=_SERVER_TLS), h2=h2_ok) as server:
        reader, writer = await raw(server.address[1], _PREFACE, tls=context)
        # Closing with the preface unread may reset the connection rather than end it.
        with anyio.fail_after(1), contextlib.suppress(ConnectionResetError):
            assert await reader.read() == b""
        writer.close()


async def test_an_http1_connection_made_after_a_shutdown_announcement_is_served() -> None:
    started = anyio.Event()
    release = anyio.Event()

    async def handler(exchange) -> None:
        if exchange.request.target == b"/slow":
            started.set()
            await release.wait()
        await h1_ok(exchange)

    async with AioHttpServer(url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"GET /slow HTTP/1.1\r\nHost: a\r\n\r\n")
        await started.wait()
        server.announce_shutdown()
        # A connection made while the one it found still answers is served.
        response, body = await h1_get(server.address[1])
        assert (response.status, body) == (200, b"h1")
        release.set()
        answer = await reader.read()
        assert b"connection: close" in answer.lower()
        writer.close()


async def test_http3_shares_the_port_and_http1_and_http2_responses_announce_it() -> None:
    pytest.importorskip("ngquic")
    from dubbo.transport.http.h3.aio import AioH3Client

    async def h3_ok(stream) -> None:
        await stream.send_response(((b":status", b"200"),))
        await stream.send_data(b"h3", end_stream=True)

    async def h1_own(exchange) -> None:
        await exchange.send_response(200, ((b"content-length", b"0"), (b"Alt-Svc", b"clear")), end_stream=True)

    async with AioHttpServer(url(tls=_SERVER_TLS), h1=h1_ok, h2=h2_ok, h3=h3_ok) as server:
        port = server.address[1]
        alt_svc = (b"alt-svc", b'h3=":%d"' % port)

        h1_response, _ = await h1_get(port, _CLIENT_TLS)
        assert alt_svc in h1_response.headers
        h2_response, _ = await h2_get(port, _CLIENT_TLS)
        assert alt_svc in h2_response

        request = ((b":method", b"GET"), (b":scheme", b"https"), (b":authority", b"localhost"), (b":path", b"/"))
        async with AioH3Client(url(port, host="localhost", tls=_CLIENT_TLS)) as client:
            stream = await client.open_stream(request, end_stream=True)
            async with stream:
                response = await stream.receive_response()
                assert (b":status", b"200") in response
                assert all(name != b"alt-svc" for name, _ in response)
                assert await stream.receive_data_exactly(2) == b"h3"

    async with (
        AioHttpServer(url(tls=_SERVER_TLS), h1=h1_own, h3=h3_ok) as server,
        AioH1Client(url(server.address[1], host="localhost", tls=_CLIENT_TLS)) as client,
        await client.request(b"GET", b"/", ((b"host", b"a"),), end_stream=True) as exchange,
    ):
        response = await exchange.receive_response()
        assert [value for name, value in response.headers if name.lower() == b"alt-svc"] == [b"clear"]


async def test_http3_reads_a_parameter_of_its_own_before_the_shared_one() -> None:
    pytest.importorskip("ngquic")
    from dubbo.transport.http.h3.aio import AioH3Client

    async def h3_ok(stream) -> None:
        await stream.send_response(((b":status", b"200"),), end_stream=True)

    tls = _SERVER_TLS | {"http3.max-header-list-size": "20000"}
    async with AioHttpServer(url(tls=tls, max_header_list_size="10000"), h2=h2_ok, h3=h3_ok) as server:
        port = server.address[1]
        async with AioH2Client(url(port, host="localhost", tls=_CLIENT_TLS)) as client:
            stream = await client.open_stream(_H2_REQUEST, end_stream=True)
            async with stream:
                await stream.receive_response()
                assert stream.remote_settings.max_header_list_size == 10000

        request = ((b":method", b"GET"), (b":scheme", b"https"), (b":authority", b"localhost"), (b":path", b"/"))
        async with AioH3Client(url(port, host="localhost", tls=_CLIENT_TLS)) as client:
            stream = await client.open_stream(request, end_stream=True)
            async with stream:
                await stream.receive_response()
                assert stream.remote_settings is not None
                assert stream.remote_settings.max_field_section_size == 20000


@pytest.mark.parametrize(
    "refusal",
    [
        OSError(errno.EADDRINUSE, "address already in use"),
        PermissionError(errno.EACCES, "forbidden"),
        # WSAEACCES, as Windows refuses a port in a range it reserves.
        PermissionError(10013, "forbidden"),
    ],
    ids=["taken", "reserved", "reserved-on-windows"],
)
async def test_an_ephemeral_port_taken_for_udp_is_tried_again_outside_the_range_around_it(monkeypatch, refusal) -> None:
    pytest.importorskip("ngquic")
    from dubbo.transport.http.h3.aio.server import AioH3Connections

    async def h3_ok(stream) -> None:
        await stream.send_response(((b":status", b"200"),), end_stream=True)

    bind = AioH3Connections.bind
    taken: list[int] = []

    # Refuses the first port and the 100 after it, as Windows reserves a range of ports.
    async def bind_outside_the_range(self, host, port):
        if not taken:
            taken.append(port)
        if taken[0] <= port < taken[0] + 100:
            raise refusal
        return await bind(self, host, port)

    monkeypatch.setattr(AioH3Connections, "bind", bind_outside_the_range)
    async with AioHttpServer(url(tls=_SERVER_TLS), h2=h2_ok, h3=h3_ok) as server:
        assert not taken[0] <= server.address[1] < taken[0] + 100
        response, _ = await h2_get(server.address[1], _CLIENT_TLS)
        assert (b"alt-svc", b'h3=":%d"' % server.address[1]) in response


async def test_a_server_whose_fixed_port_is_taken_for_udp_fails_to_start_and_frees_its_tcp_port(
    free_tcp_port_factory,
) -> None:
    pytest.importorskip("ngquic")

    async def h3_ok(stream) -> None:
        await stream.send_response(((b":status", b"200"),), end_stream=True)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as taken:
        # Windows can reserve different ranges for TCP and UDP. The TCP bind must succeed before UDP fails.
        for attempt in range(8):
            port = free_tcp_port_factory(socket.AF_INET)
            try:
                taken.bind(("127.0.0.1", port))
                break
            except OSError as error:
                if not (error.errno == errno.EADDRINUSE or isinstance(error, PermissionError)) or attempt == 7:
                    raise

        with pytest.raises(OSError) as raised:  # noqa: PT011 - the system words the refusal
            async with AioHttpServer(url(port, tls=_SERVER_TLS), h2=h2_ok, h3=h3_ok):
                raise AssertionError("the server started")
        assert raised.value.errno == errno.EADDRINUSE
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", port))


async def test_closing_an_http3_only_server_under_cancellation_stops_it_at_once() -> None:
    pytest.importorskip("ngquic")

    async def h3_ok(stream) -> None:
        await stream.send_response(((b":status", b"200"),), end_stream=True)

    with anyio.CancelScope() as scope:
        async with AioHttpServer(url(tls=_SERVER_TLS), h3=h3_ok):
            scope.cancel()
            await anyio.sleep_forever()
    assert scope.cancelled_caught


async def test_http3_needs_tls() -> None:
    pytest.importorskip("ngquic")
    with pytest.raises(ValueError, match="HTTP/3 runs over TLS"):
        AioHttpServer(url(), h3=h2_ok)


@pytest.mark.skipif(sys.platform == "win32", reason="the sweep does not settle on the proactor event loop of Windows")
async def test_closing_the_server_with_requests_in_flight_leaves_nothing_open_whenever_cancelled(
    cancel_at_every_step,
) -> None:
    ports: list[int] = []
    entered: list[str] = []
    finished: list[str] = []
    release = anyio.Event()
    both_started = anyio.Event()

    async def hold(version: str) -> None:
        entered.append(version)
        both_started.set() if len(entered) == 2 else None
        try:
            await release.wait()
        finally:
            finished.append(version)

    async def h1_hold(exchange) -> None:
        await hold("h1")

    async def h2_hold(stream) -> None:
        await hold("h2")

    async def run() -> None:
        ports.clear(), entered.clear(), finished.clear()
        async with AioHttpServer(url(shutwait="200"), h1=h1_hold, h2=h2_hold) as server:
            port = server.address[1]
            ports.append(port)
            writers: list[asyncio.StreamWriter] = []

            async def connect(data: bytes) -> None:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writers.append(writer)
                writer.write(data)

            try:
                await connect(_H1_REQUEST)
                # A connection still choosing its version, which the close drops.
                await connect(_PREFACE[:10])
                async with AioH2Client(url(port)) as client:
                    stream = await client.open_stream(_H2_REQUEST, end_stream=True)
                    async with stream:
                        await both_started.wait()
                        # The close waits out the shutwait of the handlers, then cancels them.
                        await server.aclose()
            finally:
                for writer in writers:
                    writer.close()

    async def check(completed: bool) -> None:
        # A handler that began ends once the server is closed.
        assert sorted(finished) == sorted(entered)
        for port in ports:
            with pytest.raises(OSError, match="All connection attempts failed"):
                await anyio.connect_tcp("127.0.0.1", port)

    await cancel_at_every_step(run, check)
