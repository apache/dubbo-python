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

import csv
from pathlib import Path

import pytest

from dubbo import Result, Status
from dubbo.filter.auth import AuthenticationFilter, SigningFilter
from dubbo.url import RPC_CREDENTIALS, RpcCredentials

pytestmark = pytest.mark.anyio


def _java_vectors() -> list[dict[str, str]]:
    """What Dubbo Java attaches to the call of ``greet`` on ``test.Greeter``, version 1.2, group blue, at 1700000000000."""
    with Path(__file__).with_name("data").joinpath("auth.csv").open(encoding="utf-8", newline="") as capture:
        return list(csv.DictReader(capture))


@pytest.mark.parametrize("vector", _java_vectors(), ids=lambda vector: vector["scheme"])
async def test_java_auth_vectors(vector, url, call, ending, monkeypatch):
    scheme, identity, secret, field, expected = vector.values()
    monkeypatch.setattr("dubbo.filter.auth.time.time_ns", lambda: 1700000000000000000)
    credentials = RpcCredentials("test.Greeter", scheme, identity, secret)
    config = url.replace(
        parameters={"application": "c", "group": "blue", "version": "1.2", "authenticator": scheme},
        attributes={RPC_CREDENTIALS: credentials},
    )
    end = ending(Result(value="ok"))
    unsigned = call("greet")
    await SigningFilter(config).invoke(end.invoke, unsigned)
    signed = end.calls[0]
    assert field not in unsigned.attachments
    assert signed.attachments[field] == expected
    check = AuthenticationFilter(config)
    assert (await check.invoke(end.invoke, signed)).value == "ok"
    signed.attachments[field] = "wrong"
    assert (await check.invoke(end.invoke, signed)).error.status is Status.UNAUTHENTICATED
    assert (await SigningFilter(config).invoke(end.invoke, signed)).error.status is Status.INVALID_ARGUMENT
