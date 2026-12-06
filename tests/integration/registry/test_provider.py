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

import anyio
import pytest
from anyio import to_thread
from kazoo.exceptions import NoNodeError

from dubbo.config import ApplicationConfig, DubboConfig, ShutdownConfig
from dubbo.extension import ApplicationScope
from dubbo.protocol.exported import ExportedService
from dubbo.registry.provider import register_services
from dubbo.rpc.definition import Method, Service
from dubbo.url import APPLICATION_SCOPE, CONFIG_CENTER_URL, URL

pytestmark = [pytest.mark.anyio, pytest.mark.zookeeper]

_RULES = """scope: application
key: demo
configs:
  - side: provider
    parameters:
      timeout: {timeout}
"""


async def _ephemeral_nodes(client, path: str) -> list[str]:
    """Return the ephemeral nodes at and under ``path``, which a ZooKeeper session owns."""

    def walk(path: str) -> list[str]:
        try:
            stat = client._kazoo.exists(path)
            if stat is None:
                return []
            if stat.ephemeralOwner:
                return [path]
            return [node for child in client._kazoo.get_children(path) for node in walk(f"{path}/{child}")]
        except NoNodeError:
            return []

    return await to_thread.run_sync(walk, path)


@pytest.mark.parametrize("mode", ["interface", "instance"])
async def test_registering_on_a_rule_change_leaves_no_node_while_the_client_lives_whenever_cancelled(
    real_registry_address, config_store, cancel_at_every_step, zk, delete_tree, mode
) -> None:
    root = "/" + URL.parse(real_registry_address).parameters["group"]
    config = DubboConfig(application=ApplicationConfig(name="demo"), shutdown=ShutdownConfig(unregister_wait=0))
    definition = Service(interface="greeter", methods=[Method(name="Greet", request=(), response=None)])
    rules = _RULES.format

    async with ApplicationScope() as scope, zk(real_registry_address) as observer:
        attributes = {APPLICATION_SCOPE: scope}
        center = URL.parse("memory://rules").replace(attributes=attributes)
        served = URL.parse("tri://10.0.0.5:50051/greeter?application=demo").replace(
            attributes=attributes | {CONFIG_CENTER_URL: center}
        )
        registry = URL.parse(f"{real_registry_address}&register-mode={mode}").replace(attributes=attributes)
        exported = ExportedService(
            name="greeter",
            interface="greeter",
            definition=definition,
            url=served,
            reconfigure=lambda changes: None,
            registries=[registry],
        )

        async def kept() -> list[tuple[str, bytes]]:
            return [(node, await observer.get(node)) for node in await _ephemeral_nodes(observer, root)]

        async def run() -> None:
            config_store.put("demo.configurators", rules(timeout=500))
            async with register_services(config, [exported], scope):
                before = await kept()
                assert before
                config_store.put("demo.configurators", rules(timeout=700))
                with anyio.fail_after(10):
                    while (now := await kept()) == before or len(now) != len(before):
                        await anyio.sleep(0.01)

        async def check(completed: bool) -> None:
            with anyio.fail_after(3):
                while await kept():
                    await anyio.sleep(0.01)

        await run()
        await cancel_at_every_step(run, check, sockets=False, limit=2000)
        await delete_tree(observer, root)
