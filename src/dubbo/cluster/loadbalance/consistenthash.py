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

import bisect
import hashlib
import math
from collections.abc import Iterator, Sequence
from fractions import Fraction

from dubbo.constants import HASH_ARGUMENTS_KEY, HASH_ATTACHMENT_KEY, HASH_BALANCE_FACTOR_KEY, HASH_NODES_KEY
from dubbo.filter.activecount import active_counts
from dubbo.rpc.invocation import Invocation, Invoker
from dubbo.url import URL
from dubbo.utils.converters import to_text

from .base import LoadBalance, PerSequence

__all__ = ["ConsistentHashLoadBalance"]

_NODES = 160
_ARGUMENTS = (0,)


class ConsistentHashLoadBalance(LoadBalance):
    """Chooses the provider that the arguments of a call hash to, so that equal arguments go to the same provider.

    It is ketama consistent hashing over a ring of 32-bit points. Each
    provider owns ``{method}.hash.nodes``, else ``hash.nodes``, else 160
    points: for ``i`` from 0 up to a quarter of them, the MD5 digest of its
    address followed by ``i``, as in ``10.0.0.1:20880`` and ``0``, read as
    four little-endian integers; of two providers on one point, the later
    keeps it. A call goes to the owner of the first point at or after the
    first such integer of the MD5 digest of its key, wrapping around. The
    key is the arguments at the indexes ``{method}.hash.arguments``, else
    ``hash.arguments``, else ``0``, given as comma-separated indexes; their
    text is joined with no separator, ``None`` as ``null`` and booleans as
    ``true`` and ``false``;
    an index beyond the arguments adds nothing. Weights play no part. A ring
    is built for each sequence of invokers a `PerSequence` keeps.

    ``{method}.hash.attachment``, else ``hash.attachment``, names an
    attachment whose value is the key instead, the first one if it repeats;
    a call without it is hashed by its arguments.

    ``{method}.hash.balance.factor``, else ``hash.balance.factor``, bounds
    the load of each provider, as consistent hashing with bounded loads
    does (https://arxiv.org/abs/1608.01350); without it, nothing does. A
    call goes to the first provider, from the point of its key on, whose
    calls of the method under way are below the factor times their average
    over the providers, this call included, rounded up. The calls under way
    are those the application makes, in the ``ActiveCounts`` of its scope,
    which the filter of each attempt on a provider counts while a factor is
    set.

    Raises:
        ValueError: ``hash.nodes`` is below 4, ``hash.arguments`` holds
            something other than integers, or ``hash.balance.factor`` is no
            finite number of at least 1.
        RuntimeError: A factor is set, and no application made the URL of
            the reference.
    """

    def __init__(self, url: URL) -> None:
        self._nodes = url.get_parameter(HASH_NODES_KEY, int, _NODES)
        self._method_nodes = url.get_method_parameters(HASH_NODES_KEY, int)
        if min([self._nodes, *self._method_nodes.values()]) < 4:
            raise ValueError(f"{HASH_NODES_KEY} must be at least 4")
        self._arguments = url.get_parameter(HASH_ARGUMENTS_KEY, _indexes, _ARGUMENTS)
        self._method_arguments = url.get_method_parameters(HASH_ARGUMENTS_KEY, _indexes)
        self._attachment = url.parameters.get(HASH_ATTACHMENT_KEY)
        self._method_attachments = url.get_method_parameters(HASH_ATTACHMENT_KEY, str)
        self._factor = url.get_parameter(HASH_BALANCE_FACTOR_KEY, _balance_factor, None)
        self._method_factors = url.get_method_parameters(HASH_BALANCE_FACTOR_KEY, _balance_factor)
        self._counts = active_counts(url) if self._factor is not None or self._method_factors else None
        self._rings = PerSequence(lambda invokers, method: _Ring(invokers, self._method_nodes.get(method, self._nodes)))

    def select(self, invokers: Sequence[Invoker], invocation: Invocation) -> Invoker:
        if len(invokers) == 1:
            return invokers[0]

        # 1. The key: the attachment, else the arguments.
        method = invocation.method
        name = self._method_attachments.get(method, self._attachment)
        attachment = invocation.attachments.get(name) if name else None
        if attachment is not None:
            key = to_text(attachment)
        else:
            arguments = invocation.arguments
            indexes = self._method_arguments.get(method, self._arguments)
            key = "".join(to_text(arguments[index]) for index in indexes if 0 <= index < len(arguments))

        # 2. Without a factor, the owner of the key.
        ring = self._rings.get(invokers, method)
        counts = self._counts
        if counts is None or (factor := self._method_factors.get(method, self._factor)) is None:
            return ring.get(key)

        # 3. With one, the first provider from there on below the bound, factor * (total + 1) / n, which a whole number
        # is below exactly when it is below the bound rounded up. One always is: were all at the bound or above, with
        # a factor of at least 1, their calls would add up to total + 1 or more. Whole numbers are compared, as the
        # bound of a factor such as 1.1 is not exact in floating point.
        active = {id(provider): counts.get(provider.url, method) for provider in ring.providers}
        bound = factor.numerator * (sum(active.values()) + 1)
        scale = factor.denominator * len(active)
        return next(provider for provider in ring.walk(key) if active[id(provider)] * scale < bound)


class _Ring:
    """The points of the providers on the ring, in order, and the owner of each."""

    def __init__(self, invokers: Sequence[Invoker], nodes: int) -> None:
        owners: dict[int, Invoker] = {}
        for invoker in invokers:
            address = invoker.url.address
            for index in range(nodes // 4):
                digest = _md5(f"{address}{index}")
                for number in range(4):
                    owners[_point(digest, number)] = invoker

        self._points = sorted(owners)
        self._owners = [owners[point] for point in self._points]
        # Each provider that owns a point; of two at one address, only the later does.
        self.providers = tuple({id(owner): owner for owner in self._owners}.values())

    def get(self, key: str) -> Invoker:
        """Return the owner of the first point at or after the point of ``key``, wrapping around."""
        index = bisect.bisect_left(self._points, _point(_md5(key), 0))
        return self._owners[index % len(self._points)]

    def walk(self, key: str) -> Iterator[Invoker]:
        """Yield each provider once, in the order their points follow that of ``key``, the one `get` returns first."""
        start = bisect.bisect_left(self._points, _point(_md5(key), 0))
        seen: set[int] = set()
        for index in range(start, start + len(self._owners)):
            owner = self._owners[index % len(self._owners)]
            if id(owner) not in seen:
                seen.add(id(owner))
                yield owner


def _md5(text: str) -> bytes:
    return hashlib.md5(text.encode(), usedforsecurity=False).digest()


def _point(digest: bytes, number: int) -> int:
    return int.from_bytes(digest[number * 4 : number * 4 + 4], "little")


def _indexes(value: str) -> tuple[int, ...]:
    return tuple(int(index) for index in value.split(","))


def _balance_factor(value: str) -> Fraction:
    if not 1 <= float(value) < math.inf:
        raise ValueError(f"must be a finite number of at least 1, not {value!r}")
    return Fraction(value)
