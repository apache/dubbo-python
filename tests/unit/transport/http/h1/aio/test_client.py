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

import pytest

from dubbo.transport.http.aio import AioHttpServer
from dubbo.transport.http.h1.aio import AioH1Client
from dubbo.url import URL

pytestmark = pytest.mark.anyio

_HOST = (b"host", b"127.0.0.1")


def _url(**parameters: str) -> URL:
    """Underscores in parameter names stand for hyphens."""
    return URL(
        protocol="tri",
        host="127.0.0.1",
        port=1,
        parameters={name.replace("_", "-"): value for name, value in parameters.items()},
    )


@pytest.mark.parametrize("address", [{"host": "127.0.0.1"}, {}], ids=["no-port", "no-address"])
def test_a_client_needs_a_host_and_a_port(address) -> None:
    with pytest.raises(ValueError, match="needs a host and a port"):
        AioH1Client(URL(protocol="tri", **address))


@pytest.mark.parametrize(
    "parameter", ["connect_timeout", "max_connections", "max_header_list_size"], ids=lambda name: name.replace("_", "-")
)
@pytest.mark.parametrize("value", ["0", "-1"])
def test_a_client_rejects_a_limit_that_is_not_positive(parameter, value) -> None:
    with pytest.raises(ValueError, match=f"'{parameter.replace('_', '-')}'"):
        AioH1Client(_url(**{parameter: value}))


def test_a_server_rejects_a_head_limit_that_is_not_positive() -> None:
    async def handler(exchange) -> None:
        raise AssertionError("no request is served")

    with pytest.raises(ValueError, match="'max-header-list-size' must be positive"):
        AioHttpServer(_url(max_header_list_size="0"), h1=handler)


async def test_a_closed_client_neither_starts_nor_sends_a_request() -> None:
    client = AioH1Client(_url())
    await client.aclose()

    with pytest.raises(RuntimeError, match="closed"):
        await client.__aenter__()
    with pytest.raises(RuntimeError, match="closed"):
        await client.request(b"GET", b"/", (_HOST,), end_stream=True)
