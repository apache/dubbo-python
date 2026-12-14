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
import importlib.util
import json
import socket
import struct
import sys
from pathlib import Path
from typing import Any

import anyio
import hessian2
import pytest
from anyio.streams.buffered import BufferedByteReceiveStream

import dubbo
import dubbo.utils.async_ as async_module
from dubbo import RpcError, Status
from dubbo.exceptions import RemoteError
from dubbo.protocol.dubbo import DubboProtocol
from dubbo.protocol.dubbo.server import DubboServer
from dubbo.protocol.served import ServedService
from dubbo.rpc import Invocation, Result
from dubbo.rpc.client import proxy
from dubbo.rpc.definition import Method, Parameter, RpcType, Service
from dubbo.rpc.server import ServiceInvoker
from dubbo.serialization.hessian2 import Hessian2Serialization
from dubbo.url import URL

pytestmark = pytest.mark.anyio


def _request_body(method: str, descriptor: str, *arguments: Any) -> bytes:
    values = ("2.0.2", "com.example.UserService", "0.0.0", method, descriptor, *arguments, {})
    return hessian2.dumps_many(values)


async def _receive(sock: socket.socket, size: int) -> bytes:
    """Return the next ``size`` bytes from the non-blocking ``sock``, or fewer if the peer closes it first."""
    received = b""
    while len(received) < size and (chunk := await asyncio.get_running_loop().sock_recv(sock, size - len(received))):
        received += chunk
    return received


async def _response(sock: socket.socket) -> tuple[int, int, int, bytes]:
    _, flags, status, request_id, length = struct.unpack(">HBBqI", await _receive(sock, 16))
    return flags, status, request_id, await _receive(sock, length)


class _Broken(ServiceInvoker):
    async def invoke(self, invocation: Invocation):
        raise RuntimeError("broken")


async def test_an_invoker_that_raises_answers_service_error_and_is_logged(
    protocol: DubboProtocol, impl, refer, user_service, caplog
) -> None:
    url = URL.parse("dubbo://127.0.0.1:0/com.example.UserService")
    exporter = await protocol.export(url, dubbo.get_definition(user_service), _Broken.from_implementation(impl, url))
    users = await refer(protocol, exporter)

    with pytest.raises(RpcError, match=r"^INTERNAL: SERVICE_ERROR: RuntimeError: broken$"):
        await users.find("alice", hessian2.Long(1))

    [record] = [record for record in caplog.records if "raised instead of returning a result" in record.getMessage()]
    assert (record.levelname, str(record.exc_info[1])) == ("ERROR", "broken")


class _Refusing(ServiceInvoker):
    async def invoke(self, invocation: Invocation):
        return Result(error=RpcError(Status.UNAVAILABLE, "full"))


async def test_a_refused_call_is_answered_as_a_full_provider_that_callers_retry(
    protocol: DubboProtocol, impl, refer, user_service
) -> None:
    url = URL.parse("dubbo://127.0.0.1:0/com.example.UserService")
    exporter = await protocol.export(url, dubbo.get_definition(user_service), _Refusing.from_implementation(impl, url))
    users = await refer(protocol, exporter)

    with pytest.raises(RpcError) as caught:
        await users.find("alice", hessian2.Long(1))

    assert not isinstance(caught.value, RemoteError)
    assert caught.value.status is Status.UNAVAILABLE
    assert caught.value.message == "SERVER_THREADPOOL_EXHAUSTED_ERROR: full"


# Keeps the frames given on stdin in flight over CONNECTIONS connections to PORT until ANSWERS answers arrived, each
# sent again once answered, and prints the statuses of the answers as JSON; 30 seconds bound a server that stalls. It runs in a process of its own, as a load does: one sharing
# the event loop or the GIL of the server reads answers too late to catch it counting calls already answered.
_LOAD = """
import json, selectors, socket, struct, sys, time

port, connections, answers = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
frames = json.load(sys.stdin)
frames = [bytes.fromhex(frame) for frame in frames]
socks = [socket.create_connection(("127.0.0.1", port)) for _ in range(connections)]
statuses = []
with selectors.DefaultSelector() as selector:
    for index, sock in enumerate(socks):
        sock.sendall(b"".join(frames[index::connections]))
        selector.register(sock, selectors.EVENT_READ, bytearray())
    deadline = time.monotonic() + 30
    while len(statuses) < answers and time.monotonic() < deadline:
        for key, _ in selector.select(timeout=1):
            received = key.data
            received += key.fileobj.recv(65536)
            while len(received) >= 16 and len(received) >= 16 + int.from_bytes(received[12:16], "big"):
                _, flags, status, request_id, length = struct.unpack(">HBBqI", received[:16])
                del received[: 16 + length]
                if not flags & 0x80:
                    statuses.append(status)
                    key.fileobj.sendall(frames[request_id])
print(json.dumps(statuses))
"""


@pytest.mark.skipif(importlib.util.find_spec("uvloop") is None, reason="needs uvloop")
@pytest.mark.parametrize("anyio_backend", [pytest.param(("asyncio", {"use_uvloop": True}), id="uvloop")])
async def test_calls_answered_leave_room_at_once_for_as_many_more(protocol: DubboProtocol, impl, export, frame) -> None:
    # On uvloop, the next requests may be read before the callbacks of the calls just answered run.
    limit = 32
    exporter = await export(protocol, impl, f"?max-concurrent-calls={limit}")
    frames = [frame(0xC2, i, _request_body("find", "Ljava/lang/String;J", "alice", 1)).hex() for i in range(limit)]

    load = await anyio.run_process(
        [sys.executable, "-c", _LOAD, str(exporter.url.port), "8", "2000"], input=json.dumps(frames).encode()
    )

    statuses = json.loads(load.stdout)
    assert len(statuses) >= 2000
    assert set(statuses) == {20}


@pytest.mark.skipif(sys.version_info < (3, 12), reason="needs asyncio.eager_task_factory")
async def test_a_call_finished_without_suspending_leaves_room_for_the_next_at_once(
    protocol: DubboProtocol, impl, export, frame
) -> None:
    # An eager task factory runs a call that never awaits to completion inside create_task(), before the
    # server counts it; counting it regardless left a call already done occupying the one room there was.
    asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
    exporter = await export(protocol, impl, "?max-concurrent-calls=1")
    body = _request_body("find", "Ljava/lang/String;J", "alice", 1)

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 1, body) + frame(0xC2, 2, body))
        sock.setblocking(False)
        _, first_status, _, _ = await _response(sock)
        _, second_status, _, _ = await _response(sock)

    assert (first_status, second_status) == (20, 20)


@pytest.mark.parametrize("timeout", ["50", 50], ids=["text", "integer"])
async def test_a_handler_ends_at_the_timeout_of_its_caller(
    protocol: DubboProtocol, impl, export, frame, timeout: str | int
) -> None:
    exporter = await export(protocol, impl)
    body = hessian2.dumps_many(("2.0.2", "com.example.UserService", "0.0.0", "sleep", "", {"timeout": timeout}))

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 5, body))
        sock.setblocking(False)
        _, status, request_id, _ = await _response(sock)

    assert (status, request_id) == (31, 5)
    assert impl.started.is_set()
    assert not impl.released.is_set()


def _committing(implementation_type: type) -> Any:
    class Committing(implementation_type):
        def __init__(self) -> None:
            super().__init__()
            self.committing, self.committed = anyio.Event(), anyio.Event()

        async def sleep(self) -> str:
            with anyio.CancelScope(shield=True):
                self.committing.set()
                await anyio.sleep(0.2)
                self.committed.set()
            await anyio.sleep_forever()
            return "never"

    return Committing()


async def test_a_handler_past_the_timeout_of_its_caller_finishes_its_shielded_work_first(
    protocol: DubboProtocol, implementation_type, export, frame
) -> None:
    impl = _committing(implementation_type)
    exporter = await export(protocol, impl)
    body = hessian2.dumps_many(("2.0.2", "com.example.UserService", "0.0.0", "sleep", "", {"timeout": "50"}))

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 5, body))
        sock.setblocking(False)
        _, status, request_id, _ = await _response(sock)

    assert (status, request_id, impl.committed.is_set()) == (31, 5, True)


async def test_a_handler_whose_caller_leaves_finishes_its_shielded_work_first(
    protocol: DubboProtocol, implementation_type, export, frame
) -> None:
    impl = _committing(implementation_type)
    exporter = await export(protocol, impl)
    body = hessian2.dumps_many(("2.0.2", "com.example.UserService", "0.0.0", "sleep", "", {}))

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 5, body))
        with anyio.fail_after(2):
            await impl.committing.wait()

    with anyio.fail_after(2):
        await impl.committed.wait()


async def test_a_timeout_too_large_for_seconds_leaves_the_call_unbounded(
    protocol: DubboProtocol, impl, export, frame
) -> None:
    exporter = await export(protocol, impl)
    body = hessian2.dumps_many(
        ("2.0.2", "com.example.UserService", "0.0.0", "forget", "Ljava/lang/String;", "bob", {"timeout": "9" * 400})
    )

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 5, body))
        sock.setblocking(False)
        _, status, request_id, _ = await _response(sock)

    assert (status, request_id, impl.forgotten) == (20, 5, ["bob"])


async def test_closing_aborts_a_connection_whose_peer_stops_reading(
    protocol: DubboProtocol, export, implementation_type, user_type, address_type, frame
) -> None:
    answered, closed = anyio.Event(), anyio.Event()

    class Answering(implementation_type):
        async def find(self, name: str, user_id: int) -> Any:
            answered.set()
            return user_type(name=name, user_id=user_id, address=address_type(city="Hangzhou"))

    async def close() -> None:
        await protocol.aclose()
        closed.set()

    exporter = await export(protocol, Answering(), "?shutwait=0")
    request = frame(0xC2, 1, _request_body("find", "Ljava/lang/String;J", "x" * (4 * 1024 * 1024), 1))
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.connect(("127.0.0.1", exporter.url.port))
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_sendall(sock, request)
        await answered.wait()
        await anyio.wait_all_tasks_blocked()

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(close)
            with anyio.move_on_after(3):
                await closed.wait()
            closed_in_time = closed.is_set()
            sock.close()

    assert closed_in_time


async def test_a_cancelled_close_aborts_a_connection_whose_peer_stops_reading_at_once(
    protocol: DubboProtocol, export, implementation_type, user_type, address_type, frame, on_time, monkeypatch
) -> None:
    # A graceful close waits this long for the peer to read the response.
    monkeypatch.setattr(async_module, "_CLOSE_GRACE", 5)
    answered = anyio.Event()

    class Answering(implementation_type):
        async def find(self, name: str, user_id: int) -> Any:
            answered.set()
            return user_type(name=name, user_id=user_id, address=address_type(city="Hangzhou"))

    exporter = await export(protocol, Answering(), "?shutwait=0")
    request = frame(0xC2, 1, _request_body("find", "Ljava/lang/String;J", "x" * (4 * 1024 * 1024), 1))
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.connect(("127.0.0.1", exporter.url.port))
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_sendall(sock, request)
        await answered.wait()
        await anyio.wait_all_tasks_blocked()

        started = anyio.current_time()
        with anyio.CancelScope() as scope:
            scope.cancel()
            await protocol.aclose()

    on_time(anyio.current_time() - started, 0)


async def test_a_call_waiting_to_write_its_answer_leaves_its_room_to_another(
    protocol: DubboProtocol, export, implementation_type, user_type, address_type, frame
) -> None:
    gates = {name: anyio.Event() for name in "abc"}
    started = {name: anyio.Event() for name in "abc"}

    class Gated(implementation_type):
        async def find(self, name: str, user_id: int) -> Any:
            return user_type(name=name, user_id=user_id, address=address_type(city="Hangzhou"))

        async def forget(self, name: str) -> None:
            started[name].set()
            await gates[name].wait()

    def forget(request_id: int, name: str) -> bytes:
        return frame(0xC2, request_id, _request_body("forget", "Ljava/lang/String;", name))

    exporter = await export(protocol, Gated(), "?max-concurrent-calls=2")
    large = frame(0xC2, 1, _request_body("find", "Ljava/lang/String;J", "x" * (4 * 1024 * 1024), 1))
    with socket.socket() as slow, socket.create_connection(("127.0.0.1", exporter.url.port)) as other:
        # The peer that reads nothing takes the large answer of the first call, and the second waits to write its own.
        slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        slow.connect(("127.0.0.1", exporter.url.port))
        slow.setblocking(False)
        await asyncio.get_running_loop().sock_sendall(slow, large + forget(2, "a"))
        await started["a"].wait()
        gates["a"].set()
        await anyio.wait_all_tasks_blocked()

        other.sendall(forget(3, "b") + forget(4, "c"))
        other.setblocking(False)
        with anyio.fail_after(2):
            await started["b"].wait()
            await started["c"].wait()
        gates["b"].set()
        gates["c"].set()
        answers = sorted([(await _response(other))[1:3], (await _response(other))[1:3]])

    assert answers == [(20, 3), (20, 4)]


async def test_a_call_cancelled_as_its_service_stops_is_answered_at_once_for_its_caller_to_retry(
    protocol: DubboProtocol, impl, export, frame, on_time
) -> None:
    exporter = await export(protocol, impl, "?shutwait=100")
    body = hessian2.dumps_many(("2.0.2", "com.example.UserService", "0.0.0", "sleep", "", {}))

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 5, body))
        sock.setblocking(False)
        await impl.started.wait()
        started = anyio.current_time()
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(exporter.aclose)
            with anyio.fail_after(2):
                _, status, request_id, message = await _response(sock)
            answered = anyio.current_time()

    # CHANNEL_INACTIVE, which a consumer takes as a provider gone before it answered.
    assert (status, request_id, impl.cancelled.is_set()) == (35, 5, True)
    assert hessian2.loads(message) == "the provider stopped serving the call"
    on_time(answered - started, 0.1)


async def test_a_oneway_request_runs_without_sending_a_response(protocol, impl, export, frame):
    exporter = await export(protocol, impl)
    oneway = frame(0x82, 1, _request_body("forget", "Ljava/lang/String;", "bob"))
    twoway = frame(0xC2, 2, _request_body("forget", "Ljava/lang/String;", "alice"))

    async with await anyio.connect_tcp("127.0.0.1", exporter.url.port) as stream:
        await stream.send(oneway)
        await anyio.wait_all_tasks_blocked()
        await stream.send(twoway)
        reader = BufferedByteReceiveStream(stream)
        header = await reader.receive_exactly(16)
        _, flags, status, request_id, length = struct.unpack(">HBBqI", header)
        await reader.receive_exactly(length)

    assert (flags, status, request_id) == (2, 20, 2)
    assert impl.forgotten == ["bob", "alice"]


async def test_a_request_that_cannot_be_read_is_answered_bad_request(
    protocol: DubboProtocol, impl, export, frame
) -> None:
    exporter = await export(protocol, impl)

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 9, hessian2.dumps_many(["not", "a", "request"])))
        sock.setblocking(False)
        header = await _receive(sock, 16)

    magic, flags, status, request_id, _ = struct.unpack(">HBBqI", header)
    assert (magic, flags & 0x80, status, request_id) == (0xDABB, 0, 40, 9)


async def test_a_one_way_request_that_cannot_be_read_is_not_answered(
    protocol: DubboProtocol, impl, export, frame
) -> None:
    exporter = await export(protocol, impl)
    request = hessian2.dumps_many(
        ("2.0.2", "com.example.UserService", "0.0.0", "forget", "Ljava/lang/String;", "bob", {})
    )

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0x82, 8, hessian2.dumps_many(["not", "a", "request"])) + frame(0xC2, 9, request))
        sock.setblocking(False)
        _, status, request_id, _ = await _response(sock)

    # The first answer is the one to the request that wants one.
    assert (status, request_id) == (20, 9)


@pytest.mark.parametrize(
    ("method", "descriptor"), [("find", "Ljava/lang/String;I"), ("find", ""), ("missing", "")], ids=repr
)
async def test_a_request_whose_descriptor_matches_no_method_is_not_found(
    protocol: DubboProtocol, impl, method: str, descriptor: str, export, frame
) -> None:
    exporter = await export(protocol, impl)

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 3, _request_body(method, descriptor, "bob", 1)))
        sock.setblocking(False)
        _, status, request_id, body = await _response(sock)

    assert (status, request_id) == (60, 3)
    assert f"{method}({descriptor})" in hessian2.loads(body)


@pytest.mark.parametrize("arguments", [(1, 7), ("bob", "seven")], ids=repr)
async def test_arguments_of_other_types_are_answered_bad_request(
    protocol: DubboProtocol, impl, arguments: tuple[Any, ...], export, frame
) -> None:
    exporter = await export(protocol, impl)

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 4, _request_body("find", "Ljava/lang/String;J", *arguments)))
        sock.setblocking(False)
        _, status, _, body = await _response(sock)

    assert status == 40
    assert "cannot read the request" in hessian2.loads(body)


async def test_a_group_that_is_no_text_is_answered_bad_request(protocol: DubboProtocol, impl, export, frame) -> None:
    exporter = await export(protocol, impl)
    values = ("2.0.2", "com.example.UserService", "0.0.0", "find", "Ljava/lang/String;J", "bob", 1, {"group": ["a"]})

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 6, hessian2.dumps_many(values)))
        sock.setblocking(False)
        _, status, _, _ = await _response(sock)

    assert status == 40


@pytest.mark.parametrize(
    ("path", "attachments"), [("com.example.Other", {}), ("com.example.UserService", {"group": "missing"})], ids=repr
)
async def test_echo_answers_only_for_exported_services(
    protocol: DubboProtocol, impl, path: str, attachments: dict[str, str], export, frame
) -> None:
    exporter = await export(protocol, impl)
    values = ("2.0.2", path, "0.0.0", "$echo", "Ljava/lang/Object;", "ping", attachments)

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 7, hessian2.dumps_many(values)))
        sock.setblocking(False)
        _, status, _, _ = await _response(sock)

    assert status == 60


@pytest.mark.parametrize(("serialization_id", "name"), [(23, "fastjson2 (23)"), (30, "serialization 30")])
async def test_a_request_in_another_serialization_is_answered_with_a_serialization_error(
    protocol: DubboProtocol, impl, serialization_id: int, name: str, export, frame
) -> None:
    exporter = await export(protocol, impl)

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC0 | serialization_id, 5, b"{}"))
        sock.setblocking(False)
        header = await _receive(sock, 16)
        _, flags, status, request_id, length = struct.unpack(">HBBqI", header)
        body = await _receive(sock, length)

    assert (flags & 0x1F, status, request_id) == (2, 25, 5)
    assert hessian2.loads(body) == f"the request is in {name}, but this server reads hessian2 (2)"


async def test_a_handler_sees_an_ipv6_caller_with_its_host_in_brackets(
    protocol: DubboProtocol, implementation_type, user_service
) -> None:
    peers: list[str | None] = []

    class Recording(implementation_type):
        async def find(self, name: str, user_id: int) -> Any:
            peers.append(dubbo.incoming().peer)
            return None

    url = URL.parse("dubbo://[::1]:0/com.example.UserService")
    definition = dubbo.get_definition(user_service)
    exporter = await protocol.export(url, definition, ServiceInvoker.from_implementation(Recording(), url))
    caller = URL.parse(f"dubbo://[::1]:{exporter.url.port}/com.example.UserService")
    users = proxy(user_service, (await protocol.refer(caller, definition)).invoke)

    await users.find("bob", hessian2.Long(1))

    assert (peers[0] or "").startswith("[::1]:")


async def test_a_tls_handshake_takes_at_most_the_ssl_handshake_timeout(protocol: DubboProtocol, impl, export) -> None:
    certificates = Path(__file__).resolve().parents[3] / "certificates"
    query = (
        f"?ssl-enabled=true&tls-cert-file={certificates / 'localhost-cert.pem'}"
        f"&tls-key-file={certificates / 'localhost-key.pem'}&ssl-handshake-timeout=100"
    )
    exporter = await export(protocol, impl, query)

    # A client that never starts its handshake.
    async with await anyio.connect_tcp("127.0.0.1", exporter.url.port) as stream:
        with anyio.fail_after(5), pytest.raises((anyio.EndOfStream, anyio.BrokenResourceError)):
            await stream.receive()


@pytest.mark.parametrize("types", [None, []], ids=["null-types", "no-types"])
async def test_a_generic_call_without_arguments_may_send_null_for_them(
    protocol: DubboProtocol, impl, export, frame, types
) -> None:
    exporter = await export(protocol, impl)
    impl.released.set()
    descriptor = "Ljava/lang/String;[Ljava/lang/String;[Ljava/lang/Object;"

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 5, _request_body("$invoke", descriptor, "sleep", types, None)))
        sock.setblocking(False)
        _, status, request_id, _ = await _response(sock)

    assert (status, request_id) == (20, 5)
    assert impl.started.is_set()


async def test_a_value_the_server_cannot_encode_fails_its_call_alone(protocol, implementation_type, export, refer):
    class Unencodable(implementation_type):
        async def find(self, name, user_id):
            return object() if name == "unencodable" else await super().find(name, user_id)

    users = await refer(protocol, await export(protocol, Unencodable()))

    with pytest.raises(RpcError, match="cannot encode the response") as raised:
        await users.find("unencodable", hessian2.Long(1))
    found = await users.find("bob", hessian2.Long(1))

    assert (raised.value.status, found.name) == (Status.INTERNAL, "bob")


@pytest.mark.skipif(sys.platform == "win32", reason="the sweep does not settle on the proactor event loop of Windows")
async def test_closing_a_server_with_calls_in_flight_leaves_nothing_open_whenever_cancelled(
    export, refer, implementation_type, cancel_at_every_step
) -> None:
    impls: list[Any] = []
    ports: list[int] = []

    async def run() -> None:
        impl = implementation_type()
        impls[:], ports[:] = [impl], []
        async with DubboProtocol() as protocol:
            exporter = await export(protocol, impl, "?shutwait=500")
            ports.append(exporter.url.port)
            users = await refer(protocol, exporter)

            async def call() -> None:
                with pytest.raises(RpcError):
                    await users.sleep()

            async with anyio.create_task_group() as calls:
                calls.start_soon(call)
                await impl.started.wait()
                # The close finds the call running, which waits out the shutwait and is cancelled.
                await protocol.aclose()

    async def check(completed: bool) -> None:
        [impl] = impls
        if impl.started.is_set():
            # A handler that began is cancelled once the server is closed.
            assert impl.cancelled.is_set()
        for port in ports:
            with pytest.raises(OSError, match="All connection attempts failed"):
                await anyio.connect_tcp("127.0.0.1", port)
        assert not completed or impl.started.is_set()

    await cancel_at_every_step(run, check)


async def test_a_response_larger_than_the_payload_fails_its_call_alone_as_bad_response(
    protocol: DubboProtocol, export, refer, implementation_type, user_type, address_type
) -> None:
    class Wide(implementation_type):
        async def find(self, name: str, user_id: int) -> Any:
            return user_type(
                name=name, user_id=user_id, address=address_type(city="c" * (1 if name == "small" else 4096))
            )

    exporter = await export(protocol, Wide(), "?payload=2048")
    users = await refer(protocol, exporter)

    with pytest.raises(
        RpcError, match="BAD_RESPONSE: the body has 4188 bytes, more than the 2048 the connection allows"
    ) as failed:
        await users.find("wide", 1)

    assert failed.value.status is Status.INTERNAL
    assert (await users.find("small", 1)).address.city == "c"


def _server(query: str = "") -> DubboServer:
    url = URL.parse(f"dubbo://127.0.0.1:0/com.example.UserService?{query}")
    return DubboServer(url, Hessian2Serialization(url), 2)


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("dubbo:///com.example.UserService", "needs a host to listen on"),
        ("dubbo://127.0.0.1:0/com.example.UserService?max-concurrent-calls=-1", "must not be negative"),
    ],
    ids=["no-host", "negative-limit"],
)
def test_a_server_refuses_a_url_it_cannot_serve_with(url: str, message: str) -> None:
    parsed = URL.parse(url)

    with pytest.raises(ValueError, match=message):
        DubboServer(parsed, Hessian2Serialization(parsed), 2)


async def test_a_server_refuses_a_second_service_of_the_same_path_group_and_version_and_streaming_methods(
    user_service, impl
) -> None:
    definition = dubbo.get_definition(user_service)
    url = URL.parse("dubbo://127.0.0.1:0/com.example.UserService")
    served = ServedService(
        interface="com.example.UserService",
        group="",
        version="",
        invoker=ServiceInvoker.from_implementation(impl, url),
    )
    streaming = Service(
        interface="com.example.Stream",
        methods=[
            Method(
                name="watch",
                rpc_type=RpcType.SERVER_STREAM,
                request=(Parameter(name="key", type=str),),
                response=str,
            )
        ],
    )

    async with _server() as server:
        server.add(served, definition)

        with pytest.raises(ValueError, match="is already exported"):
            server.add(served, definition)
        with pytest.raises(TypeError, match="Dubbo carries unary calls, but watch is server_stream"):
            server.add(
                ServedService(interface="com.example.Stream", group="", version="", invoker=served.invoker), streaming
            )


async def test_a_server_checks_that_a_service_asks_for_the_settings_it_runs_with() -> None:
    async with _server("serialization=hessian2&max-concurrent-calls=5") as server:
        server.check(
            URL.parse("dubbo://127.0.0.1:0/com.example.UserService?serialization=hessian2&max-concurrent-calls=5")
        )

        with pytest.raises(ValueError, match="runs with another serialization or settings"):
            server.check(
                URL.parse("dubbo://127.0.0.1:0/com.example.UserService?serialization=hessian2&max-concurrent-calls=6")
            )
        with pytest.raises(ValueError, match="runs with another serialization or settings"):
            server.check(
                URL.parse(
                    "dubbo://127.0.0.1:0/com.example.UserService?serialization=hessian2&max-concurrent-calls=5&payload=1000"
                )
            )


class _Denying(ServiceInvoker):
    async def invoke(self, invocation: Invocation):
        raise RpcError(Status.PERMISSION_DENIED, "not allowed")


async def test_an_invoker_that_raises_an_rpc_error_answers_it_without_logging_a_failure(
    protocol: DubboProtocol, impl, refer, user_service, caplog
) -> None:
    url = URL.parse("dubbo://127.0.0.1:0/com.example.UserService")
    exporter = await protocol.export(url, dubbo.get_definition(user_service), _Denying.from_implementation(impl, url))
    users = await refer(protocol, exporter)

    with pytest.raises(RpcError, match="not allowed"):
        await users.find("alice", hessian2.Long(1))

    assert not [record for record in caplog.records if "raised instead of returning a result" in record.getMessage()]


@pytest.mark.parametrize(
    ("version", "attachments"), [("2.0.2", {"dubbo": "2.0.2"}), ("2.0.1", None)], ids=["with-attachments", "without"]
)
async def test_a_response_carries_attachments_only_for_a_consumer_that_reads_them(
    protocol: DubboProtocol, impl, export, frame, version: str, attachments: dict[str, str] | None
) -> None:
    exporter = await export(protocol, impl)
    body = hessian2.dumps_many((version, "com.example.UserService", "0.0.0", "forget", "Ljava/lang/String;", "bob", {}))

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0xC2, 5, body))
        sock.setblocking(False)
        _, status, _, answer = await _response(sock)

    expected = hessian2.dumps_many([5, attachments]) if attachments else hessian2.dumps(2)
    assert (status, answer) == (20, expected)


async def test_a_server_takes_requests_alone_and_answers_the_request_after_a_response_it_is_sent(
    protocol: DubboProtocol, impl, export, frame
) -> None:
    exporter = await export(protocol, impl)
    request = hessian2.dumps_many(
        ("2.0.2", "com.example.UserService", "0.0.0", "forget", "Ljava/lang/String;", "bob", {})
    )

    with socket.create_connection(("127.0.0.1", exporter.url.port)) as sock:
        sock.sendall(frame(0x02, 4, hessian2.dumps(2), status=20) + frame(0xC2, 5, request))
        sock.setblocking(False)
        _, status, request_id, _ = await _response(sock)

    assert (status, request_id, impl.forgotten) == (20, 5, ["bob"])


async def test_a_server_that_is_not_listening_has_no_address_and_closes_without_effect() -> None:
    server = _server()

    with pytest.raises(RuntimeError, match="the Dubbo server is not listening"):
        _ = server.address
    await server.aclose()
    await server.aclose()


async def test_a_server_refuses_a_group_that_takes_a_method_with_other_python_types_for_the_same_java_ones(
    impl,
) -> None:
    def service(parameter_type: Any) -> Service:
        method = Method(name="find", request=(Parameter(name="meta", type=parameter_type),), response=str)
        return Service(interface="com.example.Lookup", methods=[method])

    url = URL.parse("dubbo://127.0.0.1:0/com.example.Lookup")

    def served(group: str) -> ServedService:
        return ServedService(
            interface="com.example.Lookup",
            group=group,
            version="",
            invoker=ServiceInvoker.from_implementation(impl, url),
        )

    async with _server() as server:
        server.add(served("a"), service(dict[str, str]))

        with pytest.raises(
            ValueError, match=r"com\.example\.Lookup\.find\(.*\) is exported elsewhere with other parameter types"
        ):
            server.add(served("b"), service(dict[str, int]))
