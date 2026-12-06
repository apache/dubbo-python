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

import h11r
import pytest

from dubbo.transport.http.h1 import H1ConnectionError
from dubbo.transport.http.h1.aio.connection import AioH1Connection


@pytest.mark.parametrize(("tls", "kept_open"), [(False, True), (True, False)])
def test_a_tunnel_stays_open_to_send_after_the_peer_finished_unless_tls_closes_it(tls, kept_open) -> None:
    connection = AioH1Connection(h11r.Role.SERVER, max_head_bytes=1024, on_closed=lambda _: None)
    connection.tls = tls
    connection.tunneled = True

    assert connection.eof_received() is kept_open


@pytest.mark.anyio
async def test_bytes_after_a_violation_of_the_protocol_are_dropped_and_it_is_reported_again() -> None:
    connection = AioH1Connection(h11r.Role.SERVER, max_head_bytes=1024, on_closed=lambda _: None)

    def receive(data: bytes) -> None:
        connection.get_buffer(len(data))[: len(data)] = data
        connection.buffer_updated(len(data))

    receive(b"NOT HTTP\r\n\r\n")
    for _ in range(2):
        with pytest.raises(H1ConnectionError, match="invalid request"):
            await connection.next_event()
    receive(b"GET / HTTP/1.1\r\n")
    assert connection.eof_received() is False
