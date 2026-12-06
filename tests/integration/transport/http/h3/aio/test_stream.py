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

import anyio
import pytest

from dubbo.transport.http.aio import AioHttpServer
from dubbo.transport.http.h3 import H3ConnectionError, H3ErrorCode, H3UsageError
from dubbo.transport.http.h3.aio import AioH3Client

pytestmark = pytest.mark.anyio


async def _echo(stream) -> None:
    body = bytearray()
    while chunk := await stream.receive_data():
        body += chunk
    await stream.send_response(((b":status", b"200"),))
    await stream.send_data(bytes(body), end_stream=True)


async def test_the_unread_response_of_streams_a_client_left_does_not_use_up_the_connection_window(
    request_headers, response_headers, path_headers, server_url, client_url
) -> None:
    window = {"initial_window_size": "16384", "connection_initial_window_size": "65536"}

    async def handler(stream) -> None:
        if (b":path", b"/big") not in stream.request_headers:
            await _echo(stream)
            return
        await stream.send_response(response_headers)
        for index in range(4):
            await stream.send_data(b"x" * 16384, end_stream=index == 3)

    async with (
        AioHttpServer(server_url(), h3=handler) as server,
        AioH3Client(client_url(server.address[1], **window)) as client,
    ):
        # Together the streams hold more than the connection window, which only credit for the unread bytes reopens.
        for _ in range(10):
            async with await client.open_stream(path_headers(b"/big"), end_stream=True) as abandoned:
                await abandoned.receive_response()
                await anyio.wait_all_tasks_blocked()

        with anyio.fail_after(5):
            async with await client.open_stream(path_headers(b"/echo")) as stream:
                await stream.send_data(b"after", end_stream=True)
                await stream.receive_response()
                assert await stream.receive_data() == b"after"


async def test_a_second_receive_while_one_waits_is_refused(request_headers, server_url, client_url) -> None:
    async def handler(stream) -> None:
        await anyio.sleep_forever()

    async with (
        AioHttpServer(server_url(), h3=handler) as server,
        AioH3Client(client_url(server.address[1])) as client,
        await client.open_stream(request_headers) as stream,
        anyio.create_task_group() as task_group,
    ):
        task_group.start_soon(stream.receive_response)
        await anyio.wait_all_tasks_blocked()

        with pytest.raises(H3UsageError, match="another task is already receiving from this stream"):
            await stream.receive_response()
        task_group.cancel_scope.cancel()


async def test_nothing_is_sent_after_the_local_direction_ended_and_ending_again_is_a_no_op(
    request_headers, server_url, client_url
) -> None:
    async with (
        AioHttpServer(server_url(), h3=_echo) as server,
        AioH3Client(client_url(server.address[1])) as client,
        await client.open_stream(request_headers) as stream,
    ):
        await stream.send_data(b"whole", end_stream=True)

        await stream.end()
        with pytest.raises(H3UsageError, match="local stream direction is closed"):
            await stream.send_data(b"more")
        with pytest.raises(H3UsageError, match="local stream direction is closed"):
            await stream.send_trailers(((b"x", b"1"),))
        await stream.receive_response()
        assert await stream.receive_data() == b"whole"


@pytest.mark.parametrize("error_code", [-1, 1 << 62], ids=["negative", "beyond-varint"])
async def test_an_error_code_outside_the_varint_range_is_refused(
    error_code, request_headers, server_url, client_url
) -> None:
    async with (
        AioHttpServer(server_url(), h3=_echo) as server,
        AioH3Client(client_url(server.address[1])) as client,
        await client.open_stream(request_headers) as stream,
    ):
        with pytest.raises(ValueError, match="variable-length integer"):
            await stream.reset(error_code)
        with pytest.raises(ValueError, match="variable-length integer"):
            await stream.stop_sending(error_code)

        await stream.send_data(b"still open", end_stream=True)
        await stream.receive_response()
        assert await stream.receive_data() == b"still open"


async def test_resetting_or_stopping_a_stream_whose_directions_ended_does_nothing(
    request_headers, server_url, client_url
) -> None:
    async with (
        AioHttpServer(server_url(), h3=_echo) as server,
        AioH3Client(client_url(server.address[1])) as client,
        await client.open_stream(request_headers) as stream,
    ):
        await stream.send_data(b"whole", end_stream=True)
        await stream.receive_response()
        assert await stream.receive_data() == b"whole"
        assert await stream.receive_data() == b""

        await stream.stop_sending()
        await stream.reset()

        assert await stream.receive_data() == b""


async def test_a_datagram_receive_raises_the_failure_of_the_connection_that_ended(
    request_headers, response_headers, server_url, client_url
) -> None:
    async def handler(stream) -> None:
        await stream.send_response(response_headers)
        await anyio.sleep_forever()

    async with (
        AioHttpServer(server_url(h3_datagram="true"), h3=handler) as server,
        AioH3Client(client_url(server.address[1], h3_datagram="true")) as client,
        await client.open_stream(request_headers) as stream,
    ):
        await stream.receive_response()
        assert server._h3_connections is not None
        (served,) = server._h3_connections.connections

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(_abort_when_waiting, served)
            with anyio.fail_after(5), pytest.raises(H3ConnectionError) as raised:
                await stream.receive_datagram()

        assert raised.value.error_code == H3ErrorCode.H3_INTERNAL_ERROR


async def _abort_when_waiting(connection) -> None:
    await anyio.wait_all_tasks_blocked()
    connection.abort(H3ErrorCode.H3_INTERNAL_ERROR)
