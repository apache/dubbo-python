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

from dubbo import Result, Status
from dubbo.filter.auth import AuthenticationFilter, SigningFilter
from dubbo.url import RPC_CREDENTIALS, RpcCredentials

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("scheme", "identity", "secret", "field", "expected"),
    [
        ("basic", "alice", "你好", "authorization", "Basic YWxpY2U65L2g5aW9"),
        ("accesskey", "sample", "test-only", "signature", "fE/1X8zATR6erKDbpjGU2t4gPXuhxJ6t2kPLKmkzzk8="),
    ],
)
async def test_java_auth_vectors(scheme, identity, secret, field, expected, url, call, ending, monkeypatch):
    # Dubbo 3.3.7 BasicAuthenticator.sign and SignatureUtils.sign, with
    # URL.getColonSeparatedKey() for test.Greeter:1.2:blue and method greet.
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
