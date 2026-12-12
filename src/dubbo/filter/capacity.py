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

"""Bound the number of serving tasks and the number waiting for them."""

import logging
import typing

import anyio

from dubbo.constants import EXECUTOR_KEY, EXECUTOR_MANAGEMENT_MODE_KEY, EXHAUSTED_LISTENERS_KEY, QUEUES_KEY, THREADS_KEY
from dubbo.exceptions import RpcError, Status
from dubbo.extension import extension_point, extensions
from dubbo.rpc.definition import RpcType
from dubbo.rpc.invocation import Invocation, Invoke, Result, method_timeout
from dubbo.url import URL
from dubbo.utils.converters import comma_separated

from .base import Filter
from .telemetry import queue_rejected

__all__ = ["CapacityFilter", "ExhaustionListener"]

_logger = logging.getLogger(__name__)


@extension_point("apache_dubbo.exhaustion_listener")
class ExhaustionListener(typing.Protocol):
    """Observe a refused call without receiving its arguments or attachments.

    The callback runs on the event loop and must not block.
    """

    def rejected(self, interface: str, method: str, *, active: int, waiting: int) -> None:
        """Record the occupied slots and queue length at rejection."""
        ...


class CapacityFilter(Filter):
    """Share handler slots across the methods of one service or one listener.

    A queued call remains in the transport's deadline and cancellation scope.
    Filters rebuilt for governance changes retain the same active calls.

    Raises:
        ValueError: The capacity, queue length or sharing mode is invalid.
    """

    def __init__(self, url: URL, *, consumer: bool = False) -> None:
        threads = url.get_parameter(THREADS_KEY, int, 0)
        self._queues = url.get_parameter(QUEUES_KEY, int, 0)
        mode = url.parameters.get(EXECUTOR_MANAGEMENT_MODE_KEY, "isolation")
        if threads <= 0 or self._queues < -1 or mode not in ("default", "isolation"):
            raise ValueError("invalid threads, queues or executor-management-mode")
        self._consumer = consumer
        self._listeners = [
            extensions.get(ExhaustionListener, name)()
            for name in url.get_parameter(EXHAUSTED_LISTENERS_KEY, comma_separated, ())
        ]
        self._url = url
        executor = url.parameters.get(EXECUTOR_KEY)
        key: tuple[object, ...]
        if consumer:
            key = (CapacityFilter, "consumer")
        elif executor:
            key = (CapacityFilter, "executor", executor)
        else:
            key = (CapacityFilter, url.protocol, url.host, url.port, url.service_key if mode == "isolation" else None)
        self._limiter: anyio.CapacityLimiter = url.scope.state.setdefault(key, anyio.CapacityLimiter(threads))
        if self._limiter.total_tokens != threads:
            if mode == "default" or executor or consumer:
                raise ValueError("services sharing handler slots must agree on threads")
            self._limiter.total_tokens = threads

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        try:
            self._limiter.acquire_nowait()
        except anyio.WouldBlock:
            if self._queues >= 0 and self._limiter.statistics().tasks_waiting >= self._queues:
                queue_rejected(self._url, invocation, consumer=self._consumer)
                stats = self._limiter.statistics()
                for listener in self._listeners:
                    try:
                        listener.rejected(
                            invocation.interface,
                            invocation.method,
                            active=stats.borrowed_tokens,
                            waiting=stats.tasks_waiting,
                        )
                    except Exception:
                        _logger.exception("Exhaustion listener failed")
                return Result(error=RpcError(Status.RESOURCE_EXHAUSTED, f"the queue of {invocation.interface} is full"))
            if self._consumer and invocation.definition.rpc_type is RpcType.UNARY:
                # Queueing consumes the same budget as the subsequent call.
                with anyio.move_on_after(method_timeout(self._url, invocation.method)):
                    async with self._limiter:
                        return await call_next(invocation)
                return Result(error=RpcError(Status.DEADLINE_EXCEEDED, "queued consumer call timed out"))
            await self._limiter.acquire()
        try:
            return await call_next(invocation)
        finally:
            self._limiter.release()
