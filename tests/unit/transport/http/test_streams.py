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

import anyio
import pytest

from dubbo.transport.http.streams import StreamAdmission

pytestmark = pytest.mark.anyio


class _Streams:
    """The streams a connection may still open, which a test frees and the connection stops accepting."""

    def __init__(self) -> None:
        self.free = 0
        self.accepting = True
        self.admission = StreamAdmission(lambda: self.free, lambda: self.accepting)


async def _waiting(streams: _Streams, count: int) -> list[asyncio.Task[bool]]:
    """Return ``count`` tasks, the first first in line, waiting for a turn to open a stream."""
    tasks = [asyncio.get_running_loop().create_task(streams.admission.wait(first=False)) for _ in range(count)]
    await anyio.wait_all_tasks_blocked()
    return tasks


async def test_a_waiter_cancelled_after_being_granted_a_stream_passes_it_to_the_next() -> None:
    streams = _Streams()
    leaving, staying = await _waiting(streams, 2)

    streams.free = 1
    streams.admission.notify()
    # The grant is made, and its holder cancelled before it runs.
    leaving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaving

    assert await staying is True
    assert streams.admission.granted == 0


async def test_a_waiter_cancelled_before_the_notice_is_passed_over() -> None:
    streams = _Streams()
    leaving, staying = await _waiting(streams, 2)

    leaving.cancel()
    streams.free = 1
    streams.admission.notify()

    with pytest.raises(asyncio.CancelledError):
        await leaving
    assert await staying is True


async def test_waiters_cancelled_while_the_connection_stops_accepting_are_passed_over_and_the_others_told() -> None:
    streams = _Streams()
    leaving, staying = await _waiting(streams, 2)

    leaving.cancel()
    streams.accepting = False
    streams.admission.notify()

    with pytest.raises(asyncio.CancelledError):
        await leaving
    assert await staying is False


async def test_a_waiter_cancelled_after_being_told_the_connection_opens_no_more_takes_no_stream() -> None:
    streams = _Streams()
    [leaving] = await _waiting(streams, 1)

    streams.accepting = False
    streams.admission.notify()
    leaving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaving

    assert streams.admission.granted == 0
