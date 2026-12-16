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

"""Call one replica of each service group and combine the successful replies."""

import logging
import typing
from collections.abc import Sequence
from typing import Any

from dubbo.constants import GROUP_KEY, MERGER_KEY
from dubbo.exceptions import RpcError, Status
from dubbo.extension import extension_point, extensions
from dubbo.rpc.definition import RpcType
from dubbo.rpc.invocation import Invocation, Invoker, Result
from dubbo.url import URL
from dubbo.utils.async_ import map_limited

from .base import BaseCluster
from .loadbalance.base import PerSequence

__all__ = ["MergeableCluster", "Merger"]

_logger = logging.getLogger(__name__)


@extension_point("apache_dubbo.merger")
class Merger(typing.Protocol):
    """Combine successful results from multiple service groups in directory order."""

    def merge(self, values: Sequence[Any]) -> Any:
        """Return a value of the method's return type."""
        ...


class _Collections:
    def merge(self, values: Sequence[Any]) -> Any:
        first = values[0]
        if not all(type(value) is type(first) for value in values):
            raise ValueError("groups returned different types")
        if first is None:
            return None
        if isinstance(first, dict):
            return {key: item for value in values for key, item in value.items()}
        if isinstance(first, (list, tuple, set, frozenset)):
            return type(first)(item for value in values for item in value)
        raise ValueError("a scalar result needs a named merger")


def _merger(name: str) -> Merger | None:
    if name in ("", "false"):
        return None
    if name in ("true", "default"):
        return _Collections()
    return extensions.get(Merger, name)()


def _by_group(invokers: Sequence[Invoker], method: str) -> dict[str, list[Invoker]]:
    groups: dict[str, list[Invoker]] = {}
    for invoker in invokers:
        groups.setdefault(invoker.url.parameters.get(GROUP_KEY, ""), []).append(invoker)
    return groups


class MergeableCluster(BaseCluster):
    """Merge one unary result per group when the reference or method selects a merger.

    Calls without a merger and streaming calls go to one provider. The
    default merger combines like collections. Later groups win duplicate
    map keys. A failed group is logged and contributes no value. As in
    Java, when every group returns an error the merged value is null.
    """

    def _configure(self, url: URL) -> None:
        super()._configure(url)
        self._groups = PerSequence(_by_group)
        self._merger = url.get_parameter(MERGER_KEY, _merger, None)
        self._methods = url.get_method_parameters(MERGER_KEY, _merger)

    async def _invoke(self, invocation: Invocation, invokers: Sequence[Invoker]) -> Result:
        merger = self._methods.get(invocation.method, self._merger)
        if merger is None or invocation.definition.rpc_type is not RpcType.UNARY:
            return await self._select(invokers, invocation).invoke(invocation)

        groups = self._groups.get(invokers, invocation.method)

        async def call(group: str) -> Result:
            return await self._select(groups[group], invocation).invoke(invocation)

        results = await map_limited(groups, call, len(groups))
        values = []
        for group, result in zip(groups, results, strict=True):
            if result.error is None:
                values.append(result.value)
            else:
                _logger.warning(
                    "Calling %s.%s in the group %r failed; the merged result leaves it out",
                    invocation.interface,
                    invocation.method,
                    group,
                    exc_info=result.error,
                )
        if len(values) <= 1:
            return Result(value=values[0] if values else None)
        try:
            return Result(value=merger.merge(values))
        except Exception as error:
            return Result(error=RpcError(Status.INTERNAL, f"cannot merge group results ({type(error).__name__})"))
