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
import math
import struct
from typing import Any

import anyio
import pytest

from dubbo.protocol.dubbo.connection import ConnectionSettings, DubboConnection, EventBodies
from dubbo.serialization.hessian2 import Hessian2Serialization
from dubbo.url import URL
from dubbo.utils.net import READ_BUFFER_SIZE, read_buffer

pytestmark = pytest.mark.anyio


class _Transport(asyncio.Transport):
    def __init__(self) -> None:
        super().__init__()
        self.reading = True

    def get_extra_info(self, name: str, default: Any = None) -> Any:
        return default

    def is_closing(self) -> bool:
        return False

    def pause_reading(self) -> None:
        self.reading = False

    def resume_reading(self) -> None:
        self.reading = True

    def write(self, data: Any) -> None:
        pass

    def close(self) -> None:
        pass


def _connection(
    transport: asyncio.Transport,
    frames: list[bytes],
    *,
    pause_reading: bool = False,
    on_frame: Any = None,
    header_timeout: float = math.inf,
    heartbeat: float | None = None,
) -> DubboConnection:
    connection = DubboConnection(
        on_frame=on_frame or (lambda _connection, _flags, _status, _request_id, body: frames.append(body)),
        on_closed=lambda _connection: None,
        serialization_id=2,
        events=EventBodies.from_serialization(Hessian2Serialization(URL(protocol="dubbo"))),
        heartbeat=heartbeat,
        idle_timeout=60.0,
        header_timeout=header_timeout,
        max_body=8 * 1024 * 1024,
        pause_reading=pause_reading,
    )
    connection.connection_made(transport)
    return connection


def _receive(connection: DubboConnection, data: bytes) -> None:
    """Hand ``data`` to the connection as a transport does: as much at a time as the buffer it offers takes."""
    while data:
        buffer = connection.get_buffer(-1)
        count = min(len(buffer), len(data))
        buffer[:count] = data[:count]
        connection.buffer_updated(count)
        data = data[count:]


async def test_a_header_partly_received_takes_no_room_for_a_body() -> None:
    frames: list[bytes] = []
    connection = _connection(_Transport(), frames)
    frame = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, 6) + b"abcdef"

    _receive(connection, frame[:2])

    assert len(connection.get_buffer(-1).obj) == 16
    _receive(connection, frame[2:])
    assert frames == [b"abcdef"]
    connection.connection_lost(None)


class _Aborting(_Transport):
    def __init__(self) -> None:
        super().__init__()
        self.aborted: float | None = None

    def abort(self) -> None:
        self.aborted = anyio.current_time()


@pytest.mark.parametrize("sent", [2, 15])
async def test_a_header_that_stays_partly_received_closes_the_connection_at_its_deadline(sent: int) -> None:
    transport = _Aborting()
    connection = _connection(transport, [], header_timeout=1.0)
    frame = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, 6) + b"abcdef"
    started = anyio.current_time()

    _receive(connection, frame[:sent])
    await anyio.sleep(1.1)

    assert transport.aborted == started + 1
    connection.connection_lost(None)


@pytest.mark.parametrize("sent", [16, 20])
async def test_a_body_partly_received_is_left_to_the_idle_timeout(sent: int) -> None:
    transport = _Aborting()
    connection = _connection(transport, [], header_timeout=1.0)
    frame = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, 6) + b"abcdef"

    _receive(connection, frame[:sent])
    await anyio.sleep(3)

    assert transport.aborted is None
    connection.connection_lost(None)


async def test_bytes_that_keep_coming_do_not_move_the_deadline_of_their_header() -> None:
    transport = _Aborting()
    connection = _connection(transport, [], header_timeout=1.0)
    frame = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, 6) + b"abcdef"
    started = anyio.current_time()

    for byte in frame[:8]:
        _receive(connection, bytes([byte]))
        await anyio.sleep(0.15)

    assert transport.aborted == started + 1
    connection.connection_lost(None)


async def test_each_header_has_its_deadline_from_its_own_first_byte() -> None:
    frames: list[bytes] = []
    transport = _Aborting()
    connection = _connection(transport, frames, header_timeout=1.0)
    frame = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, 6) + b"abcdef"
    started = anyio.current_time()

    _receive(connection, frame[:4])
    await anyio.sleep(0.6)
    _receive(connection, frame[4:] + frame[:4])
    await anyio.sleep(0.6)
    still_open = transport.aborted is None
    await anyio.sleep(0.6)

    assert (frames, still_open, transport.aborted) == ([b"abcdef"], True, pytest.approx(started + 1.6))
    connection.connection_lost(None)


async def test_a_header_after_a_large_frame_has_its_deadline_from_its_own_first_byte() -> None:
    frames: list[bytes] = []
    transport = _Aborting()
    connection = _connection(transport, frames, header_timeout=1.0)
    large = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, READ_BUFFER_SIZE) + bytes(READ_BUFFER_SIZE)
    frame = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 2, 6) + b"abcdef"

    # The large frame fills the connection's own buffer, whose last bytes start the next header.
    _receive(connection, large[:20])
    _receive(connection, large[20:] + frame[:4])
    started = anyio.current_time()
    await anyio.sleep(0.6)
    _receive(connection, frame[4:] + frame[:4])
    await anyio.sleep(0.6)
    still_open = transport.aborted is None
    await anyio.sleep(0.6)

    assert (len(frames), frames[-1], still_open) == (2, b"abcdef", True)
    assert transport.aborted == pytest.approx(started + 1.6)
    connection.connection_lost(None)


async def test_a_header_received_whole_leaves_no_deadline_behind() -> None:
    frames: list[bytes] = []
    transport = _Aborting()
    connection = _connection(transport, frames, header_timeout=1.0)
    frame = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, 6) + b"abcdef"

    _receive(connection, frame[:4])
    _receive(connection, frame[4:])
    await anyio.sleep(3)

    assert (frames, transport.aborted) == ([b"abcdef"], None)
    connection.connection_lost(None)


async def test_a_frame_takes_memory_as_its_bytes_arrive() -> None:
    frames: list[bytes] = []
    connection = _connection(_Transport(), frames)
    size = 8 * 1024 * 1024

    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, size))

    assert len(connection.get_buffer(-1)) < 256 * 1024
    for _ in range(size // 65536):
        _receive(connection, b"x" * 65536)
    assert frames == [b"x" * size]
    connection.connection_lost(None)


async def test_a_connection_keeps_no_buffer_of_its_own_once_a_large_frame_is_handled() -> None:
    frames: list[bytes] = []
    connection = _connection(_Transport(), frames)
    size = 3 * 1024 * 1024

    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, size))
    for _ in range(size // 65536):
        _receive(connection, b"x" * 65536)

    assert len(frames[0]) == size
    assert connection.get_buffer(-1).obj is read_buffer().obj
    connection.connection_lost(None)


async def test_a_partly_received_frame_survives_another_connection_reading_into_the_shared_buffer() -> None:
    first: list[bytes] = []
    second: list[bytes] = []
    one = _connection(_Transport(), first)
    other = _connection(_Transport(), second)
    frame = struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, 6) + b"abcdef"

    _receive(one, frame[:15])
    _receive(other, struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 2, 6) + b"zzzzzz")
    _receive(one, frame[15:])

    assert (first, second) == ([b"abcdef"], [b"zzzzzz"])
    one.connection_lost(None)
    other.connection_lost(None)


async def test_a_server_connection_stops_reading_while_it_cannot_write() -> None:
    transport = _Transport()
    connection = _connection(transport, [], pause_reading=True)

    connection.pause_writing()
    assert not transport.reading
    connection.resume_writing()
    assert transport.reading
    connection.connection_lost(None)


async def test_a_response_too_large_fails_alone_and_the_connection_carries_on() -> None:
    frames: list[bytes | None] = []
    closed: list[bool] = []

    class Closing(_Transport):
        def close(self) -> None:
            closed.append(True)

    connection = _connection(Closing(), frames)
    too_large = 8 * 1024 * 1024 + 1
    header = struct.pack(">HBBqI", 0xDABB, 0x02, 20, 1, too_large)

    _receive(connection, header + b"x" * 1000)
    rest = too_large - 1000
    while rest > 65536:
        _receive(connection, b"x" * 65536)
        rest -= 65536
    _receive(connection, b"x" * rest + struct.pack(">HBBqI", 0xDABB, 0x02, 20, 2, 3) + b"abc")

    assert (frames, closed) == ([None, b"abc"], [])
    connection.connection_lost(None)


async def test_a_request_too_large_closes_the_connection() -> None:
    frames: list[bytes | None] = []
    closed: list[bool] = []

    class Closing(_Transport):
        def close(self) -> None:
            closed.append(True)

    connection = _connection(Closing(), frames)

    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, 8 * 1024 * 1024 + 1))

    assert (frames, closed) == ([], [True])
    connection.connection_lost(None)


async def test_an_event_response_too_large_is_dropped_without_failing_a_call() -> None:
    frames: list[bytes | None] = []
    connection = _connection(_Transport(), frames)
    too_large = 8 * 1024 * 1024 + 1

    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0x22, 20, 1, too_large) + b"x" * 1000)
    rest = too_large - 1000
    while rest > 65536:
        _receive(connection, b"x" * 65536)
        rest -= 65536
    _receive(connection, b"x" * rest + struct.pack(">HBBqI", 0xDABB, 0x02, 20, 2, 3) + b"abc")

    assert frames == [b"abc"]
    connection.connection_lost(None)


async def test_frames_pipelined_after_a_large_one_are_kept_as_the_buffer_moves_on() -> None:
    frames: list[bytes | None] = []
    connection = _connection(_Transport(), frames)
    size = 100_000
    following = struct.pack(">HBBqI", 0xDABB, 0x02, 20, 2, 6) + b"abcdef"

    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0x02, 20, 1, size) + b"x" * 15)
    _receive(connection, b"x" * 65_500)
    _receive(connection, b"x" * (size - 65_515) + following[:10])
    _receive(connection, following[10:])

    assert frames == [b"x" * size, b"abcdef"]
    connection.connection_lost(None)


async def test_a_frame_handler_that_raises_closes_the_connection_and_is_logged(caplog) -> None:
    closed: list[bool] = []

    class Closing(_Transport):
        def close(self) -> None:
            closed.append(True)

    def refuse(*_: object) -> None:
        raise RuntimeError("cannot handle")

    connection = _connection(Closing(), [], on_frame=refuse)

    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0x02, 20, 1, 3) + b"abc")

    assert closed == [True]
    [record] = caplog.records
    assert (record.levelname, record.exc_info[1].args) == ("ERROR", ("cannot handle",))
    connection.connection_lost(None)


@pytest.mark.parametrize("body", [b"\x05ab", b"", b"\x04some"], ids=["truncated", "empty", "unknown-event"])
async def test_an_event_that_is_not_readable_or_not_known_leaves_the_connection_as_it_was(body: bytes) -> None:
    written: list[bytes] = []
    closed: list[bool] = []

    class Recording(_Transport):
        def write(self, data: Any) -> None:
            written.append(bytes(data))

        def close(self) -> None:
            closed.append(True)

    connection = _connection(Recording(), [])

    # An event request, in the serialization of the connection, that wants no answer.
    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0xA2, 0, 7, len(body)) + body)

    assert (written, closed, connection.readonly) == ([], [], False)
    connection.connection_lost(None)


async def test_an_event_in_another_serialization_that_wants_no_answer_is_ignored() -> None:
    written: list[bytes] = []

    class Recording(_Transport):
        def write(self, data: Any) -> None:
            written.append(bytes(data))

    connection = _connection(Recording(), [])

    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0xA0 | 23, 0, 7, 1) + b"\xaf")

    assert (written, connection.readonly) == ([], False)
    connection.connection_lost(None)


@pytest.mark.parametrize(
    ("serialization_id", "body"), [(2, b"N"), (23, b"\xaf")], ids=["its-own-serialization", "another-serialization"]
)
async def test_a_heartbeat_is_answered_in_the_serialization_it_came_in(serialization_id: int, body: bytes) -> None:
    written: list[bytes] = []

    class Recording(_Transport):
        def write(self, data: Any) -> None:
            written.append(bytes(data))

    connection = _connection(Recording(), [])

    # A two-way event request, which only a heartbeat is.
    _receive(connection, struct.pack(">HBBqI", 0xDABB, 0xE0 | serialization_id, 0, 7, len(body)) + body)

    assert written == [struct.pack(">HBBqI", 0xDABB, 0x20 | serialization_id, 20, 7, len(body)) + body]
    connection.connection_lost(None)


async def test_a_connection_whose_peer_answers_each_heartbeat_at_once_sends_one_every_heartbeat() -> None:
    sent: list[float] = []

    class Answering(_Transport):
        def write(self, data: Any) -> None:
            sent.append(anyio.current_time())
            request_id = struct.unpack_from(">q", data, 4)[0]
            answer = struct.pack(">HBBqI", 0xDABB, 0x22, 20, request_id, 1) + b"N"
            asyncio.get_running_loop().call_soon(_receive, connection, answer)

    connection = _connection(Answering(), [], heartbeat=0.05)
    await anyio.sleep(1)
    connection.connection_lost(None)

    assert sent == pytest.approx([0.05 * beat for beat in range(1, 21)])


class _Writes(_Transport):
    """Records each write as the list of frames it carried, and the close after them."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[Any] = []

    def write(self, data: Any) -> None:
        self.writes.append([_request_id(bytes(data))])

    def writelines(self, list_of_data: Any) -> None:
        data = b"".join(bytes(item) for item in list_of_data)
        frames = []
        while data:
            frames.append(_request_id(data))
            data = data[16 + struct.unpack(">I", data[12:16])[0] :]
        self.writes.append(frames)

    def close(self) -> None:
        self.writes.append("closed")


def _request_id(frame: bytes) -> int:
    return struct.unpack(">q", frame[4:12])[0]


def _two_way_request(request_id: int) -> bytes:
    return struct.pack(">HBBqI", 0xDABB, 0xC2, 0, request_id, 1) + b"N"


async def test_a_frame_of_the_only_call_under_way_goes_out_at_once() -> None:
    transport = _Writes()
    client = _connection(transport, [])

    client.write_frame(0xC0, 0, 1, b"N")
    _receive(client, struct.pack(">HBBqI", 0xDABB, 0x02, 20, 1, 1) + b"N")
    client.write_frame(0xC0, 0, 2, b"N")

    assert transport.writes == [[1], [2]]
    client.connection_lost(None)


async def test_requests_beside_others_under_way_go_out_together_but_for_the_first_of_an_iteration() -> None:
    transport = _Writes()
    client = _connection(transport, [])

    for request_id in (1, 2, 3, 4):
        client.write_frame(0xC0, 0, request_id, b"N")
    gathered = list(transport.writes)
    await anyio.sleep(0)

    assert gathered == [[1], [2]]
    assert transport.writes == [[1], [2], [3, 4]]
    client.connection_lost(None)


async def test_responses_beside_others_under_way_go_out_together_with_the_last_of_them() -> None:
    transport = _Writes()
    server = _connection(transport, [])
    _receive(server, b"".join(_two_way_request(request_id) for request_id in (1, 2, 3)))

    server.write_frame(0x00, 20, 2, b"N")
    server.write_frame(0x00, 20, 1, b"N")
    gathered = list(transport.writes)
    server.write_frame(0x00, 20, 3, b"N")

    assert (gathered, transport.writes) == ([], [[2, 1, 3]])
    server.connection_lost(None)


async def test_closing_sends_the_frames_gathered_first() -> None:
    transport = _Writes()
    server = _connection(transport, [])
    _receive(server, b"".join(_two_way_request(request_id) for request_id in (1, 2)))

    server.write_frame(0x00, 20, 1, b"N")
    server.close()

    assert transport.writes == [[1], "closed"]
    server.connection_lost(None)


async def test_only_a_writer_that_finds_room_writes_once_writing_resumes() -> None:
    connection = _connection(_Transport(), [])
    written: list[int] = []

    async def write(number: int) -> None:
        await connection.wait_writable()
        written.append(number)
        # As the transport does when the frame written fills its buffer again.
        connection.pause_writing()

    connection.pause_writing()
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(write, 1)
        task_group.start_soon(write, 2)
        await anyio.wait_all_tasks_blocked()
        connection.resume_writing()
        await anyio.wait_all_tasks_blocked()

        assert written == [1]
        task_group.cancel_scope.cancel()
    connection.connection_lost(None)


@pytest.mark.parametrize(
    ("parameters", "message"),
    [
        ("connect-timeout=0", "must be positive"),
        ("heartbeat=0", "must be positive"),
        ("payload=0", "must be positive"),
        ("heartbeat=60000&heartbeat.timeout=119999", "at least two heartbeats"),
    ],
    ids=["connect-timeout", "heartbeat", "payload", "idle-timeout-under-two-heartbeats"],
)
def test_connection_settings_refuse_a_value_that_would_stall_a_connection(parameters: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ConnectionSettings.from_url(URL.parse(f"dubbo://127.0.0.1:1/test.Greeter?{parameters}"))


def test_the_idle_timeout_of_a_connection_is_three_heartbeats_unless_set() -> None:
    settings = ConnectionSettings.from_url(URL.parse("dubbo://127.0.0.1:1/test.Greeter?heartbeat=20000"))

    assert (settings.heartbeat, settings.idle_timeout) == (20.0, 60.0)


@pytest.mark.parametrize(("query", "expected"), [("", None), ("?keep.alive=true", True), ("?keep.alive=false", False)])
def test_keep_alive_is_left_to_the_system_unless_set(query, expected) -> None:
    assert ConnectionSettings.from_url(URL.parse(f"dubbo://127.0.0.1:1/x{query}")).keep_alive is expected


@pytest.mark.parametrize("size", [1, 7, 33])
async def test_frames_that_arrive_in_pieces_are_received_whole(size):
    frames = []
    connection = _connection(_Transport(), frames)
    body = b"abc" * 100
    data = (struct.pack(">HBBqI", 0xDABB, 0xC2, 0, 1, len(body)) + body) * 2
    for offset in range(0, len(data), size):
        _receive(connection, data[offset : offset + size])
    assert frames == [body, body]
    connection.connection_lost(None)
