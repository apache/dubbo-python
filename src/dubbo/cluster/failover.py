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

from collections.abc import Sequence

from dubbo.constants import DEFAULT_RETRIES, RETRIES_KEY
from dubbo.exceptions import RemoteError, RpcError, Status
from dubbo.protocol.media import IncompatibleMedia
from dubbo.rpc.definition import RpcType
from dubbo.rpc.invocation import Invocation, Invoker, Result
from dubbo.url import URL

from .base import BaseCluster

__all__ = ["FailoverCluster"]


class FailoverCluster(BaseCluster):
    """Retries a unary call that fails with ``UNAVAILABLE``, on a provider it has not tried while any remains, else on any.

    A call makes at most ``{method}.retries``, else ``retries``, else 2
    attempts after the first. A streaming call makes one attempt. Each
    retry asks the directory for the candidates again; when none is left,
    the call ends with the last failure.

    Raises:
        ValueError: ``retries`` or a ``{method}.retries`` is negative.
    """

    _settings = (*BaseCluster._settings, RETRIES_KEY)

    def _configure(self, url: URL) -> None:
        super()._configure(url)
        retries = url.get_parameter(RETRIES_KEY, int, DEFAULT_RETRIES)
        method_retries = url.get_method_parameters(RETRIES_KEY, int)
        if min([retries, *method_retries.values()]) < 0:
            raise ValueError(f"{RETRIES_KEY} must not be negative")
        self._attempts = retries + 1
        self._method_attempts = {method: count + 1 for method, count in method_retries.items()}

    async def _invoke(self, invocation: Invocation, invokers: Sequence[Invoker]) -> Result:
        attempts = self._get_attempts(invocation)
        tried: list[Invoker] = []
        while True:
            invoker = self._select_another(invokers, invocation, tried)
            result = await invoker.invoke(invocation)
            attempts -= 1
            if attempts <= 0 or not _retryable(result):
                return result

            tried.append(invoker)
            try:
                invokers = self.directory.candidates(invocation)
            except IncompatibleMedia as error:
                return Result(error=error)
            if not invokers:
                return result

    def _get_attempts(self, invocation: Invocation) -> int:
        if invocation.definition.rpc_type is not RpcType.UNARY:
            return 1

        return self._method_attempts.get(invocation.method, self._attempts)


def _retryable(result: Result) -> bool:
    # A RemoteError is the answer of the method, which a retry would run again.
    error = result.error
    return isinstance(error, RpcError) and not isinstance(error, RemoteError) and error.status is Status.UNAVAILABLE
