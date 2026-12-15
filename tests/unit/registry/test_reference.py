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
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import anyio
import attrs
import pytest

from dubbo.cluster import LoadBalance
from dubbo.exceptions import RpcError, Status
from dubbo.extension import ApplicationScope, extensions
from dubbo.protocol import Exporter, Protocol
from dubbo.registry import get_interface_registry, reference
from dubbo.registry.consumer import Consumer
from dubbo.rpc.definition import Method, Service
from dubbo.rpc.invocation import Invocation, Invoker, Result
from dubbo.url import APPLICATION_SCOPE, CONFIG_CENTER_URL, URL

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("mode", "preferred"),
    [("instance", [None]), ("interface", [None]), ("all", ["true", None])],
)
async def test_only_the_instances_of_mode_all_are_preferred_over_its_interfaces(monkeypatch, mode, preferred):
    seen: list[str | None] = []

    class Cluster:
        async def aclose(self) -> None:
            pass

    async def create_cluster(url, directory):
        if url.parameters.get("cluster") != "zone-aware":
            seen.append(url.parameters.get("registry.preferred"))
        return Cluster()

    monkeypatch.setattr(reference, "create_cluster", create_cluster)
    monkeypatch.setattr(reference, "DynamicDirectory", lambda *args, retry_first: None)
    monkeypatch.setattr(reference, "create_routers", lambda names, url: [])
    registry = URL.parse(f"memory://registry?register-mode={mode}").replace(attributes={APPLICATION_SCOPE: object()})
    consumer = Consumer(interface="test.Greeter", group=None, version=None, parameters={})

    await reference._refer_registry(
        registry, consumer, Service(interface="test.Greeter", methods=()), URL.parse("consumer://h/test.Greeter")
    )

    assert seen == preferred


class _Provider(Invoker):
    """The invoker of one provider, which records its calls in its protocol with the parameters of the URL it was referred with."""

    def __init__(self, url: URL, protocol: "_FakeProtocol") -> None:
        self._url, self._protocol = url, protocol
        self.closed = False

    @property
    def url(self) -> URL:
        return self._url

    async def invoke(self, invocation: Invocation) -> Result:
        self._protocol.calls.append((self._url.host or "", dict(self._url.parameters)))
        if self._url.host in self._protocol.failing:
            return Result(error=RpcError(Status.UNAVAILABLE, "down"))
        return Result(value=self._url.host)

    async def aclose(self) -> None:
        self.closed = True
        self._protocol.touch()


class _FakeProtocol(Protocol):
    """The protocol ``fake``, whose invokers record their calls and fail those to the hosts of ``failing``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.failing: set[str] = set()
        self.referred: list[_Provider] = []
        self.changed = anyio.Event()

    def touch(self) -> None:
        """Tell the waiters that an invoker was made or closed."""
        self.changed.set()
        self.changed = anyio.Event()

    async def refer(self, url: URL, definition: Service) -> Invoker:
        invoker = _Provider(url, self)
        self.referred.append(invoker)
        self.touch()
        return invoker

    async def export(self, url: URL, definition: Service, invoker: Invoker) -> Exporter:
        raise NotImplementedError

    async def aclose(self) -> None:
        pass


class _Last(LoadBalance):
    """Chooses the last of the providers."""

    def __init__(self, url: URL) -> None:
        pass

    def select(self, invokers: Sequence[Invoker], invocation: Invocation) -> Invoker:
        return invokers[-1]


_GREET = Invocation(
    interface="test.Greeter", method="greet", definition=Method(name="greet", request=(), response=None)
)
_HOSTS = ("10.0.0.1", "10.0.0.2")


class _Reference:
    """A reference to the providers 10.0.0.1 and 10.0.0.2 of a registry, and the configuration center it follows, in memory."""

    def __init__(self, cluster: Invoker, fake: _FakeProtocol, store: Any) -> None:
        self.cluster, self.fake, self._store = cluster, fake, store

    async def call(self) -> Result:
        return await self.cluster.invoke(_GREET)

    async def rule(self, parameters: dict[str, str], providers: tuple[str, ...]) -> None:
        """Put the rule that gives ``providers``, or every one, ``parameters`` as a consumer, and wait until the references use them."""
        flow = ", ".join(f"{key}: '{value}'" for key, value in parameters.items())
        addresses = ", ".join(f"'{host}:1'" for host in providers)
        self._store.put(
            "web.configurators",
            f"scope: application\nkey: web\nconfigs:\n  - {{side: consumer, parameters: {{{flow}}}, providerAddresses: [{addresses}]}}\n",
        )
        with anyio.fail_after(5):
            while not self._applied(parameters, providers or _HOSTS):
                await self.fake.changed.wait()

    def _applied(self, parameters: dict[str, str], hosts: tuple[str, ...]) -> bool:
        latest = {invoker.url.host: invoker for invoker in self.fake.referred}
        if parameters.get("disabled") == "true":
            return all(latest[host].closed for host in hosts)
        return all(latest[host].url.parameters.get(key) == value for host in hosts for key, value in parameters.items())


@asynccontextmanager
async def _reference(config_store: Any, **parameters: str) -> AsyncIterator[_Reference]:
    fake = _FakeProtocol()
    extensions.register(Protocol, "fake", lambda: fake)
    extensions.register(LoadBalance, "last", _Last)
    async with ApplicationScope() as scope:
        attributes = {APPLICATION_SCOPE: scope}
        center = URL.parse("memory://rules").replace(attributes=attributes)
        registry = URL.parse(
            "zookeeper://127.0.0.1:2181?client=memory&group=overrides&register-mode=interface"
        ).replace(attributes=attributes)
        query = "&".join(f"{key}={value}" for key, value in {"application": "web", **parameters}.items())
        url = URL.parse(f"consumer://10.0.0.9/test.Greeter?{query}").replace(
            attributes=attributes | {CONFIG_CENTER_URL: center}
        )
        consumer = Consumer(
            interface="test.Greeter", group=None, version=None, parameters=url.parameters, attributes=url.attributes
        )
        async with AsyncExitStack() as stack:
            interface_registry = await get_interface_registry(registry)
            for host in _HOSTS:
                await stack.enter_async_context(
                    interface_registry.register(URL.parse(f"fake://{host}:1/test.Greeter?application=greeter"))
                )
            definition = Service(interface="test.Greeter", methods=())
            cluster = await reference._refer_registry(registry, consumer, definition, url)
            stack.push_async_callback(cluster.aclose)
            yield _Reference(cluster, fake, config_store)


async def _hosts(ref: _Reference, calls: int = 4) -> set[str | None]:
    """Return the hosts that ``calls`` calls reach."""
    return {(await ref.call()).value for _ in range(calls)}


async def _attempts(ref: _Reference) -> int:
    """Return the attempts one call makes when every provider is unavailable."""
    ref.fake.failing.update(_HOSTS)
    made = len(ref.fake.calls)
    await ref.call()
    return len(ref.fake.calls) - made


async def _timeout(ref: _Reference) -> str | None:
    """Return the ``timeout`` that the invoker taking one call is referred with."""
    await ref.call()
    return ref.fake.calls[-1][1].get("timeout")


# The key a rule sets on the providers it names, and what a running reference does before and after it.
_BOTH = {"10.0.0.1", "10.0.0.2"}
_TAKEN: dict[str, tuple[dict[str, str], dict[str, str], tuple[str, ...], Any, Any, Any]] = {
    "timeout": ({"timeout": "100"}, {"timeout": "9"}, (), _timeout, "100", "9"),
    "weight": ({"loadbalance": "roundrobin"}, {"weight": "0"}, ("10.0.0.1",), _hosts, _BOTH, {"10.0.0.2"}),
    "disabled": ({"loadbalance": "roundrobin"}, {"disabled": "true"}, ("10.0.0.1",), _hosts, _BOTH, {"10.0.0.2"}),
    "loadbalance": ({"loadbalance": "roundrobin"}, {"loadbalance": "last"}, (), _hosts, _BOTH, {"10.0.0.2"}),
    "sticky": ({"loadbalance": "roundrobin"}, {"sticky": "true"}, (), lambda ref: _hosts(ref, 6), _BOTH, None),
    "retries": ({"retries": "0"}, {"retries": "3"}, (), _attempts, 1, 4),
    "method-retries": ({"retries": "0"}, {"greet.retries": "3"}, (), _attempts, 1, 4),
}


@pytest.mark.parametrize(
    ("base", "rule", "providers", "observe", "before", "after"), _TAKEN.values(), ids=_TAKEN.keys()
)
async def test_a_running_reference_takes_the_parameters_an_override_rule_of_consumers_sets(
    memory_zookeeper, config_store, base, rule, providers, observe, before, after
) -> None:
    async with _reference(config_store, **{"loadbalance": "roundrobin", **base}) as ref:
        with anyio.fail_after(5):
            assert await observe(ref) == before

            await ref.rule(rule, providers)

            observed = await observe(ref)
    if after is None:
        # Sticky: one provider takes every call.
        assert len(observed) == 1
    else:
        assert observed == after


async def test_a_running_reference_keeps_the_cluster_an_override_rule_of_consumers_sets_for_its_providers(
    memory_zookeeper, config_store
) -> None:
    async with _reference(config_store, retries="2") as ref:
        with anyio.fail_after(5):
            before = await _attempts(ref)

            await ref.rule({"cluster": "failfast"}, ())

            # The providers are called with the parameter, but the strategy was chosen when the reference was made.
            after = await _attempts(ref)
            seen = {parameters.get("cluster") for _, parameters in ref.fake.calls[-after:]}

    assert (before, after, seen) == (3, 3, {"failfast"})


@asynccontextmanager
async def _two_registries(memory_zookeeper: Any, east: str, west: str) -> AsyncIterator[Invoker]:
    """Yield the reference to 10.0.0.1 of a registry set up with ``east`` and to 10.0.0.2 of one set up with ``west``."""
    fake = _FakeProtocol()
    extensions.register(Protocol, "fake", lambda: fake)
    async with ApplicationScope() as scope, AsyncExitStack() as stack:
        attributes = {APPLICATION_SCOPE: scope}
        registries = [
            URL.parse(
                f"zookeeper://127.0.0.1:2181?client=memory&group={group}&register-mode=interface&{query}"
            ).replace(attributes=attributes)
            for group, query in (("east", east), ("west", west))
        ]
        for registry, host in zip(registries, _HOSTS, strict=True):
            interface_registry = await get_interface_registry(registry)
            await stack.enter_async_context(
                interface_registry.register(URL.parse(f"fake://{host}:1/test.Greeter?application=greeter"))
            )
        url = URL.parse("consumer://10.0.0.9/test.Greeter?application=web").replace(attributes=attributes)
        definition = Service(interface="test.Greeter", methods=())
        async with reference.refer(url, definition, (), registries, generic=None) as invoker:
            with anyio.fail_after(5):
                while len(fake.referred) < 2:
                    await fake.changed.wait()
            yield invoker


@pytest.mark.parametrize("compatible", [None, "direct", "discovered"])
async def test_mixed_references_filter_direct_urls_before_choosing_a_provider(
    memory_zookeeper, monkeypatch, compatible
):
    fake = _FakeProtocol()

    async def protocol(name, scope):
        return fake

    monkeypatch.setattr(reference, "get_protocol", protocol)
    async with ApplicationScope() as scope, AsyncExitStack() as stack:
        attributes = {APPLICATION_SCOPE: scope}
        registry = URL.parse("zookeeper://127.0.0.1:2181?client=memory&register-mode=interface").replace(
            attributes=attributes
        )
        url = URL.parse("consumer://10.0.0.9/test.Greeter?application=web").replace(attributes=attributes)
        definition = Service(interface="test.Greeter", methods=())
        direct = [URL.parse("dubbo://binary:1/test.Greeter")]
        if compatible == "direct":
            direct.append(URL.parse("tri://direct:2/test.Greeter?tri.content-types=application/json"))
        request = attrs.evolve(_GREET, content_type="application/json")
        async with reference.refer(url, definition, direct, [registry], generic=None) as invoker:
            if compatible == "discovered":
                # The outer directory does not change when the registry first finds a provider.
                unavailable = await invoker.invoke(request)
                assert unavailable.error is not None
                assert unavailable.error.status == Status.FAILED_PRECONDITION
                interface = await get_interface_registry(registry)
                provider = URL.parse(
                    "tri://discovered:3/test.Greeter?application=greeter&tri.content-types=application/json"
                )
                await stack.enter_async_context(interface.register(provider))
                with anyio.fail_after(5):
                    while len(fake.referred) < 2:
                        await fake.changed.wait()
            result = await invoker.invoke(request)
            if compatible is None:
                assert result.error is not None
                assert result.error.status == Status.FAILED_PRECONDITION
                assert fake.calls == []
                assert (await invoker.invoke(_GREET)).value == "binary"
            else:
                assert result.value == compatible
                assert [host for host, _ in fake.calls] == [compatible]


async def test_provider_updates_log_registry_addresses_without_connection_parameters(memory_zookeeper, caplog):
    with caplog.at_level(logging.DEBUG, logger="dubbo.cluster.directory.dynamic"):
        async with _two_registries(memory_zookeeper, "accessToken=private-east", "accessToken=private-west"):
            pass

    assert "zookeeper://127.0.0.1:2181" in caplog.text
    assert "private-" not in caplog.text


async def test_a_reference_to_several_registries_calls_the_one_in_the_zone_of_its_call(memory_zookeeper) -> None:
    zoned = Invocation(
        interface="test.Greeter",
        method="greet",
        definition=Method(name="greet", request=(), response=None),
        attachments={"registry.zone": "west"},
    )

    async with _two_registries(memory_zookeeper, "zone=east", "zone=west") as invoker:
        results = [(await invoker.invoke(zoned)).value for _ in range(4)]

    assert results == ["10.0.0.2"] * 4


async def test_the_last_registry_selects_the_outer_cluster(memory_zookeeper) -> None:
    async with _two_registries(memory_zookeeper, "cluster=unknown", "cluster=failfast") as invoker:
        assert invoker.url.parameters["cluster"] == "failfast"
        assert (await invoker.invoke(_GREET)).value in _HOSTS


async def test_a_reference_to_several_registries_never_calls_one_that_weighs_nothing(memory_zookeeper) -> None:
    async with _two_registries(memory_zookeeper, "weight=0", "weight=100") as invoker:
        results = [(await invoker.invoke(_GREET)).value for _ in range(8)]

    assert results == ["10.0.0.2"] * 8
