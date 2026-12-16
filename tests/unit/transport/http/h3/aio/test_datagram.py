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
import socket
import sys
from types import SimpleNamespace

import anyio
import pytest

pytest.importorskip("ngquic")
if sys.platform == "win32":
    pytest.skip("ngquic has no batched UDP on Windows", allow_module_level=True)

from dubbo.transport.http.h3.aio.datagram import BatchedSocket

pytestmark = [pytest.mark.anyio, pytest.mark.memory_network]


class _Endpoint:
    """An endpoint that records when the socket pauses and resumes it."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.lost = anyio.Event()

    def pause_writing(self) -> None:
        self.events.append("pause")

    def resume_writing(self) -> None:
        self.events.append("resume")

    def connection_lost(self, exc: Exception | None) -> None:
        self.lost.set()


async def test_transmits_the_socket_refuses_go_out_in_order_and_pause_the_endpoint_until_few_remain() -> None:
    loop = asyncio.get_running_loop()
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.bind(("127.0.0.1", 0))
    receiver.setblocking(False)
    received: list[bytes] = []
    done = anyio.Event()

    def drain() -> None:
        while True:
            try:
                received.append(receiver.recv(65535))
            except BlockingIOError:
                break
        if len(received) == len(payloads):
            done.set()

    loop.add_reader(receiver, drain)
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sender.bind(("127.0.0.1", 0))
    endpoint = _Endpoint()
    batched = BatchedSocket(loop, sender, endpoint)  # ty: ignore[invalid-argument-type]
    # Twenty transmits of 20 KiB at once: more than the socket buffer takes, so that more than 64 KiB wait.
    payloads = [bytes([number]) * 20 * 1024 for number in range(20)]

    for payload in payloads:
        batched.send(SimpleNamespace(data=payload, remote_addr=receiver.getsockname(), segment_size=0))
    paused = list(endpoint.events)
    await done.wait()

    assert paused == ["pause"]
    assert received == payloads
    assert endpoint.events == ["pause", "resume"]
    assert batched.get_write_buffer_size() == 0
    loop.remove_reader(receiver)
    receiver.close()
    batched.close()
    await endpoint.lost.wait()
