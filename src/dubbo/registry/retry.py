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


"""Startup failure policies of registries and their metadata centers."""

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import TypeVar, cast

import anyio

from dubbo.constants import CHECK_KEY, RETRY_PERIOD_KEY, RETRY_TIMES_KEY, TIMEOUT_KEY
from dubbo.exceptions import DubboError
from dubbo.filter.telemetry import center_failure
from dubbo.transport.nacos import NacosError
from dubbo.transport.zookeeper import ZookeeperError
from dubbo.url import METADATA_REPORT_URL, URL
from dubbo.utils.converters import boolean, positive_milliseconds

__all__ = ["Deferred", "check_center", "deferred", "report_url", "retry_report"]

T = TypeVar("T")
_UNAVAILABLE = (OSError, NacosError, ZookeeperError, anyio.BrokenResourceError, anyio.EndOfStream)


class Deferred(DubboError):
    """An optional center could not be reached and should be tried again."""

    retry_after: float | None = None


def deferred(error: Exception) -> bool:
    """Whether only optional centers failed to start."""
    if isinstance(error, ExceptionGroup):
        return all(deferred(cause) for cause in error.exceptions)
    return isinstance(error, Deferred)


def report_url(registry: URL) -> URL:
    """Return the center whose policy governs the registry's metadata operations."""
    return cast(URL | None, registry.attributes.get(METADATA_REPORT_URL)) or registry


@contextmanager
def check_center(center: URL, *, metadata: bool = False) -> Generator[None]:
    """Mark a failed operation for recovery only if the center allows it."""
    required = center.get_parameter(CHECK_KEY, boolean, True)
    try:
        yield
    except _UNAVAILABLE as error:
        center_failure(center, metadata=metadata)
        if required:
            raise
        raise Deferred(f"Cannot reach {center.protocol}://{center.address}") from error


async def retry_report(registry: URL, operation: Callable[[], Awaitable[T]]) -> T:
    """Retry a metadata operation without repeating successful registry writes."""
    report = report_url(registry)
    retries = report.get_parameter(RETRY_TIMES_KEY, int, 0)
    if retries < 0:
        raise ValueError(f"{RETRY_TIMES_KEY} must be non-negative")
    period = report.get_parameter(RETRY_PERIOD_KEY, positive_milliseconds, 1.0)
    timeout = report.get_parameter(TIMEOUT_KEY, positive_milliseconds, None)

    async def attempt() -> T:
        with anyio.fail_after(timeout):
            return await operation()

    with check_center(report, metadata=True):
        for _ in range(retries):
            try:
                return await attempt()
            except _UNAVAILABLE:
                center_failure(report, metadata=True)
                await anyio.sleep(period)
        return await attempt()
