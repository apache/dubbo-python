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

from dubbo import RpcError, Status
from dubbo.filter import chain_filters, create_service_filters

pytestmark = pytest.mark.anyio


async def test_a_full_queue_refuses_new_calls_and_cancellation_releases_the_place(gate, call, url):
    config = url.update_parameters({"threads": "1", "queues": "1"})
    invoker = chain_filters(gate, create_service_filters(config))
    queued = anyio.CancelScope()
    replies = []

    async def enqueue():
        with queued:
            await invoker.invoke(call("wait_cancelled"))

    async def run():
        replies.append((await invoker.invoke(call("last"))).value)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(invoker.invoke, call("wait_first"))
        await anyio.wait_all_tasks_blocked()
        tasks.start_soon(enqueue)
        await anyio.wait_all_tasks_blocked()
        rebuilt = chain_filters(gate, create_service_filters(config))
        refused = await rebuilt.invoke(call("refused"))
        assert isinstance(refused.error, RpcError)
        assert refused.error.status is Status.RESOURCE_EXHAUSTED
        queued.cancel()
        await anyio.wait_all_tasks_blocked()
        tasks.start_soon(run)
        await anyio.wait_all_tasks_blocked()
        assert gate.entered == ["wait_first"]
        gate.opened.set()
    assert replies == ["last"]
    assert gate.entered == ["wait_first", "last"]


@pytest.mark.parametrize("mode", ["default", "isolation"])
async def test_dispatch_can_be_shared_or_isolated_by_service(gate, call, url, mode):
    first = url.update_parameters({"threads": "1", "executor-management-mode": mode})
    second = first.replace(path="example.Other")
    busy = chain_filters(gate, create_service_filters(first))
    other = chain_filters(gate, create_service_filters(second))
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(busy.invoke, call("wait"))
        await anyio.wait_all_tasks_blocked()
        answer = await other.invoke(call("other"))
        gate.opened.set()
    if mode == "default":
        assert isinstance(answer.error, RpcError)
        assert answer.error.status is Status.RESOURCE_EXHAUSTED
    else:
        assert answer.value == "other"
    assert (await other.invoke(call("after"))).value == "after"


async def test_named_executor_limits_services_on_different_ports_and_listener_failures_are_isolated(
    gate, call, url, isolated_extensions, caplog
):
    from dubbo.extension import extensions
    from dubbo.filter import ExhaustionListener

    refused = []

    class Observe:
        def rejected(self, interface, method, *, active, waiting):
            refused.append((method, active, waiting))
            raise RuntimeError("observer offline")

    extensions.register(ExhaustionListener, "observe", Observe)
    config = url.update_parameters({"threads": "1", "executor": "shared", "threadpool.exhausted.listeners": "observe"})
    first = chain_filters(gate, create_service_filters(config))
    second = chain_filters(gate, create_service_filters(config.replace(port=2, path="else")))
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(first.invoke, call("wait"))
        await anyio.wait_all_tasks_blocked()
        answer = await second.invoke(call("full"))
        gate.opened.set()
    assert answer.error.status is Status.RESOURCE_EXHAUSTED
    assert refused == [("full", 1, 0)]
    assert "observer offline" in caplog.text
    assert (await second.invoke(call("after"))).value == "after"


async def test_consumer_capacity_is_held_for_the_call_and_waiting_has_a_deadline(gate, call, url):
    from dubbo.filter.capacity import CapacityFilter

    config = url.update_parameters({"threads": "1", "queues": "1", "full.timeout": "42"})
    first = chain_filters(gate, [CapacityFilter(config, consumer=True)])
    second = chain_filters(gate, [CapacityFilter(config.replace(path="other"), consumer=True)])
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(first.invoke, call("wait"))
        await anyio.wait_all_tasks_blocked()
        start = anyio.current_time()
        answer = await second.invoke(call("full"))
        assert anyio.current_time() - start == pytest.approx(0.042)
        gate.opened.set()
    assert answer.error.status is Status.DEADLINE_EXCEEDED
    assert (await second.invoke(call("after"))).value == "after"


async def test_consumer_queue_time_is_not_added_to_the_call_budget(gate, call, url):
    from dubbo.filter.capacity import CapacityFilter

    capacity = CapacityFilter(url.update_parameters({"threads": "1", "queues": "1", "timeout": "100"}), consumer=True)

    async def release():
        await anyio.sleep(0.08)
        gate.opened.set()

    async def slow(invocation):
        await anyio.sleep(0.05)
        return await gate.invoke(invocation)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(capacity.invoke, gate.invoke, call("wait"))
        await anyio.wait_all_tasks_blocked()
        tasks.start_soon(release)
        start = anyio.current_time()
        answer = await capacity.invoke(slow, call("queued"))
        assert anyio.current_time() == pytest.approx(start + 0.1)
    assert answer.error.status is Status.DEADLINE_EXCEEDED
    assert (await capacity.invoke(gate.invoke, call("after"))).value == "after"


@pytest.mark.parametrize("enabled", [False, True])
async def test_queue_metrics_do_not_require_rpc_metrics(enabled, gate, call, url):
    from dubbo.config import MetricsConfig, TracingConfig
    from dubbo.filter.telemetry import Telemetry

    telemetry = Telemetry(
        "a", MetricsConfig(enabled=True, enable_rpc=False, enable_threadpool=enabled), TracingConfig()
    )
    invoker = chain_filters(gate, create_service_filters(url.update_parameters({"threads": "1"})))
    async with telemetry.open(url.scope), anyio.create_task_group() as tasks:
        tasks.start_soon(invoker.invoke, call("wait"))
        await anyio.wait_all_tasks_blocked()
        assert (await invoker.invoke(call("full"))).error.status is Status.RESOURCE_EXHAUSTED
        gate.opened.set()
    assert ("dubbo_queue_rejections_total{" in telemetry.prometheus()) is enabled
    assert len(telemetry.snapshot()) == int(enabled)
