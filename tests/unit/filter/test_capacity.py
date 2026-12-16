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


async def test_each_service_has_slots_of_its_own(gate, call, url):
    first = url.update_parameters({"threads": "1"})
    second = first.replace(path="example.Other")
    busy = chain_filters(gate, create_service_filters(first))
    other = chain_filters(gate, create_service_filters(second))
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(busy.invoke, call("wait"))
        await anyio.wait_all_tasks_blocked()
        answer = await other.invoke(call("other"))
        gate.opened.set()
    assert answer.value == "other"


@pytest.mark.parametrize("parameters", [{"threads": "0"}, {"threads": "1", "queues": "-2"}])
def test_capacity_needs_a_slot_and_a_queue_length_of_minus_one_or_more(url, parameters):
    from dubbo.filter.capacity import CapacityFilter

    with pytest.raises(ValueError, match="invalid threads or queues"):
        CapacityFilter(url.update_parameters(parameters))


def test_references_sharing_consumer_slots_must_agree_on_their_number(url):
    from dubbo.filter.capacity import CapacityFilter

    CapacityFilter(url.update_parameters({"threads": "2"}), consumer=True)
    with pytest.raises(ValueError, match="must agree on threads"):
        CapacityFilter(url.replace(path="other").update_parameters({"threads": "3"}), consumer=True)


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
    assert (answer.error.status, answer.error.message) == (
        Status.DEADLINE_EXCEEDED,
        "com.example.UserService.full got no consumer slot within 0.042 seconds",
    )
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
        assert anyio.current_time() - start == pytest.approx(0.1)

    assert (answer.error.status, answer.error.message) == (
        Status.DEADLINE_EXCEEDED,
        "com.example.UserService.queued did not complete within 0.1 seconds, the wait for a consumer slot included",
    )
    assert (await capacity.invoke(gate.invoke, call("after"))).value == "after"


async def test_a_call_made_while_its_task_holds_a_slot_takes_another_slot(gate, call, url):
    from dubbo.filter.capacity import CapacityFilter

    capacity = CapacityFilter(url.update_parameters({"threads": "2"}), consumer=True)

    async def nested(invocation):
        return await capacity.invoke(gate.invoke, call("inner"))

    answer = await capacity.invoke(nested, call("outer"))

    assert (answer.value, answer.error) == ("inner", None)
    assert (await capacity.invoke(gate.invoke, call("after"))).value == "after"
