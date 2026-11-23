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
from contextlib import aclosing

import anyio
import attrs
import pytest

from dubbo import Invocation, Invoker, Result, RpcError, Status
from dubbo.cluster import Cluster, LoadBalance, StaticDirectory, create_cluster, failback
from dubbo.cluster.available import AvailableCluster
from dubbo.cluster.broadcast import BroadcastCluster
from dubbo.cluster.directory import Directory
from dubbo.cluster.failback import FailbackCluster
from dubbo.cluster.failfast import FailfastCluster
from dubbo.cluster.failover import FailoverCluster
from dubbo.cluster.failsafe import FailsafeCluster
from dubbo.cluster.forking import ForkingCluster
from dubbo.extension import ExtensionError, extensions
from dubbo.url import URL

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("strategy", ["failfast", "failover"])
async def test_a_cluster_without_providers_returns_unavailable(strategy, open_cluster, call):
    async with open_cluster(strategy) as cluster:
        result = await cluster.invoke(call)

    assert isinstance(result.error, RpcError)
    assert (result.error.status, result.error.message) == (
        Status.UNAVAILABLE,
        "no provider of test.Greeter is available",
    )


@pytest.mark.parametrize(
    ("name", "implementation"),
    [
        ("failfast", FailfastCluster),
        ("failover", FailoverCluster),
        ("available", AvailableCluster),
        ("broadcast", BroadcastCluster),
        ("failback", FailbackCluster),
        ("failsafe", FailsafeCluster),
        ("forking", ForkingCluster),
    ],
    ids=["failfast", "failover", "available", "broadcast", "failback", "failsafe", "forking"],
)
def test_cluster_strategies_are_installed(name, implementation):
    assert extensions.get(Cluster, name) is implementation


async def test_closing_a_cluster_closes_its_directory_providers(provider, open_cluster):
    first, second = provider("a"), provider("b")

    async with open_cluster("failfast", first, second):
        assert (first.closed, second.closed) == (False, False)

    assert (first.closed, second.closed) == (True, True)


async def test_a_cluster_can_call_and_close_another_cluster(provider, unavailable, call):
    down, up = provider("a", unavailable), provider("b", Result(value="ok"))
    inner = await create_cluster(URL.parse("consumer://h/test.Greeter?cluster=failfast"), StaticDirectory([down]))

    async with aclosing(
        await create_cluster(
            URL.parse("consumer://h/test.Greeter?cluster=failover&loadbalance=roundrobin"), StaticDirectory([inner, up])
        )
    ) as outer:
        result = await outer.invoke(call)

    assert (result, down.calls, up.calls, down.closed, up.closed) == (Result(value="ok"), 1, 1, True, True)


@pytest.mark.parametrize("strategy", ["failfast", "failover"])
async def test_a_cluster_calls_an_available_provider_before_an_unavailable_one(strategy, provider, open_cluster, call):
    down, up = provider("down", up=False), provider("up")

    async with open_cluster(strategy, down, up) as cluster:
        result = await cluster.invoke(call)

    assert (result.value, down.calls, up.calls) == ("up", 0, 1)


@pytest.mark.parametrize("strategy", ["failfast", "failover"])
async def test_a_cluster_calls_an_unavailable_provider_when_none_is_available(strategy, provider, open_cluster, call):
    first, second = provider("first", up=False), provider("second", up=False)

    async with open_cluster(strategy, first, second) as cluster:
        result = await cluster.invoke(call)

    assert (result.value, first.calls, second.calls) == ("first", 1, 0)


async def test_a_cluster_asks_only_the_provider_it_chooses_whether_it_is_available(provider, open_cluster, call):
    asked: list[str] = []

    class Asked(type(provider("a"))):
        @property
        def available(self) -> bool:
            asked.append(self.url.host)
            return self.up

    providers = [Asked(url=provider(host).url, results=(Result(value=host),)) for host in "abcd"]

    async with open_cluster("failfast", *providers) as cluster:
        result = await cluster.invoke(call)

    assert asked == [result.value]


async def test_a_cluster_passes_unchanged_candidates_to_its_load_balance(isolated_extensions, provider, call):
    seen: list[Sequence[Invoker]] = []

    class Recording:
        def __init__(self, url: URL) -> None:
            pass

        def select(self, invokers: Sequence[Invoker], invocation: Invocation) -> Invoker:
            seen.append(invokers)
            return invokers[0]

    extensions.register(LoadBalance, "recording", Recording)
    directory = StaticDirectory([provider("a"), provider("b")])

    async with aclosing(
        await create_cluster(URL.parse("consumer://h/test.Greeter?cluster=failfast&loadbalance=recording"), directory)
    ) as cluster:
        await cluster.invoke(call)
        await cluster.invoke(call)

        assert seen[0] is seen[1] is directory.candidates(call)


async def test_a_cluster_reports_the_availability_of_its_directory(provider, open_cluster):
    remote = provider("a")

    async with open_cluster("failfast", remote) as cluster:
        assert cluster.available is True
        remote.up = False
        assert cluster.available is False


async def test_create_cluster_opens_the_strategy_named_by_the_url(provider):
    remote = provider("a")

    async with aclosing(
        await create_cluster(URL.parse("consumer://h/test.Greeter?cluster=failfast"), StaticDirectory([remote]))
    ) as cluster:
        assert isinstance(cluster, FailfastCluster)
        assert remote.closed is False

    assert remote.closed is True


async def test_create_cluster_closes_its_directory_when_the_strategy_cannot_be_loaded(provider):
    orphaned = provider("a")

    with pytest.raises(ExtensionError, match="'nope'"):
        await create_cluster(URL.parse("consumer://h/test.Greeter?cluster=nope"), StaticDirectory([orphaned]))

    assert orphaned.closed is True


async def test_a_method_uses_its_own_load_balance(isolated_extensions, provider, open_cluster, call, invocation):
    @attrs.define(kw_only=True)
    class Picking:
        index: int

        def select(self, invokers: Sequence[Invoker], invocation: Invocation) -> Invoker:
            return invokers[self.index]

    extensions.register(LoadBalance, "first", lambda url: Picking(index=0))
    extensions.register(LoadBalance, "last", lambda url: Picking(index=-1))
    first, last = provider("a"), provider("b")

    async with open_cluster("failfast", first, last, query="loadbalance=first&greet.loadbalance=last") as cluster:
        await cluster.invoke(call)
        await cluster.invoke(invocation("other"))

    assert (first.calls, last.calls) == (1, 1)


async def test_a_sticky_reference_calls_the_provider_it_called_last(provider, open_cluster, call):
    first, second = provider("a"), provider("b")

    async with open_cluster("failfast", first, second, query="sticky=true") as cluster:
        for _ in range(3):
            await cluster.invoke(call)

    assert (first.calls, second.calls) == (3, 0)


async def test_a_sticky_reference_moves_on_when_its_provider_becomes_unavailable(provider, open_cluster, call):
    first, second = provider("a"), provider("b")

    async with open_cluster("failfast", first, second, query="sticky=true") as cluster:
        await cluster.invoke(call)
        first.up = False
        await cluster.invoke(call)
        first.up = True
        await cluster.invoke(call)

    assert (first.calls, second.calls) == (1, 2)


async def test_a_method_is_sticky_on_its_own(provider, open_cluster, call, invocation):
    first, second = provider("a"), provider("b")

    async with open_cluster("failfast", first, second, query="greet.sticky=true") as cluster:
        results = [(await cluster.invoke(call)).value for _ in range(2)]
        others = [(await cluster.invoke(invocation("other"))).value for _ in range(2)]

    assert (results, sorted(others)) == (["a", "a"], ["a", "b"])


async def test_a_cluster_passes_the_same_available_candidates_while_none_changes(isolated_extensions, provider, call):
    seen: list[Sequence[Invoker]] = []

    class FirstThenRecording:
        def __init__(self, url: URL) -> None:
            pass

        def select(self, invokers: Sequence[Invoker], invocation: Invocation) -> Invoker:
            seen.append(invokers)
            return invokers[0]

    extensions.register(LoadBalance, "first", FirstThenRecording)
    down, up, other = provider("a", up=False), provider("b"), provider("c")
    directory = StaticDirectory([down, up, other])

    async with aclosing(
        await create_cluster(URL.parse("consumer://h/test.Greeter?cluster=failfast&loadbalance=first"), directory)
    ) as cluster:
        await cluster.invoke(call)
        await cluster.invoke(call)
        other.up = False
        await cluster.invoke(call)

    # Each call selects among all, then among the available ones, which stay one sequence until one changes.
    assert list(seen[1]) == list(seen[3]) == [up, other]
    assert seen[1] is seen[3]
    assert list(seen[5]) == [up]
    assert seen[5] is not seen[3]


async def test_a_cluster_that_fails_to_enter_is_closed_with_its_directory(isolated_extensions, provider):
    closed: list[str] = []

    class Failing(FailfastCluster):
        async def __aenter__(self):
            closed.append("opened")
            raise RuntimeError("cannot enter")

        async def aclose(self) -> None:
            closed.append("cluster")
            await super().aclose()

    extensions.register(Cluster, "failing", Failing)
    remote = provider("a")

    with pytest.raises(RuntimeError, match="cannot enter"):
        await create_cluster(URL.parse("consumer://h/test.Greeter?cluster=failing"), StaticDirectory([remote]))

    assert (closed, remote.closed) == (["opened", "cluster"], True)


@pytest.mark.parametrize(
    ("strategy", "query", "calls"),
    [
        ("failover", "retries=3", [1, 1, 1, 1]),
        ("forking", "forks=3", [0, 1, 1, 1]),
        ("failback", "retries=1", [0, 0, 1, 1]),
    ],
    ids=["failover", "forking", "failback"],
)
async def test_a_cluster_asks_its_load_balance_with_the_candidates_unchanged_and_leaves_a_provider_it_tried(
    strategy, query, calls, isolated_extensions, monkeypatch, provider, unavailable, call
):
    monkeypatch.setattr(failback, "_RETRY_INTERVAL", 0)
    seen: list[Sequence[Invoker]] = []

    class Recording:
        def __init__(self, url: URL) -> None:
            pass

        def select(self, invokers: Sequence[Invoker], invocation: Invocation) -> Invoker:
            seen.append(invokers)
            return invokers[0]

    extensions.register(LoadBalance, "recording", Recording)
    providers = [provider(host, unavailable) for host in "abcd"]
    directory = StaticDirectory(providers)
    url = URL.parse(f"consumer://h/test.Greeter?cluster={strategy}&loadbalance=recording&{query}")

    async with aclosing(await create_cluster(url, directory)) as cluster:
        await cluster.invoke(call)
        await anyio.wait_all_tasks_blocked()

        # The load balance chose the first provider each time; every later attempt still went to another.
        assert sorted(remote.calls for remote in providers) == calls
        assert len(seen) > 1
        assert all(invokers is directory.candidates(call) for invokers in seen)


@attrs.define(kw_only=True)
class _Replaced(Directory):
    """Gives ``invokers``, which a test replaces as a change of the override rules does."""

    invokers: tuple[Invoker, ...]

    def candidates(self, invocation: Invocation) -> Sequence[Invoker]:
        return self.invokers

    async def aclose(self) -> None:
        pass


async def test_a_running_cluster_takes_the_retries_the_urls_of_its_providers_come_to_set(provider, unavailable, call):
    directory = _Replaced(invokers=(provider("a", unavailable),))
    url = URL.parse("consumer://h/test.Greeter?cluster=failover&retries=2")

    async with aclosing(await create_cluster(url, directory)) as cluster:
        await cluster.invoke(call)
        overridden = provider("a", unavailable, query="retries=0&greet.retries=4")
        directory.invokers = (overridden,)
        await cluster.invoke(call)
        again = provider("a", unavailable, query="retries=0")
        directory.invokers = (again,)
        await cluster.invoke(call)

    assert (overridden.calls, again.calls) == (5, 1)


async def test_a_running_cluster_takes_the_load_balance_and_the_stickiness_the_urls_of_its_providers_come_to_set(
    isolated_extensions, provider, call
):
    class First:
        def __init__(self, url: URL) -> None:
            pass

        def select(self, invokers: Sequence[Invoker], invocation: Invocation) -> Invoker:
            return invokers[0]

    extensions.register(LoadBalance, "first", First)
    directory = _Replaced(invokers=(provider("a"), provider("b")))
    url = URL.parse("consumer://h/test.Greeter?cluster=failfast&loadbalance=roundrobin")

    async with aclosing(await create_cluster(url, directory)) as cluster:
        before = [(await cluster.invoke(call)).value for _ in range(4)]
        directory.invokers = (provider("a", query="loadbalance=first"), provider("b", query="loadbalance=first"))
        first = [(await cluster.invoke(call)).value for _ in range(4)]
        directory.invokers = (provider("a", query="sticky=true"), provider("b", query="sticky=true"))
        sticky = [(await cluster.invoke(call)).value for _ in range(4)]

    assert sorted(before) == ["a", "a", "b", "b"]
    assert first == ["a"] * 4
    assert len(set(sticky)) == 1


async def test_a_running_cluster_keeps_its_settings_when_the_urls_of_its_providers_set_one_it_cannot_take(
    provider, unavailable, call, caplog
):
    directory = _Replaced(invokers=(provider("a", unavailable),))
    url = URL.parse("consumer://h/test.Greeter?cluster=failover&retries=1")

    async with aclosing(await create_cluster(url, directory)) as cluster:
        overridden = provider("a", unavailable, query="retries=many&loadbalance=missing")
        directory.invokers = (overridden,)
        await cluster.invoke(call)
        await cluster.invoke(call)

    assert overridden.calls == 4
    assert len(caplog.records) == 1
