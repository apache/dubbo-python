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

import pytest

from dubbo import Result, Status
from dubbo.cluster import Merger
from dubbo.extension import extensions

pytestmark = pytest.mark.anyio


async def test_only_one_replica_of_each_group_contributes(provider, open_cluster, call):
    first = provider("first", Result(value=[1]), query="group=a")
    other = provider("other", Result(value=[2]), query="group=a")
    second = provider("second", Result(value=[3]), query="group=b")
    async with open_cluster("mergeable", first, other, second, query="greet.merger=true") as cluster:
        assert (await cluster.invoke(call)).value == [1, 3]
        assert (await cluster.invoke(call)).value == [2, 3]
    assert (first.calls, other.calls, second.calls) == (1, 1, 2)


async def test_map_merge_uses_group_order_and_skips_failures(provider, open_cluster, call, unavailable):
    first = provider("first", Result(value={"a": 1, "b": 2}), query="group=a")
    second = provider("second", Result(value={"b": 3}), query="group=b")
    failed = provider("failed", unavailable, query="group=c")
    async with open_cluster("mergeable", first, second, failed, query="merger=default") as cluster:
        assert (await cluster.invoke(call)).value == {"a": 1, "b": 3}
    async with open_cluster("mergeable", provider("failed", unavailable), query="merger=true") as cluster:
        assert await cluster.invoke(call) == Result()


async def test_named_merger_and_unsupported_scalar(provider, open_cluster, call, isolated_extensions):
    class Total:
        def merge(self, values):
            return sum(values)

    extensions.register(Merger, "total", Total)
    for merger in ("total", "true"):
        first = provider("first", Result(value=2), query="group=a")
        second = provider("second", Result(value=3), query="group=b")
        async with open_cluster("mergeable", first, second, query=f"merger={merger}") as cluster:
            result = await cluster.invoke(call)
        if merger == "total":
            assert result.value == 5
        else:
            assert result.error.status is Status.INTERNAL


async def test_unconfigured_methods_and_streams_only_call_one_provider(provider, open_cluster, call, streaming_call):
    for invocation, query in ((call, "merger=true&greet.merger=false"), (streaming_call, "merger=true")):
        a, b = provider("a", query="group=a"), provider("b", query="group=b")
        async with open_cluster("mergeable", a, b, query=query) as cluster:
            assert (await cluster.invoke(invocation)).value == "a"
        assert a.calls + b.calls == 1
