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

import asyncio
import hashlib

import anyio
import attrs
import pytest
from v2.nacos import ConfigParam, NacosException

from dubbo.transport.nacos import NacosError
from dubbo.transport.nacos.sdk import SdkNacosConfigClient
from dubbo.transport.nacos.sdk import config as sdk_config
from dubbo.url import URL

pytestmark = pytest.mark.anyio


@attrs.define(kw_only=False)
class _Configs:
    """A configuration service of the SDK that another writer changes once while it is read."""

    content: str | tuple[str, str]
    interference: str | None = None
    published: list[tuple[str, str, str, str]] = attrs.field(factory=list)
    execute_config_listen_channel: asyncio.Queue[None] = attrs.field(factory=asyncio.Queue)

    @property
    def grpc_client_proxy(self):
        return self

    async def start(self):
        pass

    async def server_health(self):
        return True

    async def shutdown(self):
        pass

    async def get_config(self, param: ConfigParam) -> str | tuple[str, str]:
        return self.content

    async def publish_config(self, param: ConfigParam) -> bool:
        self.published.append((param.data_id, param.group, param.content, param.cas_md5))
        if self.interference is not None:
            self.content, self.interference = self.interference, None
            raise NacosException(500, "Cas publish fail,server md5 may have changed.")
        self.content = param.content
        return True


@pytest.mark.parametrize(("current", "md5"), [("", "0"), ("a", hashlib.md5(b"a").hexdigest())])
async def test_sdk_writes_a_configuration_if_it_is_still_what_was_read(monkeypatch, current, md5):
    configs = _Configs(content=current)
    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: configs)

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        await client.update("d", "g", lambda content: (content or "") + "b")

    assert configs.published == [("d", "g", current + "b", md5)]


async def test_sdk_reads_the_local_cache_it_falls_back_to_as_the_configuration(monkeypatch):
    configs = _Configs(content=("a", ""))
    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: configs)

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        assert await client.get("d", "g") == "a"


async def test_sdk_fails_a_read_whose_fallback_finds_no_local_cache(monkeypatch):
    configs = _Configs(content=("", ""))
    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: configs)

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        with pytest.raises(NacosError, match="cannot read d"):
            await client.get("d", "g")


async def test_sdk_reads_a_configuration_again_that_changed_before_it_was_written(monkeypatch):
    configs = _Configs(content="a", interference="a,c")
    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: configs)

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        await client.update("d", "g", lambda content: f"{content},b")

    assert configs.content == "a,c,b"
    assert configs.published == [
        ("d", "g", "a,b", hashlib.md5(b"a").hexdigest()),
        ("d", "g", "a,c,b", hashlib.md5(b"a,c").hexdigest()),
    ]


async def test_sdk_watch_cancelled_while_adding_its_listener_leaves_none(monkeypatch):
    class Configs:
        def __init__(self):
            self.grpc_client_proxy = self
            self.execute_config_listen_channel = asyncio.Queue()
            self.listeners = []

        async def start(self):
            pass

        async def server_health(self):
            return True

        async def shutdown(self):
            pass

        async def add_listener(self, data_id, group, listener):
            self.listeners.append(listener)
            await anyio.sleep_forever()

        async def remove_listener(self, data_id, group, listener):
            self.listeners.remove(listener)

    configs = Configs()
    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: configs)

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        with anyio.move_on_after(0.1):
            async with client.watch("d", "g"):
                pytest.fail("the watch was not cancelled")

    assert configs.listeners == []


async def test_sdk_watch_keeps_a_change_told_while_it_read_the_first_value(monkeypatch):
    class Configs:
        def __init__(self):
            self.grpc_client_proxy = self
            self.execute_config_listen_channel = asyncio.Queue()
            self.listener = None

        async def start(self):
            pass

        async def server_health(self):
            return True

        async def shutdown(self):
            pass

        async def add_listener(self, data_id, group, listener):
            self.listener = listener

        async def remove_listener(self, data_id, group, listener):
            pass

        async def get_config(self, param):
            # A newer value is told while the older one is on its way back.
            await self.listener("", param.group, param.data_id, "new")
            return "old"

    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: Configs())

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client, client.watch("d", "g") as values:
        with anyio.fail_after(5):
            assert await anext(values) == "new"


class _Recording:
    """A configuration service of the SDK that records what is read and watched."""

    def __init__(self) -> None:
        self.grpc_client_proxy = self
        self.execute_config_listen_channel: asyncio.Queue[None] = asyncio.Queue()
        self.listened: list[str] = []
        self.read: list[str] = []

    async def start(self):
        pass

    async def server_health(self):
        return True

    async def shutdown(self):
        pass

    async def add_listener(self, data_id, group, listener):
        self.listened.append(data_id)

    async def remove_listener(self, data_id, group, listener):
        pass

    async def get_config(self, param: ConfigParam) -> str:
        self.read.append(param.data_id)
        return "rule"


async def test_sdk_neither_watches_nor_reads_a_name_nacos_refuses_and_warns_of_it_once(monkeypatch, caplog):
    configs = _Recording()
    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: configs)

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        async with client.watch("Echo:*:blue.condition-router", "dubbo") as contents:
            first = await anext(contents)
        async with client.watch("Echo::blue.condition-router", "dubbo") as contents:
            valid = await anext(contents)
        async with client.watch("Echo:*:blue.condition-router", "dubbo") as contents:
            again = await anext(contents)
        read = await client.get("Echo:*:blue.condition-router", "dubbo")

    assert (first, valid, again, read) == (None, "rule", None, None)
    assert (configs.listened, configs.read) == (["Echo::blue.condition-router"], ["Echo::blue.condition-router"])
    warnings = [record for record in caplog.records if "Echo:*:blue.condition-router" in record.getMessage()]
    assert len(warnings) == 1


@pytest.mark.parametrize(
    "name",
    [
        # Numeric to Python's isalnum, but neither a letter nor a digit to Java.
        "Echo½.condition-router",
        # A letter, but two UTF-16 units to Java, neither of them a letter.
        "Echo\U0001d400.condition-router",
        ".",
        "..",
    ],
)
async def test_sdk_refuses_a_name_nacos_refuses_as_java_checks_it(monkeypatch, name):
    configs = _Recording()
    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: configs)

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        read = await client.get(name, "dubbo")
        named = await client.get("Écho٣.condition-router", "dubbo")

    assert (read, named, configs.read) == (None, "rule", ["Écho٣.condition-router"])


class _Store:
    """A configuration service of the SDK holding the one configuration it is told of, each call taking event loop steps."""

    def __init__(self):
        self.grpc_client_proxy = self
        self.execute_config_listen_channel = asyncio.Queue()
        self.stopping = False
        self.listen_task = asyncio.create_task(self._listen())
        self.shut_down = False
        self.content = ""
        self.listeners = []
        self.published = []
        self.failure = None
        # Writes by others that land between a read and the write after it.
        self.conflicts = 0
        # Reads that Nacos declines while others write, which the SDK answers from an empty local cache.
        self.declined = 0

    async def start(self):
        await anyio.sleep(0)

    async def server_health(self):
        await anyio.sleep(0)
        return True

    async def shutdown(self):
        self.stopping = True
        await self.listen_task
        self.shut_down = True

    async def _listen(self):
        while not self.stopping:
            try:
                await self.execute_config_listen_channel.get()
            except asyncio.CancelledError:
                return
            await anyio.sleep(0)

    async def get_config(self, param):
        await anyio.sleep(0)
        if self.failure is not None:
            raise self.failure
        if self.declined:
            self.declined -= 1
            return ("", "")
        return self.content

    async def publish_config(self, param):
        await anyio.sleep(0)
        self.published.append((param.content, param.cas_md5))
        if self.conflicts:
            self.conflicts -= 1
            self.content += "+"
            raise NacosException(500, "Cas publish fail,server md5 may have changed.")
        if self.failure is not None:
            raise self.failure
        self.content = param.content
        return True

    async def add_listener(self, data_id, group, listener):
        # The SDK holds the listener before the server answers.
        self.listeners.append(listener)
        await anyio.sleep(0)

    async def remove_listener(self, data_id, group, listener):
        # The SDK drops the listener before it tells the server.
        self.listeners.remove(listener)
        await anyio.sleep(0)


@pytest.fixture
def store(monkeypatch):
    services = []

    def create(settings):
        services.append(_Store())
        return services[-1]

    monkeypatch.setattr(sdk_config, "NacosConfigService", create)
    return services


async def test_sdk_leaves_no_listener_whenever_a_watch_is_cancelled(cancel_at_every_step, store):
    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        [service] = store

        async def run():
            async with client.watch("d", "g") as contents:
                assert await anext(contents) is None

        async def check(completed):
            assert service.listeners == []

        await cancel_at_every_step(run, check, sockets=False)


async def test_sdk_shuts_down_the_service_of_a_connection_that_is_cancelled_while_it_starts(
    cancel_at_every_step, store
):
    async def run():
        client = SdkNacosConfigClient(URL.parse("nacos://n"))
        await client.__aenter__()
        with anyio.CancelScope(shield=True):
            await client.aclose()

    async def check(completed):
        assert [service.shut_down for service in store] == [True] * len(store)
        store.clear()

    await cancel_at_every_step(run, check, sockets=False)


async def test_sdk_that_is_closed_twice_disconnects_once(store):
    client = await SdkNacosConfigClient(URL.parse("nacos://n")).__aenter__()

    await client.aclose()
    await client.aclose()

    assert [service.shut_down for service in store] == [True]


async def test_closing_during_a_config_listen_request_disconnects_the_rpc_client(monkeypatch):
    sending, response = anyio.Event(), anyio.Event()

    class Listening(_Store):
        async def _listen(self):
            await self.execute_config_listen_channel.get()
            sending.set()
            await response.wait()

        async def shutdown(self):
            response.set()
            await super().shutdown()

    service = Listening()
    monkeypatch.setattr(sdk_config, "NacosConfigService", lambda settings: service)
    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client, client.watch("d", "g"):
        await sending.wait()

    assert service.shut_down


async def test_sdk_that_is_not_connected_refuses_to_read_write_or_watch(store):
    client = SdkNacosConfigClient(URL.parse("nacos://n"))

    with pytest.raises(RuntimeError, match="the Nacos configuration client is not connected"):
        await client.get("d", "g")
    with pytest.raises(RuntimeError, match="the Nacos configuration client is not connected"):
        await client.update("d", "g", lambda content: "x")
    with pytest.raises(RuntimeError, match="the Nacos configuration client is not connected"):
        async with client.watch("d", "g"):
            pass


async def test_sdk_does_not_write_content_that_an_update_leaves_as_it_was(store):
    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        [service] = store
        service.content = "a"

        await client.update("d", "g", lambda content: content or "")

    assert service.published == []


@pytest.mark.parametrize("conflict", ["conflicts", "declined"], ids=["write", "read"])
async def test_sdk_tries_a_conflicting_update_again_for_ten_seconds_then_fails(store, conflict):
    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        [service] = store
        setattr(service, conflict, 1000)
        started = anyio.current_time()

        with pytest.raises(NacosError, match="cannot write d: it kept changing"):
            await client.update("d", "g", lambda content: f"{content}!")
        elapsed = anyio.current_time() - started

    # Waits double from 0.2 s to 1 s, a random half of each spent; none passes the ten seconds.
    assert 9 <= elapsed <= 10


async def test_sdk_tries_an_update_the_server_declines_again_as_a_conflict(store, monkeypatch):
    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        [service] = store

        async def decline(param):
            service.published.append(param.content)
            return len(service.published) == 3

        monkeypatch.setattr(service, "publish_config", decline)
        await client.update("d", "g", lambda content: "x")

    assert service.published == ["x", "x", "x"]


@pytest.mark.parametrize(
    "failure",
    [
        NacosException(403, "no right"),
        NacosException(400, "Param check invalid"),
        NacosException(500, "Request nacos config server failed: timeout"),
    ],
    ids=["forbidden", "invalid", "server-error"],
)
async def test_sdk_fails_an_update_the_server_refuses_for_another_reason_than_a_conflict_at_once(store, failure):
    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        [service] = store

        async def publish(param):
            service.published.append(param.content)
            raise failure

        service.publish_config = publish
        with pytest.raises(NacosError, match="cannot write d") as raised:
            await client.update("d", "g", lambda content: "x")

    assert (service.published, raised.value.__cause__) == (["x"], failure)


async def test_sdk_writes_an_update_that_a_conflict_delayed_on_the_content_it_found_last(store):
    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        [service] = store
        service.content = "a"
        service.conflicts = 3

        await client.update("d", "g", lambda content: f"{content}!")

    assert service.content == "a+++!"


async def test_sdk_writes_an_update_whose_reads_nacos_declined_while_others_wrote_on_the_content_it_reads_next(store):
    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        [service] = store
        service.content = "a"
        service.declined = 2

        await client.update("d", "g", lambda content: f"{content}!")

    assert service.published == [("a!", hashlib.md5(b"a").hexdigest())]


@pytest.mark.parametrize(
    "operation",
    [
        lambda client: client.get("d", "g"),
        lambda client: client.update("d", "g", lambda content: "x"),
        lambda client: client.watch("d", "g").__aenter__(),
    ],
    ids=["get", "update", "watch"],
)
async def test_sdk_fails_a_read_the_server_fails_with_nacos_error_that_keeps_the_cause(store, operation):
    failure = NacosException(500, "the server is away")

    async with SdkNacosConfigClient(URL.parse("nacos://n")) as client:
        [service] = store
        service.failure = failure
        with pytest.raises(NacosError, match="the server is away") as raised:
            await operation(client)

    assert raised.value.__cause__ is failure
    assert service.listeners == []
