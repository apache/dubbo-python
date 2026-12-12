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
import asyncnacos
import pytest
from asyncnacos import AccessKeyAuth, Address, PasswordAuth, Resource

from dubbo.transport.nacos import NacosError
from dubbo.transport.nacos.asyncnacos import AsyncnacosConfigClient, AsyncnacosNamingClient
from dubbo.transport.nacos.asyncnacos.connection import WatchedValues, client_args, translate_errors
from dubbo.url import URL


@pytest.mark.parametrize(
    ("url", "servers"),
    [
        ("nacos://n1?backup=n2:9000,[::1],n3", ["n1:8848", "n2:9000", "[::1]:8848", "n3:8848"]),
        ("nacos://[::1]:9000?backup=::2", ["[::1]:9000", "[::2]:8848"]),
    ],
    ids=["names", "ipv6"],
)
def test_asyncnacos_arguments_name_each_server_with_its_port(url, servers):
    args = client_args(URL.parse(url))

    assert [str(Address.parse(server)) for server in args["servers"]] == servers


def test_asyncnacos_arguments_take_the_namespace_and_timeout_of_the_url():
    args = client_args(URL.parse("nacos://n?namespace=dev&timeout=1500"))

    assert (args["namespace"], args["timeout"]) == ("dev", 1.5)


def test_asyncnacos_arguments_leave_the_namespace_public_and_the_timeout_to_asyncnacos_without_them():
    args = client_args(URL.parse("nacos://n"))

    assert args == {"servers": ["n"], "namespace": "", "auth": None}


def test_asyncnacos_logs_in_with_the_user_of_the_url_before_its_access_key():
    auth = client_args(URL.parse("nacos://u:p@n?accessKey=ak&secretKey=sk"))["auth"]

    assert isinstance(auth, PasswordAuth)
    assert auth.username == "u"


def test_asyncnacos_signs_with_the_access_key_of_a_url_without_a_user():
    auth = client_args(URL.parse("nacos://n?accessKey=ak&secretKey=sk"))["auth"]

    assert isinstance(auth, AccessKeyAuth)
    assert auth.headers(Resource(module="lock")) == {"ak": "ak"}


@pytest.mark.parametrize("client_type", [AsyncnacosConfigClient, AsyncnacosNamingClient], ids=["config", "naming"])
def test_asyncnacos_rejects_a_timeout_that_is_not_positive(client_type):
    with pytest.raises(ValueError, match="timeout"):
        client_type(URL.parse("nacos://n?timeout=0"))


@pytest.mark.parametrize(
    "failure",
    [asyncnacos.UnavailableError("no server answered"), asyncnacos.ServerError("refused"), ValueError("a bad name")],
    ids=["unavailable", "server", "refused-before-sending"],
)
def test_asyncnacos_failure_is_raised_as_nacos_error_that_names_the_action_and_keeps_the_cause(failure):
    with pytest.raises(NacosError, match=f"cannot read d: {failure}") as raised, translate_errors("read d"):
        raise failure

    assert raised.value.__cause__ is failure


def test_a_failure_that_is_not_of_asyncnacos_is_raised_as_it_is():
    with pytest.raises(RuntimeError, match="not connected"), translate_errors("read d"):
        raise RuntimeError("not connected")


@pytest.mark.anyio
async def test_watched_values_are_converted_and_do_not_end_with_the_iterator_of_asyncnacos():
    async def source():
        yield 1
        yield 2

    values = WatchedValues(source(), str)

    received = [await anext(values), await anext(values)]
    with anyio.move_on_after(1) as waiting:
        await anext(values)

    assert (received, waiting.cancelled_caught) == (["1", "2"], True)
