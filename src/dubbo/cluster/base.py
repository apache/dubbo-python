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

import logging
import random
import typing
from abc import ABC, abstractmethod
from collections.abc import Collection, Sequence
from contextlib import AsyncExitStack
from typing import ClassVar

from dubbo.constants import (
    CLUSTER_KEY,
    DEFAULT_CLUSTER,
    DEFAULT_LOADBALANCE,
    DEFAULT_STICKY,
    LOADBALANCE_KEY,
    STICKY_KEY,
)
from dubbo.exceptions import RpcError, Status
from dubbo.extension import ExtensionError, extension_point, extensions
from dubbo.protocol.media import IncompatibleMedia
from dubbo.rpc.invocation import Invocation, Invoker, Result
from dubbo.url import URL
from dubbo.utils.converters import boolean

from .directory import Directory
from .loadbalance import LoadBalance

__all__ = ["BaseCluster", "Cluster", "available_invokers", "create_cluster"]

_logger = logging.getLogger(__name__)

# Provider URLs a cluster remembers as setting what it has taken.
_MAX_COMPARED = 256


@extension_point("apache_dubbo.cluster")
class Cluster(Invoker, typing.Protocol):
    """Makes each call of a reference through its providers: which it tries, how often, and what a failure returns.

    Implement the `Invoker` contract with ``__init__(url, directory)``, or
    subclass `BaseCluster`, and install the class under the entry point
    group ``apache_dubbo.cluster``; the ``cluster`` parameter of the
    reference names it, ``failover`` by default.

    `create_cluster` creates one with the URL of the reference, whose
    parameters, such as ``loadbalance`` and ``retries``, configure it, and
    the directory it asks for candidates on every attempt, and enters it
    before its first call. It owns the directory: closing the cluster
    closes it. It is an invoker over the invokers of the directory, so a
    directory may hold clusters too, and it is available while the
    directory is.

    ``invoke`` runs in the event loop, for many calls at once, and returns
    a failure in `Result.error`. A call that finds no invoker in the
    directory ends with ``UNAVAILABLE``; otherwise each attempt chooses
    among the available invokers, or among all of them when none is,
    asking the one it chooses first and the others only when that one is
    not available.
    """

    def __init__(self, url: URL, directory: Directory) -> None: ...


class BaseCluster(Cluster, ABC):
    """The part of a cluster every strategy shares; a strategy implements `_invoke`.

    A call that the directory has no invoker for ends with ``UNAVAILABLE``
    before the strategy sees it.

    Each attempt chooses its invoker with the load balance of the method
    called: the one ``{method}.loadbalance`` names, else the one
    ``loadbalance`` names, else ``random``. With ``{method}.sticky``, else
    ``sticky``, true, it chooses the invoker it chose last again while that
    one is among the candidates and available.

    These parameters, and those a strategy adds to `_settings`, are the
    reference's unless the URL of the first invoker of a call sets them
    otherwise, as the override rules of consumers do; a running cluster
    takes them when that URL changes.

    Attributes:
        directory: Where the invokers of each attempt come from.
    """

    # The parameters, of the reference or of a method, that a running cluster takes again from its providers.
    _settings: ClassVar[tuple[str, ...]] = (LOADBALANCE_KEY, STICKY_KEY)

    def __init__(self, url: URL, directory: Directory) -> None:
        super().__init__(url, directory)

        self._url = url
        self.directory = directory
        # The settings taken from the providers, those that differ from the reference's, and the provider URLs known
        # to set them, by identity.
        self._overridden: dict[str, str] = {}
        self._compared: dict[int, URL] = {}
        self._configure(url)
        self._last: Invoker | None = None
        # The invokers last chosen among again, which of them were available, and those available: kept while
        # both stay the same, so that a load balance keeping state for each sequence, as a hash ring, keeps it.
        self._available: tuple[Sequence[Invoker], tuple[bool, ...], Sequence[Invoker]] | None = None

    @property
    def url(self) -> URL:
        return self._url

    @property
    def available(self) -> bool:
        return self.directory.available

    async def invoke(self, invocation: Invocation) -> Result:
        try:
            invokers = self.directory.candidates(invocation)
        except IncompatibleMedia as error:
            return Result(error=error)
        if not invokers:
            return Result(error=RpcError(Status.UNAVAILABLE, f"no provider of {invocation.interface} is available"))

        # The URL of a provider changes with the override rules, which may set how the reference is called.
        url = invokers[0].url
        if self._compared.get(id(url)) is not url:
            self._take_settings(url)
        return await self._invoke(invocation, invokers)

    async def aclose(self) -> None:
        await self.directory.aclose()

    def _configure(self, url: URL) -> None:
        """Read from ``url`` what each call uses; a strategy adds what it reads of `_settings`.

        Raises:
            ExtensionError: A load balance is not installed.
            ValueError: A parameter is invalid.
        """
        self._load_balance = _load_balance(url.parameters.get(LOADBALANCE_KEY, DEFAULT_LOADBALANCE), url)
        self._load_balances = {
            method: _load_balance(name, url) for method, name in url.get_method_parameters(LOADBALANCE_KEY, str).items()
        }
        self._sticky = url.get_parameter(STICKY_KEY, boolean, DEFAULT_STICKY)
        self._stickies = url.get_method_parameters(STICKY_KEY, boolean)

    def _take_settings(self, url: URL) -> None:
        """Take the `_settings` that ``url``, the URL of the first provider of a call, sets otherwise than the reference.

        Settings the cluster cannot take are logged, and those before stay.
        """
        own = self._url.parameters
        overridden = {
            key: value
            for key, value in url.parameters.items()
            if key.rpartition(".")[2] in self._settings and own.get(key) != value
        }
        # 1. The settings already taken: the URL is remembered, among a bounded number.
        if overridden == self._overridden:
            if len(self._compared) >= _MAX_COMPARED:
                self._compared.clear()
            self._compared[id(url)] = url
            return

        # 2. Other settings: they are taken, and the URLs remembered are compared again.
        # shortcut: providers that set different settings make the cluster read them at each change of the first
        # provider; keep what was read for each if rules come to set them for single providers.
        self._overridden = overridden
        self._compared = {id(url): url}
        before = vars(self).copy()
        try:
            self._configure(self._url.update_parameters(overridden))
        except (ExtensionError, ValueError):
            # What was read before the failure goes back.
            vars(self).update(before)
            _logger.warning(
                "Cannot call %s with the settings %s its providers come with; those before stay",
                self._url.path,
                overridden,
                exc_info=True,
            )

    def _select(self, invokers: Sequence[Invoker], invocation: Invocation) -> Invoker:
        """Return the invoker of an attempt of ``invocation`` among ``invokers``, as the load balance of its method chooses.

        One chosen while unavailable is chosen again among the available
        ones, if any, so that an attempt asks one invoker whether it is
        available while all are.
        """
        sticky = self._stickies.get(invocation.method, self._sticky)
        last = self._last
        if sticky and last is not None and last in invokers and last.available:
            return last

        load_balance = self._load_balances.get(invocation.method, self._load_balance)
        chosen = load_balance.select(invokers, invocation)
        if not chosen.available:
            available = self._available_among(invokers)
            if available is not invokers:
                chosen = load_balance.select(available, invocation)

        if sticky:
            self._last = chosen
        return chosen

    def _select_another(
        self, invokers: Sequence[Invoker], invocation: Invocation, tried: Collection[Invoker]
    ) -> Invoker:
        """Return the invoker of a further attempt of ``invocation`` among ``invokers``, one not in ``tried`` while any is left.

        The load balance chooses among ``invokers`` as they are, so that
        what it keeps for the sequence stays; only when it chooses one
        already tried, one of the others is taken at random, an available
        one if any.
        """
        chosen = self._select(invokers, invocation)
        if chosen not in tried:
            return chosen

        untried = [invoker for invoker in invokers if invoker not in tried]
        if not untried:
            return chosen

        chosen = random.choice([invoker for invoker in untried if invoker.available] or untried)
        if self._stickies.get(invocation.method, self._sticky):
            self._last = chosen
        return chosen

    def _available_among(self, invokers: Sequence[Invoker]) -> Sequence[Invoker]:
        """Return `available_invokers` of ``invokers``, the same sequence as last time while nothing changed."""
        flags = tuple(invoker.available for invoker in invokers)
        kept = self._available
        if kept is not None and kept[0] is invokers and kept[1] == flags:
            return kept[2]
        available = available_invokers(invokers)
        self._available = (invokers, flags, available)
        return available

    @abstractmethod
    async def _invoke(self, invocation: Invocation, invokers: Sequence[Invoker]) -> Result:
        """Make the call through ``invokers``, which holds at least one, and return how it ended."""


def available_invokers(invokers: Sequence[Invoker]) -> Sequence[Invoker]:
    """Return those of ``invokers`` that are available, ``invokers`` itself when all or none are."""
    available = [invoker for invoker in invokers if invoker.available]
    return invokers if len(available) == len(invokers) or not available else available


async def create_cluster(url: URL, directory: Directory) -> Cluster:
    """Open ``directory`` and return the cluster the ``cluster`` parameter of ``url`` names over it, ``failover`` when absent.

    The cluster is entered, and owns ``directory`` from the call on: closing
    the cluster closes it, and so does a failure to create or enter the
    cluster.

    Raises:
        ExtensionError: No implementation has that name.
    """
    async with AsyncExitStack() as stack:
        stack.push_async_callback(directory.aclose)
        await directory.__aenter__()
        cluster = extensions.get(Cluster, url.parameters.get(CLUSTER_KEY, DEFAULT_CLUSTER))(url, directory)
        # The cluster owns the directory from here on, and closing it closes what its entering opened too.
        stack.pop_all()
        stack.push_async_callback(cluster.aclose)
        await cluster.__aenter__()
        stack.pop_all()

    return cluster


def _load_balance(name: str, url: URL) -> LoadBalance:
    return extensions.get(LoadBalance, name)(url)
