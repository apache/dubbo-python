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

"""Building the filter chains of services and of calls to providers."""

import functools
import logging
from collections.abc import Callable, Sequence

import attrs

from dubbo.constants import (
    ACCESSLOG_KEY,
    ACTIVES_KEY,
    ATTEMPT_FILTER_KEY,
    AUTH_KEY,
    DEPRECATED_KEY,
    EXECUTES_KEY,
    LEAST_ACTIVE_LOADBALANCE,
    LOADBALANCE_KEY,
    SERVICE_FILTER_KEY,
    THREADS_KEY,
    TOKEN_KEY,
    TPS_KEY,
    TRACING_KEY,
)
from dubbo.extension import extensions
from dubbo.rpc.invocation import Invocation, Invoke, Invoker, Result
from dubbo.url import URL
from dubbo.utils.converters import boolean, comma_separated, is_true

from .accesslog import AccessLogFilter
from .activecount import ActiveCountFilter
from .actives import ActivesFilter
from .auth import AuthenticationFilter, SigningFilter
from .base import Filter, create_filters
from .capacity import CapacityFilter
from .deprecated import DeprecatedFilter
from .executes import ExecutesFilter
from .token import TokenFilter
from .tps import TpsFilter

__all__ = ["chain_filters", "create_attempt_filters", "create_service_filters"]

_logger = logging.getLogger(__name__)


@attrs.define(frozen=True)
class _Added:
    """A filter that a setting adds when its value, or that of some method, converts to a true value.

    Attributes:
        name: What the names of the filters call it, as ``-accesslog`` does.
        key: The parameter that adds it.
        convert: Reads a value of the parameter.
        create: Makes the filter.
        forced: Whether it authenticates or limits calls, and so runs first
            and stays whatever the names say.
    """

    name: str
    key: str
    convert: Callable[[str], object]
    create: Callable[[URL], Filter]
    forced: bool = True


def _load_filter(name: str) -> Callable[[URL], Filter]:
    return lambda url: extensions.get(Filter, name)(url)


# The first outermost.
_SERVICE = (
    _Added("tracing", TRACING_KEY, boolean, _load_filter("otel-server-trace"), forced=False),
    _Added("accesslog", ACCESSLOG_KEY, boolean, AccessLogFilter, forced=False),
    _Added("auth", AUTH_KEY, boolean, AuthenticationFilter),
    _Added("token", TOKEN_KEY, str, TokenFilter),
    _Added("tps", TPS_KEY, int, TpsFilter),
    _Added("threads", THREADS_KEY, int, CapacityFilter),
    _Added("executes", EXECUTES_KEY, int, ExecutesFilter),
)
_ATTEMPT = (
    _Added("tracing", TRACING_KEY, boolean, _load_filter("otel-client-trace"), forced=False),
    _Added("auth", AUTH_KEY, boolean, SigningFilter),
    _Added("deprecated", DEPRECATED_KEY, is_true, DeprecatedFilter, forced=False),
    _Added("actives", ACTIVES_KEY, int, ActivesFilter),
    _Added("leastactive", LOADBALANCE_KEY, lambda name: name == LEAST_ACTIVE_LOADBALANCE, ActiveCountFilter),
)


def create_service_filters(url: URL) -> list[Filter]:
    """Return the filters each call to the service ``url`` runs through, the first outermost.

    First come those its settings add: ``tracing`` traces each call with
    OpenTelemetry, ``accesslog`` logs each call, ``auth`` and ``token`` refuse
    those without credentials, and ``tps``, ``threads`` and ``executes`` limit
    them; then those ``service.filter`` names, as `_create` orders them.
    """
    return _create(_SERVICE, url, SERVICE_FILTER_KEY)


def create_attempt_filters(url: URL) -> list[Filter]:
    """Return the filters each attempt of a call on the provider ``url`` runs through, the first outermost.

    First come those its settings add: ``tracing`` traces each attempt with
    OpenTelemetry, ``auth`` signs the attempt, ``deprecated`` warns of the
    methods the provider deprecates, ``actives`` limits the calls made to it at
    once, and the ``leastactive`` load balance counts those under way, which
    ``actives`` counts too; then those ``reference.attempt-filter`` names, as
    `_create` orders them.
    """
    return _create(_ATTEMPT, url, ATTEMPT_FILTER_KEY)


def chain_filters(invoker: Invoker, filters: Sequence[Filter]) -> Invoker:
    """Return an invoker that makes the calls of ``invoker`` through ``filters``, the first outermost.

    It has the URL and the availability of ``invoker``, and closing it closes ``invoker``.
    """
    if not filters:
        return invoker

    return _Chained(invoker, filters)


class _Chained(Invoker):
    """Makes the calls of an invoker through filters, and is that invoker otherwise."""

    def __init__(self, invoker: Invoker, filters: Sequence[Filter]) -> None:
        call_next: Invoke = invoker.invoke
        for filter_ in reversed(filters):
            call_next = functools.partial(filter_.invoke, call_next)
        self._invoker = invoker
        self._call = call_next

    @property
    def url(self) -> URL:
        return self._invoker.url

    @property
    def available(self) -> bool:
        return self._invoker.available

    async def invoke(self, invocation: Invocation) -> Result:
        return await self._call(invocation)

    async def aclose(self) -> None:
        await self._invoker.aclose()


def _create(table: Sequence[_Added], url: URL, key: str) -> list[Filter]:
    """Return the filters of ``table`` that the settings of ``url`` add, with those the names under ``key`` name.

    ``-name`` leaves out the filter a setting adds under that name, and
    ``-default`` all of them, but for those that authenticate or limit
    calls: these run first whatever the names say, so that no
    named filter answers a call before them. Without ``default`` or ``-default``, the
    filters the settings add come first in the order of ``table``; with
    one, the others come where ``default`` stands.
    """
    names = url.get_parameter(key, comma_separated, ())
    excluded = {name[1:] for name in names if name.startswith("-")}
    # 1. The filters the settings add; the one that limits the calls under way counts them too.
    added = [
        row
        for row in table
        if url.get_parameter(row.key, row.convert, None)
        or any(url.get_method_parameters(row.key, row.convert).values())
    ]
    if any(row.name == "actives" for row in added):
        added = [row for row in added if row.name != "leastactive"]

    # 2. A name removes only what neither authenticates nor limits.
    for row in added:
        if row.forced and row.name in excluded:
            _logger.warning(
                "-%s in %s removes no filter: %s stays in force until its setting %s changes",
                row.name,
                key,
                row.name,
                row.key,
            )
    added = [row for row in added if row.forced or row.name not in excluded]

    # 3. With an explicit place for the defaults, the forced ones still come before every named filter.
    if "default" in names or "-default" in names:
        forced = [row.create(url) for row in added if row.forced]
        return forced + create_filters(names, url, defaults=[row.create(url) for row in added if not row.forced])
    return create_filters(names, url, defaults=[row.create(url) for row in added])
