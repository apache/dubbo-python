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

import attrs
import pytest

from dubbo import Status
from dubbo.cluster import StaticDirectory, create_cluster
from dubbo.cluster.router.media import MediaRouter
from dubbo.protocol.media import HTTP_JSON, IncompatibleMedia
from dubbo.url import URL

pytestmark = pytest.mark.anyio


async def test_a_media_cache_never_restores_a_provider_eliminated_by_an_earlier_router(provider, call, routed):
    old = provider("old")
    a = provider("a", query="tri.content-types=application/json")
    b = provider("b", query="tri.content-types=application/json")
    request = attrs.evolve(call, content_type=HTTP_JSON)
    async with routed(MediaRouter) as router:
        router.notify((old, a, b))
        subset = (old, a)
        first = router.route(subset, request)
        assert tuple(first) == (a,)
        assert router.route(subset, request) is first
        assert tuple(router.route((old, b), request)) == (b,)
        assert tuple(router.route((old, a, b), call)) == (old,)
        with pytest.raises(IncompatibleMedia, match="no compatible") as caught:
            router.route((old,), request)
        assert caught.value.status == Status.FAILED_PRECONDITION


async def test_each_registry_routes_its_own_providers_and_the_one_chosen_ends_a_call_none_of_them_serves(
    provider, call
):
    url = URL(protocol="consumer", parameters={"tri.content-type": HTTP_JSON})
    old = provider("old")
    new = provider("new", query="tri.content-types=application/json")
    primary = await create_cluster(
        url.update_parameters({"registry.preferred": "true"}), StaticDirectory([old], [MediaRouter(url)])
    )
    fallback = await create_cluster(url, StaticDirectory([new], [MediaRouter(url)]))
    outer = await create_cluster(url.update_parameters({"cluster": "zone-aware"}), StaticDirectory([primary, fallback]))
    try:
        result = await outer.invoke(call)

        assert isinstance(result.error, IncompatibleMedia)
        assert (result.error.status, old.calls, new.calls) == (Status.FAILED_PRECONDITION, 0, 0)
        assert (await fallback.invoke(call)).value == "new"
    finally:
        await outer.aclose()
