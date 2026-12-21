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

from dubbo.config_center.nacos import NacosConfigCenter
from dubbo.extension import ApplicationScope
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio


async def test_entry_is_the_configuration_of_its_key_as_data_id_in_its_group(memory_nacos_config):
    memory_nacos_config.put("dubbo.yaml", "dubbo", "application: {name: orders}")
    memory_nacos_config.put("dubbo.yaml", "orders", "application: {name: billing}")

    async with (
        ApplicationScope() as scope,
        NacosConfigCenter(
            URL.parse("nacos://n:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        ) as center,
    ):
        assert await center.get("dubbo.yaml", group="dubbo") == "application: {name: orders}"
        assert await center.get("dubbo.yaml", group="orders") == "application: {name: billing}"
        assert await center.get("orders", group="dubbo.yaml") is None
        async with center.watch("dubbo.yaml", group="orders") as values:
            with anyio.fail_after(5):
                assert await anext(values) == "application: {name: billing}"
                memory_nacos_config.put("dubbo.yaml", "orders", None)
                assert await anext(values) is None


async def test_a_closed_center_leaves_the_client_it_shares_to_the_application(memory_nacos_config):
    async with ApplicationScope() as scope:
        url = URL.parse("nacos://n:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope})
        async with NacosConfigCenter(url) as center:
            assert await center.get("rules", group="dubbo") is None
        [client] = memory_nacos_config.clients
        closed_with_center = client.closed
        with pytest.raises(RuntimeError, match="the configuration center is not connected"):
            await center.get("rules", group="dubbo")

    assert (closed_with_center, client.closed) == (False, True)


async def test_a_center_that_is_not_connected_refuses_to_read_or_watch(memory_nacos_config):
    center = NacosConfigCenter(URL.parse("nacos://n:8848?client=memory"))

    with pytest.raises(RuntimeError, match="the configuration center is not connected"):
        await center.get("rules", group="dubbo")
    with pytest.raises(RuntimeError, match="the configuration center is not connected"):
        async with center.watch("rules", group="dubbo"):
            pass
