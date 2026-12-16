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

"""Dubbo Auth's Basic and URL-backed AccessKey schemes."""

import base64
import hmac
import time
from typing import cast

import attrs
from multidict import MultiDict

from dubbo.constants import APPLICATION_KEY, AUTHENTICATOR_KEY, GROUP_KEY, VERSION_KEY
from dubbo.exceptions import RpcError, Status
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.url import RPC_CREDENTIALS, URL, RpcCredentials

from .base import Filter

__all__ = ["AuthenticationFilter", "SigningFilter"]


class _Auth(Filter):
    def __init__(self, url: URL) -> None:
        credentials = cast(RpcCredentials | None, url.attributes.get(RPC_CREDENTIALS))
        if credentials is None or credentials.scheme != url.parameters.get(AUTHENTICATOR_KEY, "basic"):
            raise ValueError("auth needs matching local credentials")
        self._identity = credentials.identity
        self._secret = credentials.secret
        self._application = url.parameters.get(APPLICATION_KEY, "")
        self._key = ":".join(
            (credentials.interface, url.parameters.get(VERSION_KEY, ""), url.parameters.get(GROUP_KEY, ""))
        )
        self._basic = None
        if credentials.scheme == "basic":
            encoded = base64.b64encode(f"{self._identity}:{self._secret}".encode()).decode("ascii")
            self._basic = f"Basic {encoded}"

    def _signature(self, method: str, timestamp: str) -> str:
        data = f"{self._key}#{method}#{self._secret}#{timestamp}".encode()
        return base64.b64encode(hmac.digest(self._secret.encode(), data, "sha256")).decode("ascii")


class SigningFilter(_Auth):
    """Sign a fresh copy of the attachments on each attempt."""

    def __init__(self, url: URL) -> None:
        super().__init__(url)
        if self._basic is None and not self._application:
            raise ValueError("accesskey signing requires application.name")

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        if self._basic is not None:
            fields = {"authorization": self._basic}
        else:
            timestamp = str(time.time_ns() // 1_000_000)
            fields = {
                "ak": self._identity,
                "consumer": self._application,
                "timestamp": timestamp,
                "signature": self._signature(invocation.method, timestamp),
            }
        if any(name.lower() in fields for name in invocation.attachments):
            return Result(error=RpcError(Status.INVALID_ARGUMENT, "authentication attachments are reserved"))
        attachments = MultiDict(invocation.attachments)
        attachments.update(fields)
        return await call_next(attrs.evolve(invocation, attachments=attachments))


class AuthenticationFilter(_Auth):
    """Verify Dubbo Auth attachments before any application filter or handler."""

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        fields = invocation.attachments
        if self._basic is not None:
            values = [v for k, v in fields.items() if k.lower() == "authorization"]
            valid = len(values) == 1 and _matches(self._basic, values[0])
        else:
            timestamp = fields.get("timestamp")
            valid = (
                _matches(self._identity, fields.get("ak"))
                and bool(fields.get("consumer"))
                and isinstance(timestamp, str)
                and timestamp.isascii()
                and timestamp.isdecimal()
                and _matches(self._signature(invocation.method, timestamp), fields.get("signature"))
            )
        if not valid:
            return Result(error=RpcError(Status.UNAUTHENTICATED, "RPC authentication failed"))
        return await call_next(invocation)


def _matches(expected: str, value: str | bytes | None) -> bool:
    return isinstance(value, str) and hmac.compare_digest(expected.encode(), value.encode())
