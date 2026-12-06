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
import errno
import gc
import logging
import os
import socket
import struct
import sys
from types import SimpleNamespace
from typing import ClassVar

import anyio
import pytest

pytest.importorskip("ngquic")

from dubbo.transport.http.aio import AioHttpServer
from dubbo.transport.http.h3.aio import AioH3Client
from dubbo.transport.http.h3.aio.endpoint import AioQuicEndpoint, open_endpoint

pytestmark = pytest.mark.anyio


@pytest.mark.skipif(sys.platform == "win32", reason="ngquic has no batched UDP on Windows")
async def test_a_loop_with_add_reader_carries_the_socket_through_batched_system_calls() -> None:
    from dubbo.transport.http.h3.aio.datagram import BatchedSocket

    endpoint = AioQuicEndpoint()

    await open_endpoint(endpoint, local=("127.0.0.1", 0))

    assert isinstance(endpoint.transport, BatchedSocket)
    endpoint.close()
    await endpoint.wait_closed()


async def test_a_loop_without_add_reader_carries_the_socket_through_its_own_transport(monkeypatch) -> None:
    loop = asyncio.get_running_loop()

    def unsupported(*args):
        raise NotImplementedError

    monkeypatch.setattr(loop, "add_reader", unsupported)
    endpoint = AioQuicEndpoint()

    await open_endpoint(endpoint, local=("127.0.0.1", 0))

    transport = endpoint.transport
    endpoint.close()
    await endpoint.wait_closed()

    assert type(transport).__module__.startswith("asyncio.")


async def test_a_loop_without_add_reader_sends_to_the_peer_of_a_client_endpoint(monkeypatch) -> None:
    loop = asyncio.get_running_loop()

    def unsupported(*args):
        raise NotImplementedError

    monkeypatch.setattr(loop, "add_reader", unsupported)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        peer.settimeout(1)
        endpoint = AioQuicEndpoint()
        await open_endpoint(endpoint, remote=peer.getsockname(), family=socket.AF_INET)

        endpoint.send(_transmit(b"ping", 0))
        received = peer.recv(16)
        endpoint.close()
        await endpoint.wait_closed()

    assert received == b"ping"


class _ScriptedSocket:
    """Stands for ngquic's UDPSocket: each send takes the next item of ``script``, an error to raise or None to send."""

    script: ClassVar[list[Exception | None]] = []
    sent: ClassVar[list[bytes]] = []

    def __init__(self, sock: socket.socket) -> None:
        self.gso = False

    def send(self, transmit) -> None:
        result = self.script.pop(0)
        if result is not None:
            raise result
        self.sent.append(transmit.data)


class _Endpoint:
    def __init__(self) -> None:
        self.errors: list[Exception] = []
        self.engine = None
        # The calls that told the endpoint to pause or resume writing, and the losses of its socket.
        self.flow: list[str] = []
        self.lost: list[Exception | None] = []

    def error_received(self, error: Exception) -> None:
        self.errors.append(error)

    def pause_writing(self) -> None:
        self.flow.append("pause")

    def resume_writing(self) -> None:
        self.flow.append("resume")

    def connection_lost(self, error) -> None:
        self.lost.append(error)


def _transmit(data: bytes, segment_size: int) -> SimpleNamespace:
    return SimpleNamespace(data=data, remote_addr=("127.0.0.1", 1), local_addr=None, segment_size=segment_size, ecn=0)


@pytest.mark.skipif(sys.platform == "win32", reason="ngquic has no batched UDP on Windows")
async def test_transmits_the_socket_refuses_go_out_in_order_once_it_is_writable(monkeypatch) -> None:
    from dubbo.transport.http.h3.aio import datagram

    monkeypatch.setattr(datagram, "UDPSocket", _ScriptedSocket)
    monkeypatch.setattr(_ScriptedSocket, "sent", [])
    # The buffer is full for the first transmit, and still when it is writable; the second waits behind it without a send.
    monkeypatch.setattr(_ScriptedSocket, "script", [BlockingIOError(), BlockingIOError(), None, None])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        transport = datagram.BatchedSocket(asyncio.get_running_loop(), sock, _Endpoint())

        transport.send(_transmit(b"a" * 20, 10))
        transport.send(_transmit(b"b" * 10, 0))
        assert transport.get_write_buffer_size() == 30

        with anyio.fail_after(1):
            while transport.get_write_buffer_size():
                await anyio.sleep(0)
        transport.abort()

    assert _ScriptedSocket.sent == [b"a" * 20, b"b" * 10]


@pytest.mark.skipif(sys.platform == "win32", reason="ngquic has no batched UDP on Windows")
async def test_a_send_that_fails_reports_the_error_and_queues_nothing(monkeypatch) -> None:
    from dubbo.transport.http.h3.aio import datagram

    refused = OSError(errno.EMSGSIZE, "Message too long")
    monkeypatch.setattr(datagram, "UDPSocket", _ScriptedSocket)
    monkeypatch.setattr(_ScriptedSocket, "sent", [])
    monkeypatch.setattr(_ScriptedSocket, "script", [refused])
    endpoint = _Endpoint()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        transport = datagram.BatchedSocket(asyncio.get_running_loop(), sock, endpoint)

        transport.send(_transmit(bytes(30), 10))

        assert (endpoint.errors, transport.get_write_buffer_size()) == ([refused], 0)
        transport.abort()


@pytest.mark.skipif(sys.platform == "win32", reason="ngquic has no batched UDP on Windows")
async def test_the_endpoint_stops_writing_while_more_than_64_kib_wait_and_resumes_once_they_are_sent(
    monkeypatch,
) -> None:
    from dubbo.transport.http.h3.aio import datagram

    monkeypatch.setattr(datagram, "UDPSocket", _ScriptedSocket)
    monkeypatch.setattr(_ScriptedSocket, "sent", [])
    monkeypatch.setattr(_ScriptedSocket, "script", [BlockingIOError(), None, None, None])
    endpoint = _Endpoint()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        transport = datagram.BatchedSocket(asyncio.get_running_loop(), sock, endpoint)

        transport.send(_transmit(bytes(40_000), 0))
        assert endpoint.flow == []
        transport.send(_transmit(bytes(40_000), 0))
        transport.send(_transmit(bytes(40_000), 0))
        assert (endpoint.flow, transport.get_write_buffer_size()) == (["pause"], 120_000)

        with anyio.fail_after(1):
            while transport.get_write_buffer_size():
                await anyio.sleep(0)
        transport.abort()

    assert (endpoint.flow, len(_ScriptedSocket.sent)) == (["pause", "resume"], 3)


@pytest.mark.skipif(sys.platform == "win32", reason="ngquic has no batched UDP on Windows")
async def test_aborting_the_socket_discards_the_transmits_it_still_holds(monkeypatch) -> None:
    from dubbo.transport.http.h3.aio import datagram

    monkeypatch.setattr(datagram, "UDPSocket", _ScriptedSocket)
    monkeypatch.setattr(_ScriptedSocket, "sent", [])
    monkeypatch.setattr(_ScriptedSocket, "script", [BlockingIOError()])
    endpoint = _Endpoint()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        transport = datagram.BatchedSocket(asyncio.get_running_loop(), sock, endpoint)
        transport.send(_transmit(b"a" * 20, 0))

        transport.abort()
        transport.send(_transmit(b"b" * 10, 0))
        await anyio.sleep(0)

        assert (transport.is_closing(), transport.get_write_buffer_size()) == (True, 0)
        assert (endpoint.lost, _ScriptedSocket.sent) == ([None], [])


async def test_resuming_writes_wakes_the_senders_of_each_connection_and_processes_it() -> None:
    endpoint = AioQuicEndpoint()
    endpoint._loop = asyncio.get_running_loop()
    calls: list[str] = []

    class Connection:
        def writable(self) -> None:
            calls.append("writable")

        def process(self) -> None:
            calls.append("process")

    endpoint._connections = {b"id": Connection()}  # ty: ignore[invalid-assignment]
    endpoint.pause_writing()
    assert endpoint.write_paused

    endpoint.resume_writing()
    await anyio.sleep(0)

    assert (endpoint.write_paused, calls) == (False, ["writable", "process"])


async def test_an_endpoint_that_cannot_connect_to_its_peer_raises_and_leaves_no_socket() -> None:
    endpoint = AioQuicEndpoint()

    with pytest.raises(socket.gaierror):
        # An IPv4 socket cannot name an IPv6 peer.
        await open_endpoint(endpoint, remote=("::1", 9), family=socket.AF_INET)

    # A socket left open warns as it is collected, which fails the test.
    gc.collect()
    assert endpoint.transport is None


async def test_a_loop_without_add_reader_serves_requests_through_its_own_transport(
    monkeypatch, request_headers, response_headers, server_url, client_url
) -> None:
    def unsupported(*args):
        raise NotImplementedError

    async def handler(stream) -> None:
        await stream.send_response(response_headers)
        await stream.send_data(b"over the loop's transport", end_stream=True)

    monkeypatch.setattr(asyncio.get_running_loop(), "add_reader", unsupported)
    async with (
        AioHttpServer(server_url(), h3=handler) as server,
        AioH3Client(client_url(server.address[1])) as client,
        await client.open_stream(request_headers, end_stream=True) as stream,
    ):
        assert await stream.receive_response() == response_headers
        assert await stream.receive_data() == b"over the loop's transport"


async def _peer_of(server) -> socket.socket:
    """A UDP socket connected to ``server``, which does not block."""
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.setblocking(False)
    peer.connect(("127.0.0.1", server.address[1]))
    return peer


@pytest.mark.parametrize("batched", [True, False], ids=["batched-socket", "loop-transport"])
async def test_a_server_serves_on_after_datagrams_that_are_not_quic(
    batched, monkeypatch, caplog, request_headers, response_headers, server_url, client_url
) -> None:
    def unsupported(*args):
        raise NotImplementedError

    if not batched:
        monkeypatch.setattr(asyncio.get_running_loop(), "add_reader", unsupported)

    async def handler(stream) -> None:
        await stream.send_response(response_headers, end_stream=True)

    async with AioHttpServer(server_url(), h3=handler) as server:
        with await _peer_of(server) as peer:
            loop = asyncio.get_running_loop()
            # Text, noise, a long header that stops short, and a short header of a connection nobody has.
            for datagram in (
                b"GET / HTTP/1.1\r\n\r\n",
                os.urandom(1200),
                b"\xc0\x00\x00\x00\x01",
                b"\x40" + os.urandom(40),
            ):
                await loop.sock_sendall(peer, datagram)

        with caplog.at_level(logging.ERROR):
            async with (
                AioH3Client(client_url(server.address[1])) as client,
                await client.open_stream(request_headers, end_stream=True) as stream,
            ):
                assert await stream.receive_response() == response_headers

    assert caplog.records == []


async def test_a_server_answers_an_unsupported_version_with_a_version_negotiation(server_url) -> None:
    async def handler(stream) -> None:
        pass

    destination, source = os.urandom(8), os.urandom(8)
    # RFC 9000 section 14.1: an Initial of a version the server does not know, padded to 1200 bytes.
    initial = b"\xc0" + struct.pack(">I", 0x1A2A3A4A) + bytes([8]) + destination + bytes([8]) + source
    initial += bytes(1200 - len(initial))

    async with AioHttpServer(server_url(), h3=handler) as server:
        with await _peer_of(server) as peer:
            loop = asyncio.get_running_loop()
            await loop.sock_sendall(peer, initial)
            with anyio.fail_after(5):
                reply = await loop.sock_recv(peer, 2048)

    # RFC 9000 section 17.2.1: version 0, the connection IDs swapped, then the versions supported.
    assert reply[0] & 0x80
    assert reply[1:5] == bytes(4)
    assert reply[5:14] == bytes([8]) + source
    assert reply[14:23] == bytes([8]) + destination
    versions = struct.unpack(f">{len(reply[23:]) // 4}I", reply[23:])
    assert 1 in versions


async def test_binding_an_address_in_use_raises_and_leaves_no_socket() -> None:
    first = AioQuicEndpoint()
    await open_endpoint(first, local=("127.0.0.1", 0))
    assert first.local_address is not None
    second = AioQuicEndpoint()

    with pytest.raises(OSError, check=lambda error: error.errno == errno.EADDRINUSE):
        await open_endpoint(second, local=first.local_address[:2])

    first.close()
    await first.wait_closed()
    # A socket left open warns as it is collected, which fails the test.
    gc.collect()
    assert second.transport is None
