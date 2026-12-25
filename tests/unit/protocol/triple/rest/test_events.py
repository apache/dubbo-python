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
import json

import anyio
import pytest

from dubbo import HTTPError, RpcError, Status
from dubbo.protocol.triple.rest.events import EventStream, event
from dubbo.protocol.triple.rest.exchange import Exchange
from dubbo.rpc.context import serving
from dubbo.transport.http.h1.exceptions import H1ConnectionError, H1ExchangeError
from dubbo.transport.http.h2 import H2ErrorCode, H2StreamResetError, H2UsageError
from dubbo.transport.http.h3 import H3UsageError

pytestmark = pytest.mark.anyio


class _Recording(Exchange):
    """An exchange that records its response, and takes body only while ``ready`` is set."""

    def __init__(self) -> None:
        self.head: tuple[int, tuple[tuple[bytes, bytes], ...]] | None = None
        self.body: list[bytes] = []
        self.ready = anyio.Event()
        self.ready.set()
        self.failure: Exception | None = None

    async def begin(self, status, headers) -> None:
        self.head = (status, headers)

    async def send(self, data: bytes) -> None:
        await self.ready.wait()
        if self.failure is not None:
            raise self.failure
        self.body.append(data)


def _dump(message: object) -> bytes:
    return json.dumps(message).encode()


def test_an_event_has_a_data_field_for_each_line_of_its_data_and_names_its_type() -> None:
    assert event(b'{"a":1}') == b'data: {"a":1}\n\n'
    assert event(b'{\n "a": 1\r\n}') == b'data: {\ndata:  "a": 1\ndata: }\n\n'
    assert event(b"1", b"error") == b"event: error\ndata: 1\n\n"


async def test_the_first_message_begins_the_response_with_the_attachments_set_so_far() -> None:
    exchange = _Recording()
    events = EventStream(exchange, _dump, ((b"vary", b"origin"),), None)

    with serving({}, peer=None) as call:
        call.response_attachments["served-by"] = "feed"
        await events.send({"n": 0})
        call.response_attachments["late"] = "1"
        await events.send({"n": 1})

    assert exchange.head == (
        200,
        (
            (b"content-type", b"text/event-stream"),
            (b"cache-control", b"no-cache"),
            (b"vary", b"origin"),
            (b"served-by", b"feed"),
        ),
    )
    assert exchange.body == [b'data: {"n": 0}\n\n', b'data: {"n": 1}\n\n']


async def test_send_returns_once_the_exchange_has_taken_the_event() -> None:
    exchange = _Recording()
    exchange.ready = anyio.Event()
    events = EventStream(exchange, _dump, (), None)
    sent = anyio.Event()

    async def send() -> None:
        await events.send(1)
        sent.set()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(send)
        await anyio.wait_all_tasks_blocked()
        assert not sent.is_set()
        exchange.ready.set()

    assert sent.is_set()


async def test_a_message_larger_than_the_limit_raises_a_500_and_sends_nothing() -> None:
    exchange = _Recording()
    events = EventStream(exchange, _dump, (), 4)

    with pytest.raises(HTTPError) as raised:
        await events.send("12345")

    assert raised.value.status_code == 500
    assert (events.started, exchange.head, exchange.body) == (False, None, [])
    await events.send("12")
    assert exchange.body == [b'data: "12"\n\n']


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (H2StreamResetError(1, H2ErrorCode.CANCEL), Status.CANCELLED),
        (H1ConnectionError("the HTTP/1.1 connection closed"), Status.UNAVAILABLE),
    ],
)
async def test_a_response_the_client_no_longer_takes_fails_send_with_the_status_of_the_call(failure, status) -> None:
    exchange = _Recording()
    exchange.failure = failure
    events = EventStream(exchange, _dump, (), None)

    with pytest.raises(RpcError) as raised:
        await events.send(1)

    assert raised.value.status is status
    assert events.lost is failure


@pytest.mark.parametrize(
    "misuse",
    [
        H1ExchangeError("overlapping sends"),
        H2UsageError("overlapping sends", stream_id=1),
        H3UsageError("overlapping sends", stream_id=0),
    ],
    ids=["h1", "h2", "h3"],
)
async def test_a_misuse_of_the_stream_fails_its_send_alone(misuse) -> None:
    exchange = _Recording()
    exchange.failure = misuse
    events = EventStream(exchange, _dump, (), None)

    with pytest.raises(RpcError) as raised:
        await events.send(1)
    exchange.failure = None
    await events.send(2)

    assert raised.value.status is Status.INTERNAL
    assert events.lost is None
    assert exchange.body == [b"data: 2\n\n"]


async def test_the_error_event_of_a_detail_json_cannot_carry_tells_an_internal_error() -> None:
    exchange = _Recording()
    events = EventStream(exchange, _dump, (), None)

    await events.fail(404, "gone")
    await events.fail(409, {1, 2})

    assert exchange.body == [
        b'event: error\ndata: {"status":404,"detail":"gone"}\n\n',
        b'event: error\ndata: {"status":500,"detail":"Internal Server Error"}\n\n',
    ]
