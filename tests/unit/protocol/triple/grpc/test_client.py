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

import typing
from collections.abc import Sequence

import anyio
import pytest
from google.protobuf.wrappers_pb2 import StringValue

import dubbo
from dubbo import RpcError, Status
from dubbo.protocol.triple.connection import TripleClient
from dubbo.protocol.triple.grpc.client import GrpcMethod
from dubbo.protocol.triple.grpc.headers import GrpcHeader, decode_timeout
from dubbo.protocol.triple.messages import grpc_messages
from dubbo.protocol.triple.settings import TripleSettings
from dubbo.rpc.invocation import Invocation
from dubbo.serialization import get_serialization
from dubbo.url import URL

pytestmark = pytest.mark.anyio


@dubbo.service("test.Echo")
class Echo(typing.Protocol):
    async def say(self, value: StringValue) -> StringValue: ...


class _Recording:
    """A client that keeps the headers of each stream it is asked to open, and opens none."""

    def __init__(self) -> None:
        self.headers: list[dict[bytes, bytes]] = []

    async def open_stream(self, headers: Sequence[tuple[bytes, bytes]]) -> typing.NoReturn:
        self.headers.append(dict(headers))
        raise RpcError(Status.UNAVAILABLE, "no connection")


async def test_the_grpc_timeout_is_never_above_the_configured_timeout_whatever_the_clock_reads() -> None:
    (method,) = dubbo.get_definition(Echo).methods
    url = URL(protocol="tri")
    messages = grpc_messages(get_serialization(url), method)
    grpc = GrpcMethod(method, ((b":path", b"/test.Echo/say"),), messages, TripleSettings.from_url(url))
    client = _Recording()
    call = Invocation(interface="test.Echo", method="say", definition=method, arguments=(StringValue(value="x"),))
    # A reading where the timeout, added to it and taken away again, comes out a little larger, as it does for every
    # reading from 8 to 16.
    await anyio.sleep_until(8)
    now = anyio.current_time()
    assert (now + 0.05) - now > 0.05

    await grpc.call(typing.cast(TripleClient, client), call, 0.05)

    assert decode_timeout(client.headers[0][GrpcHeader.TIMEOUT]) <= 0.05
