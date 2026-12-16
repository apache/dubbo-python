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
import sys
from contextlib import ExitStack
from pathlib import Path

import anyio
import httpx
import pytest

import dubbo.utils.async_ as async_module
from dubbo.transport.http.aio import AioHttpServer
from dubbo.transport.http.h1 import H1ConnectionError, H1ExchangeError
from dubbo.transport.http.h1.aio import AioH1Client
from dubbo.url import URL

pytestmark = pytest.mark.anyio

HOST = (b"host", b"127.0.0.1")


async def read_body(exchange) -> bytes:
    body = bytearray()
    while chunk := await exchange.receive_data():
        body += chunk
    return bytes(body)


async def close(writer: asyncio.StreamWriter) -> None:
    """Close ``writer`` and wait until its transport has gone."""
    writer.close()
    with contextlib.suppress(ConnectionError):
        await writer.wait_closed()


async def echo(exchange) -> None:
    """Answer with the request method, target and body."""
    request = exchange.request
    body = await read_body(exchange)
    await exchange.send_response(200, ((b"content-type", b"text/plain"),))
    await exchange.send_data(request.method + b" " + request.target + b" " + body, end_stream=True)


async def raw(port: int, data: bytes) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    return reader, writer


async def test_an_exchange_carries_a_request_and_its_response_and_the_connection_is_reused(h1_url) -> None:
    peers = []

    async def handler(exchange) -> None:
        peers.append(exchange.peer)
        assert not exchange.tls
        await echo(exchange)

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        for index in range(3):
            headers = (HOST, (b"content-length", b"5"))
            async with await client.request(b"POST", b"/echo?%d" % index, headers) as exchange:
                await exchange.send_data(b"hello", end_stream=True)
                response = await exchange.receive_response()
                assert response.status == 200
                assert response.http_version == b"1.1"
                assert (b"content-type", b"text/plain") in response.headers
                assert await read_body(exchange) == b"POST /echo?%d hello" % index
                assert await exchange.receive_trailers() == ()
    # One connection carried every exchange.
    assert len(set(peers)) == 1


async def test_aborting_a_completed_exchange_leaves_the_next_one_on_its_connection(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server, AioH1Client(h1_url(server.address[1])) as client:
        headers = (HOST, (b"content-length", b"1"))
        first = await client.request(b"POST", b"/1", headers)
        await first.send_data(b"a", end_stream=True)
        await first.receive_response()
        assert await read_body(first) == b"POST /1 a"
        async with await client.request(b"POST", b"/2", headers) as second:
            await first.abort()
            await second.send_data(b"b", end_stream=True)
            assert (await second.receive_response()).status == 200
            assert await read_body(second) == b"POST /2 b"


async def test_a_body_read_to_its_last_byte_leaves_the_connection_reusable(h1_url) -> None:
    peers = set()

    async def handler(exchange) -> None:
        peers.add(exchange.peer)
        # The end of each body is never asked for, by the server or by the client.
        assert await exchange.receive_data_exactly(2) == b"hi"
        await exchange.send_response(200, ((b"content-length", b"5"),))
        await exchange.send_data(b"hello", end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        for _ in range(3):
            headers = (HOST, (b"content-length", b"2"))
            async with await client.request(b"POST", b"/", headers) as exchange:
                await exchange.send_data(b"hi", end_stream=True)
                await exchange.receive_response()
                assert await exchange.receive_data_exactly(5) == b"hello"
    assert len(peers) == 1


async def test_httpx_reaches_the_server_with_fixed_and_chunked_bodies(h1_url) -> None:
    async def handler(exchange) -> None:
        body = await read_body(exchange)
        if exchange.request.target == b"/fixed":
            await exchange.send_response(200, ((b"content-length", b"%d" % len(body)),))
        else:
            await exchange.send_response(201)
        await exchange.send_data(body, end_stream=True)

    payload = bytes(range(256)) * 8192  # 2 MiB
    async with AioHttpServer(h1_url(), h1=handler) as server, httpx.AsyncClient() as client:
        base = f"http://127.0.0.1:{server.address[1]}"
        fixed = await client.post(f"{base}/fixed", content=payload)
        assert fixed.status_code == 200
        assert fixed.content == payload
        assert "transfer-encoding" not in fixed.headers

        async def stream():
            for offset in range(0, len(payload), 100_000):
                yield payload[offset : offset + 100_000]

        chunked = await client.post(f"{base}/chunked", content=stream())
        assert chunked.status_code == 201
        assert chunked.headers["transfer-encoding"] == "chunked"
        assert chunked.content == payload


async def test_an_http_1_0_response_ends_with_the_connection(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server:
        reader, writer = await raw(server.address[1], b"GET /old HTTP/1.0\r\n\r\n")
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert b"connection: close" in answer.lower()
    assert answer.endswith(b"\r\n\r\nGET /old ")


async def test_pipelined_requests_are_answered_in_order(h1_url) -> None:
    requests = b"".join(b"GET /%d HTTP/1.1\r\nHost: a\r\n\r\n" % index for index in range(3))
    async with AioHttpServer(h1_url(), h1=echo) as server:
        reader, writer = await raw(
            server.address[1], requests + b"GET /last HTTP/1.1\r\nHost: a\r\nConnection: close\r\n\r\n"
        )
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()
    assert answer.count(b"HTTP/1.1 200 ") == 4
    positions = [answer.index(body) for body in (b"GET /0 ", b"GET /1 ", b"GET /2 ", b"GET /last ")]
    assert positions == sorted(positions)


async def test_a_peer_pipelining_requests_and_reading_nothing_holds_the_server_to_a_bounded_number_of_them(
    h1_url,
) -> None:
    handled = 0
    body = b"x" * 64 * 1024

    async def handler(exchange) -> None:
        nonlocal handled
        handled += 1
        await exchange.send_response(200, ((b"content-length", b"%d" % len(body)),))
        await exchange.send_data(body, end_stream=True)

    requests = 1000
    async with AioHttpServer(h1_url(), h1=handler) as server:
        loop = asyncio.get_running_loop()
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.setblocking(False)
            await loop.sock_connect(sock, ("127.0.0.1", server.address[1]))
            await loop.sock_sendall(sock, b"GET / HTTP/1.1\r\nHost: a\r\n\r\n" * requests)

            # The responses, 64 MiB in all, wait for a peer that never reads them.
            await anyio.sleep(1)

    assert 0 < handled < requests // 2


async def test_a_request_that_expects_100_continue_gets_it_once_the_body_is_read(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server:
        head = b"POST /up HTTP/1.1\r\nHost: a\r\nContent-Length: 4\r\nExpect: 100-continue\r\n\r\n"
        reader, writer = await raw(server.address[1], head)
        with anyio.fail_after(5):
            assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 100 Continue\r\n\r\n"
            writer.write(b"data")
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200 ")
        writer.close()


async def test_interim_responses_arrive_in_order_before_the_final_one(h1_url) -> None:
    async def handler(exchange) -> None:
        await exchange.send_informational(103, ((b"link", b"</style.css>; rel=preload"),), reason=b"Early Hints")
        with pytest.raises(H1ExchangeError, match="switch_protocols"):
            await exchange.send_informational(101)
        await exchange.send_response(200, ((b"content-length", b"2"),), reason=b"OK")
        await exchange.send_data(b"ok", end_stream=True)
        with pytest.raises(H1ExchangeError, match="already sent"):
            await exchange.send_informational(100)

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        with pytest.raises(H1ExchangeError, match="final response was not received"):
            await exchange.receive_data()
        hints = await exchange.receive_response()
        assert (hints.status, hints.reason) == (103, b"Early Hints")
        assert hints.headers == ((b"link", b"</style.css>; rel=preload"),)
        final = await exchange.receive_response()
        assert (final.status, final.reason) == (200, b"OK")
        assert await read_body(exchange) == b"ok"
        with pytest.raises(H1ExchangeError, match="already received"):
            await exchange.receive_response()


async def test_an_http_1_0_client_receives_no_interim_response(h1_url) -> None:
    refused = []

    async def handler(exchange) -> None:
        with pytest.raises(H1ExchangeError, match=r"HTTP/1\.0"):
            await exchange.send_informational(103)
        refused.append(True)
        await exchange.send_response(204, end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"GET / HTTP/1.0\r\n\r\n")
        with anyio.fail_after(5):
            assert (await reader.read()).startswith(b"HTTP/1.1 204 ")
        writer.close()
    assert refused == [True]


async def test_chunked_bodies_carry_trailers_both_ways(h1_url) -> None:
    async def handler(exchange) -> None:
        body = await read_body(exchange)
        trailers = await exchange.receive_trailers()
        await exchange.send_response(200, ((b"transfer-encoding", b"chunked"),))
        await exchange.send_data(body)
        await exchange.send_trailers(((b"x-echo", dict(trailers)[b"x-sum"]),))

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        # TE is hop-by-hop, so Connection names it, RFC 9110 section 10.1.4.
        headers = (HOST, (b"transfer-encoding", b"chunked"), (b"te", b"trailers"), (b"connection", b"te"))
        async with await client.request(b"POST", b"/", headers) as exchange:
            await exchange.send_data(b"one ")
            await exchange.send_data(b"two")
            await exchange.send_trailers(((b"x-sum", b"42"),))
            await exchange.receive_response()
            assert await read_body(exchange) == b"one two"
            assert await exchange.receive_trailers() == ((b"x-echo", b"42"),)


async def test_trailers_need_a_chunked_message(h1_url) -> None:
    async def handler(exchange) -> None:
        await exchange.send_response(200, ((b"content-length", b"2"),))
        await exchange.send_data(b"ok")
        with pytest.raises(H1ExchangeError, match="chunked"):
            await exchange.send_trailers(((b"x", b"1"),))
        await exchange.end()

    async with AioHttpServer(h1_url(), h1=handler) as server, httpx.AsyncClient() as client:
        response = await client.get(f"http://127.0.0.1:{server.address[1]}/")
        assert response.content == b"ok"


@pytest.mark.parametrize(
    ("request_bytes", "parameters", "status"),
    [
        (b"GET / HTTP/1.1\r\n\r\n", {}, b"400"),
        (b"GET / HTTP/1.1\r\nHost: a\r\nX-Big: " + b"y" * 4096 + b"\r\n\r\n", {"max_header_list_size": "1024"}, b"431"),
    ],
    ids=["missing-host", "head-too-large"],
)
async def test_a_request_that_breaks_the_protocol_is_answered_and_its_connection_closed(
    request_bytes, parameters, status, h1_url
) -> None:
    async with AioHttpServer(h1_url(**parameters), h1=echo) as server:
        reader, writer = await raw(server.address[1], request_bytes)
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()
    assert answer.startswith(b"HTTP/1.1 " + status + b" ")


async def test_a_failed_handler_closes_only_its_connection(h1_url, caplog) -> None:
    async def handler(exchange) -> None:
        if exchange.request.target == b"/fail":
            raise RuntimeError("handler failed")
        await echo(exchange)

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        async with await client.request(b"GET", b"/fail", (HOST,), end_stream=True) as exchange:
            with pytest.raises(H1ConnectionError):
                await exchange.receive_response()
        async with await client.request(b"GET", b"/ok", (HOST,), end_stream=True) as exchange:
            assert (await exchange.receive_response()).status == 200
    assert "handler failed" in caplog.text


async def test_a_response_before_the_whole_request_closes_the_connection_after_it(h1_url) -> None:
    async def handler(exchange) -> None:
        await exchange.send_response(413, ((b"content-length", b"0"),), end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 1000\r\n\r\npart")
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()
    assert answer.startswith(b"HTTP/1.1 413 ")
    assert b"connection: close" in answer.lower()


async def test_a_response_before_a_request_body_the_server_never_reads_reaches_the_client_whole(h1_url) -> None:
    async def handler(exchange) -> None:
        await exchange.send_response(413, ((b"content-length", b"0"),), end_stream=True)

    # More than one read takes, so that some of it is unread when the handler returns.
    request = b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 200000\r\n\r\n" + bytes(200000)
    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], request)
        with anyio.fail_after(5):
            await writer.drain()
            answer = await reader.read()
        writer.close()

    assert answer.startswith(b"HTTP/1.1 413 ")


async def test_a_client_that_never_ends_its_request_is_closed_two_seconds_after_the_response(h1_url, on_time) -> None:
    async def handler(exchange) -> None:
        await exchange.send_response(413, ((b"content-length", b"0"),), end_stream=True)

    async def send_on() -> None:
        while True:
            writer.write(b"c")
            await writer.drain()
            await anyio.sleep(0.01)

    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 9\r\n\r\nab")
        with anyio.fail_after(5):
            assert (await reader.read()).startswith(b"HTTP/1.1 413 ")
            started = anyio.current_time()
            with pytest.raises(ConnectionError):
                await send_on()
        writer.close()

    on_time(anyio.current_time() - started, 2)


@pytest.mark.memory_network
async def test_a_request_body_may_take_longer_than_the_timeout_between_its_parts(h1_url) -> None:
    async with AioHttpServer(h1_url(request_body_timeout="100"), h1=echo) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 4\r\n\r\n")
        started = anyio.current_time()
        for part in (b"a", b"b", b"c", b"d"):
            await anyio.sleep(0.06)
            writer.write(part)
        # The whole chunked answer, which may arrive in several reads.
        answer = await reader.readuntil(b"0\r\n\r\n")
        answered = anyio.current_time() - started
        writer.close()

    assert answer.startswith(b"HTTP/1.1 200 ")
    assert b"POST / abcd" in answer
    # The answer follows the last part at once.
    assert answered == pytest.approx(0.24)


async def test_a_connection_option_that_only_contains_close_still_gets_close(h1_url) -> None:
    async def handler(exchange) -> None:
        headers = ((b"content-length", b"0"), (b"connection", b"x-close-reason"))
        await exchange.send_response(413, headers, end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 1000\r\n\r\npart")
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()
    assert b"connection: x-close-reason, close" in answer.lower()


async def test_ending_the_response_to_connect_closes_the_tunnel_at_once(h1_url) -> None:
    answered = anyio.Event()

    async def handler(exchange) -> None:
        await exchange.send_response(200, end_stream=True)
        answered.set()

    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(
            server.address[1], b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n"
        )
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert answered.is_set()


async def test_a_client_that_goes_away_cancels_its_handler(h1_url) -> None:
    started = anyio.Event()
    cancelled = anyio.Event()

    async def handler(exchange) -> None:
        started.set()
        with ExitStack() as stack:
            stack.callback(cancelled.set)
            await anyio.sleep_forever()

    async with AioHttpServer(h1_url(), h1=handler) as server:
        _, writer = await raw(server.address[1], b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
        with anyio.fail_after(5):
            await started.wait()
            writer.close()
            await cancelled.wait()


async def test_an_idle_connection_closes_after_its_timeout(h1_url) -> None:
    async with AioHttpServer(h1_url(idle_timeout="100"), h1=echo) as server:
        reader, writer = await raw(server.address[1], b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()
    # The response arrived, then the connection closed while it waited for the next request.
    assert answer.startswith(b"HTTP/1.1 200 ")


async def test_a_request_head_that_arrives_too_slowly_closes_the_connection(h1_url) -> None:
    async with AioHttpServer(h1_url(request_header_timeout="100"), h1=echo) as server:
        reader, writer = await raw(server.address[1], b"GET / HTTP/1.1\r\nHo")
        with anyio.fail_after(5):
            assert await reader.read() == b""
        writer.close()


async def test_a_request_body_that_arrives_too_slowly_is_answered_408_and_closes_the_connection(h1_url) -> None:
    failures = []

    async def handler(exchange) -> None:
        try:
            await read_body(exchange)
        except H1ConnectionError as error:
            failures.append(error.status)
            raise

    async with AioHttpServer(h1_url(request_body_timeout="100"), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 9\r\n\r\nab")
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()

    assert answer.startswith(b"HTTP/1.1 408 ")
    assert failures == [408]


async def test_a_request_body_that_breaks_the_protocol_is_answered_400_and_closes_the_connection(h1_url) -> None:
    async def handler(exchange) -> None:
        with pytest.raises(H1ConnectionError) as raised:
            await read_body(exchange)
        assert raised.value.status == 400
        raise raised.value

    async with AioHttpServer(h1_url(), h1=handler) as server:
        request = b"POST / HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\nab\r\n"
        reader, writer = await raw(server.address[1], request)
        with anyio.fail_after(5):
            answer = await reader.read()
        writer.close()

    assert answer.startswith(b"HTTP/1.1 400 ")


async def test_an_upgrade_hands_the_connection_to_a_tunnel_both_sides(h1_url) -> None:
    async def handler(exchange) -> None:
        tunnel = await exchange.switch_protocols(((b"upgrade", b"echo"), (b"connection", b"upgrade")))
        with pytest.raises(H1ExchangeError, match="already taken"):
            await exchange.tunnel()
        async with tunnel:
            while data := await tunnel.receive():
                await tunnel.send(data.upper())

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        headers = (HOST, (b"connection", b"upgrade"), (b"upgrade", b"echo"))
        async with await client.request(b"GET", b"/", headers, end_stream=True) as exchange:
            response = await exchange.receive_response()
            assert response.status == 101
            async with await exchange.tunnel() as tunnel:
                with pytest.raises(H1ExchangeError, match="already taken"):
                    await exchange.tunnel()
                for message in (b"ping", b"pong"):
                    await tunnel.send(message)
                    assert await tunnel.receive() == message.upper()
        # The tunnel took its connection out of the pool.
        assert not client._idle


async def test_bytes_sent_right_after_an_upgrade_request_reach_the_tunnel_first(h1_url) -> None:
    async def handler(exchange) -> None:
        async with await exchange.switch_protocols(((b"upgrade", b"echo"), (b"connection", b"upgrade"))) as tunnel:
            assert await tunnel.receive(5) == b"early"
            await tunnel.send(b"seen")

    async with AioHttpServer(h1_url(), h1=handler) as server:
        request = b"GET / HTTP/1.1\r\nHost: a\r\nConnection: upgrade\r\nUpgrade: echo\r\n\r\nearly"
        reader, writer = await raw(server.address[1], request)
        with anyio.fail_after(5):
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 101 ")
            assert await reader.read() == b"seen"
        writer.close()


async def test_a_request_without_upgrade_cannot_switch_protocols(h1_url) -> None:
    async def handler(exchange) -> None:
        with pytest.raises(H1ExchangeError, match="no upgrade"):
            await exchange.switch_protocols(((b"upgrade", b"echo"),))
        await exchange.send_response(204, end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server, httpx.AsyncClient() as client:
        assert (await client.get(f"http://127.0.0.1:{server.address[1]}/")).status_code == 204


async def test_a_connect_tunnel_half_closes(h1_url) -> None:
    async def handler(exchange) -> None:
        assert exchange.request.method == b"CONNECT"
        assert exchange.request.target == b"example.com:443"
        await exchange.send_response(200)
        async with await exchange.tunnel() as tunnel:
            received = bytearray()
            while data := await tunnel.receive():
                received += data
            # The client finished sending; this side still answers.
            await tunnel.send(b"got " + bytes(received))
            await tunnel.send_eof()

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        headers = ((b"host", b"example.com:443"),)
        async with await client.request(b"CONNECT", b"example.com:443", headers, end_stream=True) as exchange:
            assert (await exchange.receive_response()).status == 200
            async with await exchange.tunnel() as tunnel:
                await tunnel.send(b"secret")
                await tunnel.send_eof()
                with pytest.raises(H1ConnectionError, match="finished sending"):
                    await tunnel.send(b"more")
                received = bytearray()
                with anyio.fail_after(5):
                    while data := await tunnel.receive():
                        received += data
                assert received == b"got secret"


async def test_closing_the_server_finishes_handlers_and_closes_idle_connections(h1_url) -> None:
    started = anyio.Event()
    release = anyio.Event()

    async def handler(exchange) -> None:
        if exchange.request.target == b"/slow":
            started.set()
            await release.wait()
        await exchange.send_response(200, ((b"content-length", b"0"),), end_stream=True)

    server = AioHttpServer(h1_url(), h1=handler)
    async with server:
        port = server.address[1]
        idle_reader, idle_writer = await raw(port, b"GET /quick HTTP/1.1\r\nHost: a\r\n\r\n")
        await idle_reader.readuntil(b"\r\n\r\n")
        busy_reader, busy_writer = await raw(port, b"GET /slow HTTP/1.1\r\nHost: a\r\n\r\n")
        await started.wait()
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(server.aclose)
            with anyio.fail_after(5):
                # The idle connection closes at once.
                assert await idle_reader.read() == b""
            release.set()
            with anyio.fail_after(5):
                answer = await busy_reader.read()
        assert answer.startswith(b"HTTP/1.1 200 ")
        assert b"connection: close" in answer.lower()
        idle_writer.close()
        busy_writer.close()
        with pytest.raises(ConnectionRefusedError):
            await raw(port, b"")


async def test_the_pool_opens_at_most_its_connections_and_serves_every_waiter(h1_url) -> None:
    peers = set()
    running = 0
    most = 0

    async def handler(exchange) -> None:
        nonlocal running, most
        peers.add(exchange.peer)
        running += 1
        most = max(most, running)
        await anyio.sleep(0.02)
        running -= 1
        await echo(exchange)

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1], max_connections="2")) as client,
    ):

        async def call(index: int) -> None:
            async with await client.request(b"GET", b"/%d" % index, (HOST,), end_stream=True) as exchange:
                await exchange.receive_response()
                assert await read_body(exchange) == b"GET /%d " % index

        async with anyio.create_task_group() as task_group:
            for index in range(10):
                task_group.start_soon(call, index)
    assert most == 2
    assert len(peers) == 2


async def test_a_caller_that_leaves_a_full_pool_while_waiting_leaves_the_connection_to_the_next_caller(h1_url) -> None:
    async with (
        AioHttpServer(h1_url(), h1=echo) as server,
        AioH1Client(h1_url(server.address[1], max_connections="1")) as client,
    ):
        served: list[bytes] = []
        leaving = anyio.CancelScope()

        async def call(name: bytes) -> None:
            async with await client.request(b"GET", b"/" + name, (HOST,), end_stream=True) as exchange:
                await exchange.receive_response()
                served.append(await read_body(exchange))

        async def leave() -> None:
            with leaving:
                await call(b"leaving")

        # The first call holds the only connection while the two others wait for it.
        holder = await client.request(b"GET", b"/holder", (HOST,), end_stream=True)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(leave)
            tasks.start_soon(call, b"staying")
            await anyio.wait_all_tasks_blocked()
            leaving.cancel()
            await anyio.wait_all_tasks_blocked()
            async with holder:
                await holder.receive_response()
                await read_body(holder)

    assert served == [b"GET /staying "]


@pytest.mark.memory_network
async def test_an_idle_pooled_connection_closes_after_its_timeout(h1_url) -> None:
    peers = []

    async def handler(exchange) -> None:
        peers.append(exchange.peer)
        await echo(exchange)

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1], idle_timeout="50")) as client,
    ):
        for _ in range(2):
            async with await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange:
                await exchange.receive_response()
                await read_body(exchange)
            await anyio.sleep(0.049)
            assert client._idle
            await anyio.sleep(0.002)
            assert not client._idle
    assert len(set(peers)) == 2


async def test_an_unfinished_exchange_closes_its_connection(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server, AioH1Client(h1_url(server.address[1])) as client:
        async with await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange:
            await exchange.receive_response()
        assert not client._idle
        with anyio.fail_after(5):
            while client._connections:
                await anyio.sleep(0)


async def test_a_closed_port_fails_to_connect(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server:
        port = server.address[1]
    async with AioH1Client(h1_url(port)) as client:
        with pytest.raises(H1ConnectionError, match=r"failed to connect to 127.0.0.1:\d+: .") as caught:
            await client.request(b"GET", b"/", (HOST,), end_stream=True)

    # The reason is the text of the platform's error, which differs between systems.
    assert isinstance(caught.value.__cause__, ConnectionRefusedError)
    assert str(caught.value).endswith(str(caught.value.__cause__))


async def test_closing_the_client_ends_a_connection_attempt_under_way(h1_url) -> None:
    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # The TLS handshake never gets an answer.
        await reader.read()
        writer.close()

    certificate = Path(__file__).resolve().parents[5] / "certificates" / "localhost-cert.pem"
    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    async with server, anyio.create_task_group() as task_group:
        port = server.sockets[0].getsockname()[1]
        client = AioH1Client(h1_url(port, ssl_enabled="true", ca_cert_file=str(certificate), connect_timeout="60000"))
        attempted = anyio.Event()

        async def request() -> None:
            attempted.set()
            with pytest.raises(RuntimeError, match="closed"):
                await client.request(b"GET", b"/", (HOST,), end_stream=True)

        task_group.start_soon(request)
        await attempted.wait()
        await anyio.sleep(0.1)

        with anyio.fail_after(1):
            await client.aclose()


async def test_an_invalid_request_is_refused_before_it_is_sent(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server, AioH1Client(h1_url(server.address[1])) as client:
        with pytest.raises(H1ExchangeError, match="Host"):
            await client.request(b"GET", b"/", (), end_stream=True)


async def test_body_needs_the_final_response_and_framing(h1_url) -> None:
    async def handler(exchange) -> None:
        with pytest.raises(H1ExchangeError, match="final response was not sent"):
            await exchange.send_data(b"early")
        await exchange.send_response(200, ((b"content-length", b"2"),))
        with pytest.raises(H1ExchangeError, match="Content-Length"):
            await exchange.send_data(b"too long")
        await exchange.send_data(b"ok", end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server, httpx.AsyncClient() as client:
        assert (await client.get(f"http://127.0.0.1:{server.address[1]}/")).content == b"ok"


async def test_a_response_that_asks_to_close_ends_its_connection_and_the_next_request_opens_another(h1_url) -> None:
    peers = []

    async def handler(exchange) -> None:
        peers.append(exchange.peer)
        await exchange.send_response(200, ((b"content-length", b"2"), (b"connection", b"close")))
        await exchange.send_data(b"ok", end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        for _ in range(2):
            async with await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange:
                await exchange.receive_response()
                assert await read_body(exchange) == b"ok"
            assert not client._idle
    assert len(set(peers)) == 2


async def test_an_exchange_finished_after_the_client_began_closing_closes_its_connection_at_once(
    h1_url, on_time, monkeypatch
) -> None:
    monkeypatch.setattr(async_module, "_CLOSE_GRACE", 5)
    async with AioHttpServer(h1_url(), h1=echo) as server, AioH1Client(h1_url(server.address[1])) as client:
        exchange = await client.request(b"GET", b"/", (HOST,), end_stream=True)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(client.aclose)
            await anyio.wait_all_tasks_blocked()
            started = anyio.current_time()
            async with exchange:
                await exchange.receive_response()
                assert await read_body(exchange) == b"GET / "
        # The connection did not wait for the grace period before closing.
        on_time(anyio.current_time() - started, 0)
        assert not client._connections


async def test_closing_the_client_fails_the_callers_waiting_for_a_connection(h1_url) -> None:
    async with (
        AioHttpServer(h1_url(), h1=echo) as server,
        AioH1Client(h1_url(server.address[1], max_connections="1")) as client,
    ):
        holder = await client.request(b"GET", b"/holder", (HOST,), end_stream=True)

        async def wait() -> None:
            with pytest.raises(RuntimeError, match="closed"):
                await client.request(b"GET", b"/waiting", (HOST,), end_stream=True)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(wait)
            await anyio.wait_all_tasks_blocked()
            tasks.start_soon(client.aclose)
            await anyio.wait_all_tasks_blocked()
            await holder.abort()


async def test_closing_the_client_aborts_a_connection_still_busy_after_the_grace_period(h1_url, on_time) -> None:
    async def silent(exchange) -> None:
        await anyio.sleep_forever()

    async with (
        AioHttpServer(h1_url(), h1=silent) as server,
        AioH1Client(h1_url(server.address[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        started = anyio.current_time()
        await client.aclose()
        on_time(anyio.current_time() - started, 1.0)
        with pytest.raises(H1ConnectionError):
            await exchange.receive_response()


async def test_cancelling_the_close_of_the_client_aborts_its_connections_at_once(h1_url, on_time) -> None:
    async def silent(exchange) -> None:
        await anyio.sleep_forever()

    async with (
        AioHttpServer(h1_url(), h1=silent) as server,
        AioH1Client(h1_url(server.address[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        started = anyio.current_time()
        with anyio.move_on_after(0.1):
            await client.aclose()
        on_time(anyio.current_time() - started, 0.1)
        assert not client._connections
        with pytest.raises(H1ConnectionError):
            await exchange.receive_response()


async def test_a_waiting_caller_opens_a_connection_when_the_one_it_waited_for_is_lost(h1_url) -> None:
    peers = []

    async def handler(exchange) -> None:
        peers.append(exchange.peer)
        await echo(exchange)

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1], max_connections="1")) as client,
    ):
        holder = await client.request(b"GET", b"/holder", (HOST,), end_stream=True)
        async with anyio.create_task_group() as tasks:

            async def call() -> None:
                async with await client.request(b"GET", b"/next", (HOST,), end_stream=True) as exchange:
                    await exchange.receive_response()
                    assert await read_body(exchange) == b"GET /next "

            tasks.start_soon(call)
            await anyio.wait_all_tasks_blocked()
            await holder.abort()
    assert len(set(peers)) == 2


async def _leave_a_full_pool(h1_url, leave) -> list[bytes]:
    """Return what a caller was served that waited for a pool of one connection beside another that leaves it.

    The holder of the connection and the two waiters, which are asyncio tasks, are given to ``leave``.
    """
    async with (
        AioHttpServer(h1_url(), h1=echo) as server,
        AioH1Client(h1_url(server.address[1], max_connections="1")) as client,
    ):
        served: list[bytes] = []

        async def call(name: bytes) -> None:
            async with await client.request(b"GET", b"/" + name, (HOST,), end_stream=True) as exchange:
                await exchange.receive_response()
                served.append(await read_body(exchange))

        loop = asyncio.get_running_loop()
        holder = await client.request(b"GET", b"/holder", (HOST,), end_stream=True)
        leaving = loop.create_task(call(b"leaving"))
        staying = loop.create_task(call(b"staying"))
        await anyio.wait_all_tasks_blocked()
        await leave(holder, leaving)
        await staying
        with pytest.raises(asyncio.CancelledError):
            await leaving
    return served


async def finish(exchange) -> None:
    """Read the response of an `echo` to its last byte and leave the exchange, which frees its connection."""
    async with exchange:
        await exchange.receive_response()
        await exchange.receive_data_exactly(len(b"GET /holder "))


async def test_a_caller_cancelled_just_after_being_handed_a_connection_passes_it_to_the_next(h1_url) -> None:
    async def leave(holder, leaving) -> None:
        await finish(holder)
        leaving.cancel()

    assert await _leave_a_full_pool(h1_url, leave) == [b"GET /staying "]


async def test_a_caller_cancelled_just_before_a_connection_is_freed_leaves_it_to_the_next(h1_url) -> None:
    async def leave(holder, leaving) -> None:
        async with holder:
            await holder.receive_response()
            await holder.receive_data_exactly(len(b"GET /holder "))
            leaving.cancel()

    assert await _leave_a_full_pool(h1_url, leave) == [b"GET /staying "]


@pytest.mark.parametrize(
    "seen_by_the_pool", [False, True], ids=["cancelled-before-the-loss", "cancelled-after-the-loss"]
)
async def test_a_caller_cancelled_as_the_connection_it_waited_for_is_lost_leaves_the_place_to_the_next(
    seen_by_the_pool, h1_url
) -> None:
    async def leave(holder, leaving) -> None:
        await holder.abort()
        if seen_by_the_pool:
            # Runs once the loss has given the place to the first caller, before that caller does.
            asyncio.get_running_loop().call_soon(leaving.cancel)
        else:
            leaving.cancel()

    assert await _leave_a_full_pool(h1_url, leave) == [b"GET /staying "]


async def test_closing_the_client_as_a_waiting_caller_is_cancelled_leaves_nothing_open(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server:
        client = AioH1Client(h1_url(server.address[1], max_connections="1"))
        loop = asyncio.get_running_loop()
        holder = await client.request(b"GET", b"/holder", (HOST,), end_stream=True)
        cancelled = loop.create_task(client.request(b"GET", b"/cancelled", (HOST,), end_stream=True))
        waiting = loop.create_task(client.request(b"GET", b"/waiting", (HOST,), end_stream=True))
        await anyio.wait_all_tasks_blocked()

        closing = loop.create_task(client.aclose())
        # Runs once the close has begun, before its shutdown does.
        loop.call_soon(cancelled.cancel)
        await anyio.wait_all_tasks_blocked()
        await holder.abort()
        await closing

        with pytest.raises(asyncio.CancelledError):
            await cancelled
        with pytest.raises(RuntimeError, match="closed"):
            await waiting
        assert not client._connections


async def test_a_client_without_an_idle_timeout_keeps_no_idle_connection(h1_url) -> None:
    peers = []

    async def handler(exchange) -> None:
        peers.append(exchange.peer)
        await echo(exchange)

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1], idle_timeout="0")) as client,
    ):
        for _ in range(2):
            async with await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange:
                await exchange.receive_response()
                assert await read_body(exchange) == b"GET / "
            assert not client._idle
    assert len(set(peers)) == 2


async def test_ending_a_message_that_already_ended_does_nothing(h1_url) -> None:
    async def handler(exchange) -> None:
        await exchange.send_response(200, ((b"content-length", b"0"),))
        await exchange.end()
        await exchange.end()

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        await exchange.end()
        assert (await exchange.receive_response()).status == 200
        assert await read_body(exchange) == b""


async def test_nothing_is_sent_after_the_message_ended(h1_url) -> None:
    refused = []

    async def handler(exchange) -> None:
        await exchange.send_response(200, ((b"content-length", b"0"),), end_stream=True)
        for send in (exchange.send_data(b"late"), exchange.send_trailers(())):
            with pytest.raises(H1ExchangeError, match="has ended") as raised:
                await send
            refused.append(raised.value)

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        with pytest.raises(H1ExchangeError, match="has ended"):
            await exchange.send_data(b"late")
        await exchange.receive_response()
        await read_body(exchange)
    assert len(refused) == 2


async def test_a_body_is_read_in_pieces_no_longer_than_asked(h1_url) -> None:
    pieces = []

    async def handler(exchange) -> None:
        with pytest.raises(ValueError, match="max_bytes"):
            await exchange.receive_data(0)
        while piece := await exchange.receive_data(3):
            pieces.append(piece)
        await exchange.send_response(204, end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        headers = (HOST, (b"content-length", b"10"))
        async with await client.request(b"POST", b"/", headers) as exchange:
            await exchange.send_data(b"0123456789", end_stream=True)
            assert (await exchange.receive_response()).status == 204
    assert b"".join(pieces) == b"0123456789"
    assert max(map(len, pieces)) == 3


async def test_an_exact_read_returns_what_is_left_when_the_body_ends_and_keeps_what_a_cancel_interrupted(
    h1_url,
) -> None:
    results = []
    stages = [anyio.Event(), anyio.Event()]

    async def handler(exchange) -> None:
        with pytest.raises(ValueError, match="nbytes"):
            await exchange.receive_data_exactly(-1)
        # Cancelled with nothing read, then with 5 bytes read, which the next read returns first.
        for stage in stages:
            with anyio.move_on_after(0.1):
                await exchange.receive_data_exactly(8)
            stage.set()
        results.append(await exchange.receive_data_exactly(8))
        results.append(await exchange.receive_data_exactly(8))
        await exchange.send_response(204, end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        headers = (HOST, (b"content-length", b"10"))
        async with await client.request(b"POST", b"/", headers) as exchange:
            await stages[0].wait()
            await exchange.send_data(b"01234")
            await stages[1].wait()
            await exchange.send_data(b"56789", end_stream=True)
            assert (await exchange.receive_response()).status == 204
    assert results == [b"01234567", b"89"]


async def test_the_trailers_of_a_body_nobody_read_are_still_received(h1_url) -> None:
    received = []
    started = anyio.Event()

    async def handler(exchange) -> None:
        started.set()
        received.append(await exchange.receive_trailers())
        await exchange.send_response(204, end_stream=True)

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        headers = (HOST, (b"transfer-encoding", b"chunked"), (b"te", b"trailers"), (b"connection", b"te"))
        async with await client.request(b"POST", b"/", headers) as exchange:
            await exchange.send_data(b"first")
            await started.wait()
            await exchange.send_data(b"second")
            await exchange.send_trailers(((b"x-sum", b"1"),))
            assert (await exchange.receive_response()).status == 204
    assert received == [((b"x-sum", b"1"),)]


async def test_a_handler_that_aborts_its_exchange_closes_the_connection(h1_url) -> None:
    async def handler(exchange) -> None:
        await exchange.abort()

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        with pytest.raises(H1ConnectionError):
            await exchange.receive_response()


async def test_a_server_that_closes_without_answering_fails_the_request(h1_url) -> None:
    async def close(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.close()

    server = await asyncio.start_server(close, "127.0.0.1", 0)
    async with (
        server,
        AioH1Client(h1_url(server.sockets[0].getsockname()[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        with pytest.raises(H1ConnectionError):
            await exchange.receive_response()


async def test_a_tunnel_is_taken_only_after_a_switch_and_once(h1_url) -> None:
    outcomes = []

    async def handler(exchange) -> None:
        with pytest.raises(H1ExchangeError, match="no 2xx response to CONNECT"):
            await exchange.tunnel()
        outcomes.append("server")
        await exchange.send_response(204, end_stream=True)

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        with pytest.raises(H1ExchangeError, match="no 101 response"):
            await exchange.tunnel()
        assert (await exchange.receive_response()).status == 204
    assert outcomes == ["server"]


async def test_a_request_body_the_handler_does_not_read_is_held_back_and_arrives_whole_once_it_is(h1_url) -> None:
    size = 32 * 1024 * 1024
    chunk = bytes(1024 * 1024)
    sent = 0
    release = anyio.Event()
    received = []

    async def handler(exchange) -> None:
        await release.wait()
        received.append(len(await read_body(exchange)))
        await exchange.send_response(204, end_stream=True)

    async def send(exchange) -> None:
        nonlocal sent
        for _ in range(size // len(chunk)):
            await exchange.send_data(chunk)
            sent += len(chunk)
        await exchange.end()

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        headers = (HOST, (b"content-length", b"%d" % size))
        async with await client.request(b"POST", b"/", headers) as exchange, anyio.create_task_group() as tasks:
            tasks.start_soon(send, exchange)
            # The sender waits for the server, which reads no more than a bounded part of the body.
            await anyio.sleep(1)
            assert sent < size
            release.set()
            assert (await exchange.receive_response()).status == 204
    assert received == [size]


@pytest.mark.skipif(
    sys.platform == "win32", reason="the transfer does not finish on the proactor event loop of Windows"
)
async def test_a_tunnel_holds_back_a_peer_sending_faster_than_it_reads_and_delivers_every_byte(h1_url) -> None:
    size = 32 * 1024 * 1024
    release = anyio.Event()
    received = []

    async def handler(exchange) -> None:
        async with await exchange.switch_protocols(((b"upgrade", b"raw"), (b"connection", b"upgrade"))) as tunnel:
            await release.wait()
            # The first read takes part of a chunk, the others as much as arrives.
            total = len(await tunnel.receive(100))
            while data := await tunnel.receive():
                total += len(data)
            received.append(total)

    request = b"GET / HTTP/1.1\r\nHost: a\r\nConnection: upgrade\r\nUpgrade: raw\r\n\r\n"
    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], request)
        await reader.readuntil(b"\r\n\r\n")
        writer.write(bytes(size))
        sending = asyncio.get_running_loop().create_task(writer.drain())
        await anyio.sleep(1)
        assert not sending.done()
        release.set()
        await sending
        writer.write_eof()
        with anyio.fail_after(5):
            await reader.read()
        await close(writer)
    assert received == [size]


async def test_a_peer_that_goes_on_sending_after_the_response_is_cut_off_at_a_bound(h1_url) -> None:
    async def handler(exchange) -> None:
        await exchange.send_response(413, ((b"content-length", b"0"),), end_stream=True)

    request = b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 10000000\r\n\r\n"
    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], request + bytes(1024 * 1024))
        started = anyio.current_time()
        answer = b""
        # Closing with the rest unread resets the connection, which may discard the answer before it is read, or fail
        # the write of the rest still under way.
        with anyio.fail_after(5), contextlib.suppress(ConnectionResetError, BrokenPipeError):
            while chunk := await reader.read(65536):
                answer += chunk
        await close(writer)
    assert answer == b"" or answer.startswith(b"HTTP/1.1 413 ")
    # Not after the two seconds a peer that sends no more is waited for.
    assert anyio.current_time() - started < 1


async def test_a_request_cut_short_by_a_peer_that_finished_sending_closes_the_connection_at_once(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\n\r\nabc")
        writer.write_eof()
        started = anyio.current_time()
        with anyio.fail_after(5):
            assert await reader.read() == b""
        await close(writer)
    # Without waiting for the peer, which has nothing more to send, to finish.
    assert anyio.current_time() - started < 1


async def test_a_handler_reading_on_after_the_request_body_timed_out_is_told_the_connection_is_closing(h1_url) -> None:
    statuses = []

    async def handler(exchange) -> None:
        assert await exchange.receive_data() == b"ab"
        for _ in range(2):
            try:
                await exchange.receive_data()
            except H1ConnectionError as error:
                statuses.append(error.status)

    async with AioHttpServer(h1_url(request_body_timeout="100"), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 9\r\n\r\nab")
        with anyio.fail_after(5):
            answer = await reader.read()
        await close(writer)
    assert answer.startswith(b"HTTP/1.1 408 ")
    assert statuses == [408, None]


async def test_a_request_body_that_stalls_after_the_response_began_closes_the_connection_without_a_second_one(
    h1_url,
) -> None:
    async def handler(exchange) -> None:
        await exchange.send_response(200, ((b"content-length", b"0"),), end_stream=True)
        with pytest.raises(H1ConnectionError):
            await read_body(exchange)

    async with AioHttpServer(h1_url(request_body_timeout="100"), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 9\r\n\r\nab")
        with anyio.fail_after(5):
            answer = await reader.read()
        await close(writer)
    assert answer.count(b"HTTP/1.1 ") == 1
    assert answer.startswith(b"HTTP/1.1 200 ")


async def test_a_handler_may_respond_while_another_task_still_reads_the_request_body(h1_url) -> None:
    handled = anyio.Event()

    async def handler(exchange) -> None:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(read_body, exchange)
            await anyio.wait_all_tasks_blocked()
            await exchange.send_response(200, ((b"content-length", b"0"),), end_stream=True)
            tasks.cancel_scope.cancel()
        handled.set()

    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 9\r\n\r\nab")
        with anyio.fail_after(5):
            answer = await reader.readuntil(b"\r\n\r\n")
            # The connection stays until the handler has ended.
            await handled.wait()
        await close(writer)
    assert answer.startswith(b"HTTP/1.1 200 ")
    assert b"connection: close" in answer.lower()


async def test_an_upgrade_request_with_a_body_gets_its_tunnel_after_the_body(h1_url) -> None:
    started = anyio.Event()

    async def handler(exchange) -> None:
        started.set()
        async with await exchange.switch_protocols(((b"upgrade", b"echo"), (b"connection", b"upgrade"))) as tunnel:
            await tunnel.send(await tunnel.receive())

    head = b"POST / HTTP/1.1\r\nHost: a\r\nConnection: upgrade\r\nUpgrade: echo\r\nContent-Length: 4\r\n\r\n"
    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], head + b"bo")
        await started.wait()
        writer.write(b"dytail")
        with anyio.fail_after(5):
            answer = await reader.read()
        await close(writer)
    assert answer.startswith(b"HTTP/1.1 101 ")
    assert answer.endswith(b"\r\n\r\ntail")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows completes a large send to a peer that reads nothing")
@pytest.mark.parametrize("through", ["exchange", "tunnel"])
async def test_a_send_cancelled_while_the_peer_reads_nothing_closes_the_connection(through, h1_url) -> None:
    size = 64 * 1024 * 1024
    cancelled = []

    async def handler(exchange) -> None:
        if through == "tunnel":
            sender = await exchange.switch_protocols(((b"upgrade", b"raw"), (b"connection", b"upgrade")))
        else:
            await exchange.send_response(200, ((b"content-length", b"%d" % size),))
            sender = exchange
        with anyio.move_on_after(0.1) as scope:
            await sender.send_data(bytes(size)) if through == "exchange" else await sender.send(bytes(size))
        cancelled.append(scope.cancelled_caught)

    request = b"GET / HTTP/1.1\r\nHost: a\r\nConnection: upgrade\r\nUpgrade: raw\r\n\r\n"
    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], request)
        # The peer reads nothing until the send is cancelled.
        await anyio.sleep(1)
        assert cancelled == [True]
        with anyio.fail_after(5), contextlib.suppress(ConnectionError):
            while await reader.read(1024 * 1024):
                pass
        await close(writer)


async def test_a_response_begun_when_the_shutdown_is_announced_ends_the_connection_after_it(h1_url) -> None:
    announced = anyio.Event()

    async def handler(exchange) -> None:
        await exchange.send_response(200, ((b"content-length", b"2"),))
        await exchange.send_data(b"ok", end_stream=True)
        await announced.wait()

    async with AioHttpServer(h1_url(), h1=handler) as server:
        reader, writer = await raw(server.address[1], b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
        await reader.readuntil(b"ok")
        server.announce_shutdown()
        announced.set()
        with anyio.fail_after(5):
            assert await reader.read() == b""
        await close(writer)


async def test_closing_the_server_closes_a_connection_with_a_request_head_half_received(h1_url) -> None:
    async with AioHttpServer(h1_url(), h1=echo) as server:
        reader, writer = await raw(server.address[1], b"GET / HTTP/1.1\r\nHo")
        # The head has begun, so the announcement leaves the connection to be closed by the close.
        server.announce_shutdown()
        await server.aclose()
        # The close ends the connection, with a reset for the bytes it never read.
        with anyio.fail_after(5), contextlib.suppress(ConnectionResetError):
            assert await reader.read() == b""
        await close(writer)


async def test_a_handler_that_uses_its_exchange_out_of_order_is_logged_and_closes_only_its_connection(
    h1_url, caplog
) -> None:
    async def handler(exchange) -> None:
        await exchange.send_data(b"before the response")

    async with (
        AioHttpServer(h1_url(), h1=handler) as server,
        AioH1Client(h1_url(server.address[1])) as client,
        await client.request(b"GET", b"/", (HOST,), end_stream=True) as exchange,
    ):
        with pytest.raises(H1ConnectionError):
            await exchange.receive_response()
    assert "out of order" in caplog.text


async def test_a_tunnel_names_its_peer_and_closing_it_twice_does_nothing(h1_url) -> None:
    seen = []

    async def handler(exchange) -> None:
        async with await exchange.switch_protocols(((b"upgrade", b"raw"), (b"connection", b"upgrade"))) as tunnel:
            with pytest.raises(ValueError, match="max_bytes"):
                await tunnel.receive(0)
            seen.append((tunnel.peer, tunnel.closed))
            # Finishing to send twice finishes it once.
            await tunnel.send_eof()
            await tunnel.send_eof()
            await tunnel.aclose()
            await tunnel.aclose()
            seen.append(tunnel.closed)

    async with AioHttpServer(h1_url(), h1=handler) as server, AioH1Client(h1_url(server.address[1])) as client:
        headers = (HOST, (b"connection", b"upgrade"), (b"upgrade", b"raw"))
        async with await client.request(b"GET", b"/", headers, end_stream=True) as exchange:
            await exchange.receive_response()
            async with await exchange.tunnel() as tunnel:
                assert tunnel.peer == f"127.0.0.1:{server.address[1]}"
                assert await tunnel.receive() == b""
    assert seen[1:] == [True]
    assert seen[0][0].startswith("127.0.0.1:")
    assert not seen[0][1]


async def test_a_tunnel_over_tls_cannot_half_close(h1_url) -> None:
    certificates = Path(__file__).resolve().parents[5] / "certificates"
    server_tls = {
        "tls_cert_file": str(certificates / "localhost-cert.pem"),
        "tls_key_file": str(certificates / "localhost-key.pem"),
    }
    outcomes = []

    async def handler(exchange) -> None:
        async with await exchange.switch_protocols(((b"upgrade", b"raw"), (b"connection", b"upgrade"))) as tunnel:
            with pytest.raises(H1ConnectionError, match="half-closed"):
                await tunnel.send_eof()
            outcomes.append("server")
            await tunnel.send(b"done")
            # Stays open until the client has tried as well.
            assert await tunnel.receive() == b""

    async with AioHttpServer(h1_url(ssl_enabled="true", **server_tls), h1=handler) as server:
        client_url = URL(
            protocol="tri",
            host="localhost",
            port=server.address[1],
            parameters={"ssl-enabled": "true", "ca-cert-file": str(certificates / "localhost-cert.pem")},
        )
        async with AioH1Client(client_url) as client:
            headers = (HOST, (b"connection", b"upgrade"), (b"upgrade", b"raw"))
            async with await client.request(b"GET", b"/", headers, end_stream=True) as exchange:
                await exchange.receive_response()
                async with await exchange.tunnel() as tunnel:
                    with pytest.raises(H1ConnectionError, match="half-closed"):
                        await tunnel.send_eof()
                    assert await tunnel.receive() == b"done"
    assert outcomes == ["server"]
