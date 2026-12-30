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

import itertools
import math
from contextlib import asynccontextmanager
from importlib.metadata import version

import anyio
import pytest
from anyio.lowlevel import checkpoint

from dubbo.config import ApplicationConfig, DubboConfig, ProtocolConfig, ShutdownConfig
from dubbo.extension import ApplicationScope, extensions
from dubbo.protocol.exported import ExportedService
from dubbo.registry import InterfaceRegistry, provider
from dubbo.registry.provider import (
    _InterfaceRegistration,
    _register_on_change,
    register_services,
)
from dubbo.rpc.definition import Method, Service
from dubbo.url import ADVERTISED_PORT, APPLICATION_SCOPE, CONFIG_CENTER_URL, URL
from dubbo.utils import KeptContexts, Latest

pytestmark = pytest.mark.anyio


class _Registry(InterfaceRegistry):
    def __init__(self, url, registered, removed):
        super().__init__(url)
        self.registered, self.removed = registered, removed

    @asynccontextmanager
    async def register(self, url):
        self.registered.append(url)
        try:
            yield
        finally:
            self.removed.append(url)

    def subscribe(self, interface, *, group, version):
        raise NotImplementedError("providers only register")

    async def aclose(self):
        pass

    async def __aenter__(self):
        return self


async def test_a_change_of_the_rules_applies_while_registering_an_earlier_one_still_fails() -> None:
    changes: Latest[None] = Latest()
    rules, applied, attempted = ["first"], [], []
    send, receive = anyio.create_memory_object_stream[None](math.inf)

    async def register() -> None:
        attempted.append(rules[0])
        send.send_nowait(None)
        await checkpoint()
        raise ConnectionError("the registry is down")

    with anyio.fail_after(5):
        async with send, receive, anyio.create_task_group() as task_group:
            task_group.start_soon(_register_on_change, changes, lambda: applied.append(rules[0]), register)
            changes.publish(None)
            await receive.receive()
            rules[0] = "second"
            changes.publish(None)
            await receive.receive()
            task_group.cancel_scope.cancel()

    assert applied == ["first", "second"]
    assert attempted == ["first", "second"]


async def test_a_change_of_the_rules_leaves_the_registration_under_way_to_finish_then_registers_again() -> None:
    changes: Latest[None] = Latest()
    rules, registered, cancelled = ["first"], [], []
    entered, proceed, done = anyio.Event(), anyio.Event(), anyio.Event()

    async def register() -> None:
        rule = rules[0]
        entered.set()
        try:
            await proceed.wait()
        except anyio.get_cancelled_exc_class():
            cancelled.append(rule)
            raise
        registered.append(rule)
        if rule == "third":
            done.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(_register_on_change, changes, lambda: None, register)
            changes.publish(None)
            await entered.wait()
            # Two changes while the first registration runs are registered once, as the rules then are.
            for rule in ("second", "third"):
                rules[0] = rule
                changes.publish(None)
                await anyio.wait_all_tasks_blocked()
            proceed.set()
            await done.wait()
            await anyio.wait_all_tasks_blocked()
            task_group.cancel_scope.cancel()

    assert (registered, cancelled) == (["first", "third"], [])


async def test_a_change_of_the_rules_during_the_delay_after_a_failure_registers_at_once(monkeypatch) -> None:
    monkeypatch.setattr(provider, "backoff", lambda: itertools.repeat(60.0))
    changes: Latest[None] = Latest()
    attempts: list[float] = []
    registered = anyio.Event()

    async def register() -> None:
        attempts.append(anyio.current_time())
        if len(attempts) == 1:
            raise ConnectionError("the registry is down")
        registered.set()

    started = anyio.current_time()
    with anyio.fail_after(5):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(_register_on_change, changes, lambda: None, register)
            changes.publish(None)
            await anyio.sleep(1)
            changes.publish(None)
            await registered.wait()
            task_group.cancel_scope.cancel()

    assert [at - started for at in attempts] == [0, 1]


async def test_simplification_keeps_an_overridden_interface_disabled_extra_keys_and_method_prefixes(config_store):
    registered, removed = [], []

    extensions.register(InterfaceRegistry, "recording", lambda url: _Registry(url, registered, removed))
    config_store.put(
        "demo.configurators",
        """scope: application
key: demo
configs:
  - side: provider
    parameters:
      interface: test.Greeter
      Greet.timeout: 500
      Greeting.timeout: 700
      custom: x
      disabled: "true"
""",
    )
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))
    definition = Service(
        interface="greeter", methods=[Method(name=name, request=(), response=None) for name in ("Greet", "Farewell")]
    )

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            attributes = {APPLICATION_SCOPE: scope}
            center = URL.parse("memory://rules").replace(attributes=attributes)
            served = URL.parse("tri://10.0.0.5:50051/greeter?application=demo").replace(
                attributes=attributes | {CONFIG_CENTER_URL: center}
            )
            registry = URL.parse(
                "recording://registry?register-mode=interface&simplified=true&extra-keys=custom"
            ).replace(attributes=attributes)
            exported = ExportedService(
                name="greeter",
                interface="greeter",
                definition=definition,
                url=served,
                reconfigure=lambda changes: None,
                registries=[registry],
            )

            async with register_services(config, [exported], scope):
                assert registered == [
                    URL(
                        protocol="tri",
                        host="10.0.0.5",
                        port=50051,
                        path="greeter",
                        parameters={
                            "application": "demo",
                            "dubbo": "2.0.2",
                            "release": version("apache-dubbo"),
                            "side": "provider",
                            "interface": "test.Greeter",
                            "Greet.timeout": "500",
                            "custom": "x",
                            "disabled": "true",
                        },
                    )
                ]

    assert removed == registered


@pytest.mark.parametrize(
    ("accepts", "expected"),
    [("tri", ["tri"]), ("-tri", ["dubbo"]), ("tri,-tri", ["tri"]), ("rest", []), ("-rest", ["tri", "dubbo"])],
)
async def test_a_registry_accepts_only_selected_protocols_of_services_that_register(
    isolated_extensions, accepts, expected
):
    registered, removed = [], []
    extensions.register(InterfaceRegistry, "recording", lambda url: _Registry(url, registered, removed))
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))
    definition = Service(interface="greeter", methods=[Method(name="Greet", request=(), response=None)])

    async with ApplicationScope() as scope:
        attributes = {APPLICATION_SCOPE: scope}
        registry = URL.parse(f"recording://registry?register-mode=interface&accepts={accepts}").replace(
            attributes=attributes
        )
        services = [
            ExportedService(
                name="greeter",
                interface="greeter",
                definition=definition,
                url=URL.parse(f"{protocol}://host:{port}/greeter?application=demo{options}").replace(
                    attributes=attributes
                ),
                reconfigure=lambda changes: None,
                registries=[registry],
            )
            for protocol, port, options in [("tri", 1, ""), ("dubbo", 2, ""), ("tri", 3, "&register=false")]
        ]

        async with register_services(config, services, scope):
            assert [url.protocol for url in registered] == expected

    assert removed == registered


@pytest.mark.parametrize("simplified", ["false", "true"])
async def test_a_registry_publishes_the_parameters_of_a_service_its_extra_keys_name(isolated_extensions, simplified):
    registered, removed = [], []

    extensions.register(InterfaceRegistry, "recording", lambda url: _Registry(url, registered, removed))
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))
    definition = Service(interface="greeter", methods=[Method(name="Greet", request=(), response=None)])

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            attributes = {APPLICATION_SCOPE: scope}
            served = URL.parse("tri://10.0.0.5:50051/greeter?application=demo&env=gray&threads=9").replace(
                attributes=attributes
            )
            registry = URL.parse(
                f"recording://registry?register-mode=interface&simplified={simplified}&extra-keys=env"
            ).replace(attributes=attributes)
            exported = ExportedService(
                name="greeter",
                interface="greeter",
                definition=definition,
                url=served,
                reconfigure=lambda changes: None,
                registries=[registry],
            )

            async with register_services(config, [exported], scope):
                [url] = registered
                assert url.parameters["env"] == "gray"
                assert "threads" not in url.parameters


@pytest.mark.parametrize(("advertised", "expected"), [({ADVERTISED_PORT: 30051}, 30051), ({}, 50051)])
async def test_a_service_is_registered_with_the_advertised_port_of_its_protocol(
    isolated_extensions, advertised, expected
):
    registered, removed = [], []

    extensions.register(InterfaceRegistry, "recording", lambda url: _Registry(url, registered, removed))
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))
    definition = Service(interface="greeter", methods=[Method(name="Greet", request=(), response=None)])

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            attributes = {APPLICATION_SCOPE: scope}
            served = URL.parse("tri://10.0.0.5:50051/greeter?application=demo").replace(
                attributes=attributes | advertised
            )
            registry = URL.parse("recording://registry?register-mode=interface").replace(attributes=attributes)
            exported = ExportedService(
                name="greeter",
                interface="greeter",
                definition=definition,
                url=served,
                reconfigure=lambda changes: None,
                registries=[registry],
            )

            async with register_services(config, [exported], scope):
                [url] = registered
                assert (url.host, url.port) == ("10.0.0.5", expected)


async def test_a_url_whose_registration_failed_is_registered_again_next_time():
    registered, removed = [], []
    failures = [ConnectionError("the registry is down")]

    class Flaky(_Registry):
        @asynccontextmanager
        async def register(self, url):
            if failures:
                raise failures.pop()
            async with super().register(url):
                yield

    first, second = URL.parse("tri://10.0.0.5:1/greeter?weight=1"), URL.parse("tri://10.0.0.5:1/greeter?weight=2")
    async with anyio.create_task_group() as task_group:
        registration = _InterfaceRegistration(
            registry=URL.parse("memory://registry"),
            client=Flaky(None, registered, removed),
            kept=KeptContexts(task_group),
        )

        with pytest.raises(ConnectionError):
            await registration.register([first])
        await registration.register([first])
        await registration.register([second])
        await registration.unregister()

    assert (registered, removed) == ([first, second], [first, second])


async def test_a_registration_is_entered_and_exited_in_one_task_whichever_task_registers_and_releases():
    tasks: list[tuple[str, int]] = []

    class Recording(_Registry):
        @asynccontextmanager
        async def register(self, url):
            tasks.append(("enter", anyio.get_current_task().id))
            yield
            tasks.append(("exit", anyio.get_current_task().id))

    url = URL.parse("tri://10.0.0.5:1/greeter")
    async with anyio.create_task_group() as task_group:
        registration = _InterfaceRegistration(
            registry=URL.parse("memory://registry"), client=Recording(None, [], []), kept=KeptContexts(task_group)
        )
        async with anyio.create_task_group() as registering:
            registering.start_soon(registration.register, [url])
        await registration.unregister()

    [(_, entered), (_, exited)] = tasks
    assert entered == exited
    assert entered != anyio.get_current_task().id


async def test_a_service_registered_nowhere_still_follows_its_override_rules(config_store):
    changes: list = []
    config_store.put(
        "demo.configurators",
        """scope: application
key: demo
configs:
  - side: provider
    parameters:
      tps: "1"
""",
    )
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))
    definition = Service(interface="greeter", methods=[Method(name="Greet", request=(), response=None)])

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            attributes = {APPLICATION_SCOPE: scope}
            center = URL.parse("memory://rules").replace(attributes=attributes)
            served = URL.parse("tri://10.0.0.5:50051/greeter?application=demo").replace(
                attributes=attributes | {CONFIG_CENTER_URL: center}
            )
            exported = ExportedService(
                name="greeter",
                interface="greeter",
                definition=definition,
                url=served,
                reconfigure=changes.append,
                registries=[],
            )

            async with register_services(config, [exported], scope):
                pass

    assert changes
    assert changes[-1].get("tps") == "1"


async def test_what_the_registrations_point_to_closes_after_they_leave(monkeypatch):
    events: list[str] = []

    class Metadata:
        def __init__(self, urls, stack, *, only_v2) -> None:
            assert not only_v2
            self.urls = ()
            self._stack = stack

        def retain(self, revisions) -> None:
            # As the export of the MetadataService, which registering an instance makes.
            self._stack.callback(events.append, "metadata closed")

    monkeypatch.setattr(provider, "LocalMetadata", Metadata)
    extensions.register(
        InterfaceRegistry, "recording", lambda url: _Registry(url, [], _Appending(events, "unregistered"))
    )
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))
    definition = Service(interface="greeter", methods=[Method(name="Greet", request=(), response=None)])

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            attributes = {APPLICATION_SCOPE: scope}
            registry = URL.parse("recording://registry?register-mode=interface").replace(attributes=attributes)
            served = URL.parse("tri://10.0.0.5:50051/greeter?application=demo").replace(attributes=attributes)
            exported = ExportedService(
                name="greeter",
                interface="greeter",
                definition=definition,
                url=served,
                reconfigure=lambda changes: None,
                registries=[registry],
            )
            async with register_services(config, [exported], scope):
                pass

    assert events == ["unregistered", "metadata closed"]


async def test_a_service_that_fails_to_unregister_leaves_the_others_to_unregister_and_the_stop_goes_on(
    caplog,
) -> None:
    released: list[str] = []

    class Failing(_Registry):
        @asynccontextmanager
        async def register(self, url):
            yield
            released.append(url.path)
            if url.path == "first":
                raise OSError("connection loss")

    extensions.register(InterfaceRegistry, "failing", lambda url: Failing(url, [], []))
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            attributes = {APPLICATION_SCOPE: scope}
            registry = URL.parse("failing://registry?register-mode=interface").replace(attributes=attributes)
            exported = [
                ExportedService(
                    name=name,
                    interface=name,
                    definition=Service(interface=name, methods=[Method(name="Greet", request=(), response=None)]),
                    # Such a registration outlives the session, so the warning cannot promise that it goes.
                    url=URL.parse(f"tri://10.0.0.5:50051/{name}?application=demo&dynamic=false").replace(
                        attributes=attributes
                    ),
                    reconfigure=lambda changes: None,
                    registries=[registry],
                )
                for name in ("first", "second")
            ]
            async with register_services(config, exported, scope):
                pass

    assert released == ["first", "second"]
    assert "Cannot unregister first from registry; its registration may remain" in caplog.text


class _Log(list):
    """A list that tells those waiting for it to have an item that satisfies a condition."""

    def __init__(self) -> None:
        super().__init__()
        self._appended = anyio.Event()

    def append(self, item) -> None:
        super().append(item)
        self._appended.set()
        self._appended = anyio.Event()

    async def until(self, condition) -> None:
        while not condition(self[-1]):
            await self._appended.wait()


class _Appending(list):
    def __init__(self, events: list[str], event: str) -> None:
        super().__init__()
        self._events, self._event = events, event

    def append(self, item) -> None:
        self._events.append(self._event)


_RULES = """scope: application
key: demo
configs:
  - side: provider
    parameters:
      timeout: {timeout}
"""


@pytest.mark.parametrize("mode", ["interface", "instance"])
async def test_registering_and_reregistering_on_a_rule_change_leaves_nothing_registered_whenever_cancelled(
    memory_zookeeper, config_store, cancel_at_every_step, mode
) -> None:
    ensemble = memory_zookeeper
    config = DubboConfig(
        application=ApplicationConfig(name="demo"),
        protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)},
        shutdown=ShutdownConfig(unregister_wait=0),
    )
    definition = Service(interface="greeter", methods=[Method(name="Greet", request=(), response=None)])
    rules = _RULES.format

    def kept() -> dict[str, bytes]:
        return {path: ensemble.nodes[path] for path in ensemble.owners}

    async with ApplicationScope() as scope:
        attributes = {APPLICATION_SCOPE: scope}
        center = URL.parse("memory://rules").replace(attributes=attributes)
        served = URL.parse("tri://10.0.0.5:50051/greeter?application=demo").replace(
            attributes=attributes | {CONFIG_CENTER_URL: center}
        )
        registry = URL.parse(f"zookeeper://127.0.0.1:2181?client=memory&group=cancelled&register-mode={mode}").replace(
            attributes=attributes
        )
        exported = ExportedService(
            name="greeter",
            interface="greeter",
            definition=definition,
            url=served,
            reconfigure=lambda changes: None,
            registries=[registry],
        )

        async def run() -> None:
            config_store.put("demo.configurators", rules(timeout=500))
            async with register_services(config, [exported], scope):
                before = kept()
                assert before
                config_store.put("demo.configurators", rules(timeout=700))
                while kept() == before or len(kept()) != len(before):
                    await ensemble.changed.wait()

        async def check(completed: bool) -> None:
            assert not kept()

        # The first run opens what the application shares, which the later ones find open.
        await run()
        await cancel_at_every_step(run, check, sockets=False)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("weight", "50"),
        ("timeout", "700"),
        ("disabled", "true"),
        ("loadbalance", "roundrobin"),
        ("retries", "5"),
        ("sticky", "true"),
        ("tps", "3"),
        ("executes", "2"),
        ("token", "secret"),
        ("greet.timeout", "900"),
    ],
)
async def test_a_provider_rule_reaches_the_registered_url_and_the_running_service_and_leaves_both_when_removed(
    config_store, key, value
) -> None:
    registered, removed, reconfigured = _Log(), [], _Log()
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))
    definition = Service(interface="greeter", methods=[Method(name="Greet", request=(), response=None)])

    with anyio.fail_after(10):
        async with ApplicationScope() as scope:
            extensions.register(InterfaceRegistry, "recording", lambda url: _Registry(url, registered, removed))
            attributes = {APPLICATION_SCOPE: scope}
            center = URL.parse("memory://rules").replace(attributes=attributes)
            served = URL.parse("tri://10.0.0.5:50051/greeter?application=demo").replace(
                attributes=attributes | {CONFIG_CENTER_URL: center}
            )
            registry = URL.parse("recording://registry?register-mode=interface").replace(attributes=attributes)
            exported = ExportedService(
                name="greeter",
                interface="greeter",
                definition=definition,
                url=served,
                reconfigure=reconfigured.append,
                registries=[registry],
            )

            async with register_services(config, [exported], scope):
                assert registered[-1].parameters.get(key) is None
                assert reconfigured[-1] == {}

                config_store.put(
                    "demo.configurators",
                    f"scope: application\nkey: demo\nconfigs:\n  - {{side: provider, parameters: {{{key}: '{value}'}}}}\n",
                )
                await registered.until(lambda url: url.parameters.get(key) == value)
                await reconfigured.until(lambda changes: changes == {key: value})

                config_store.put("demo.configurators", None)
                await registered.until(lambda url: key not in url.parameters)
                await reconfigured.until(lambda changes: changes == {})
