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

from dubbo import Result, RpcError, Status, StreamWrapper
from dubbo.filter import chain_filters
from dubbo.filter.activecount import active_counts
from dubbo.filter.actives import ActivesFilter

pytestmark = pytest.mark.anyio


async def test_actives_queues_calls_per_method_until_a_slot_is_released(gate, call, url):
    invoker = chain_filters(gate, [ActivesFilter(url.update_parameters({"actives": "1", "timeout": "60000"}))])
    results: list[Result] = []

    async def invoke() -> None:
        results.append(await invoker.invoke(call("wait")))

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(invoke)
            tasks.start_soon(invoke)
            await anyio.wait_all_tasks_blocked()
            assert (results, gate.entered) == ([], ["wait"])
            assert (await invoker.invoke(call("other"))).value == "other"
            gate.opened.set()

    assert [result.value for result in results] == ["wait", "wait"]
    assert gate.entered == ["wait", "other", "wait"]


async def test_actives_returns_unavailable_when_the_method_queue_timeout_expires(gate, call, url):
    invoker = chain_filters(
        gate, [ActivesFilter(url.update_parameters({"actives": "1", "timeout": "60000", "wait_briefly.timeout": "50"}))]
    )

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(invoker.invoke, call("wait_briefly"))
            await anyio.wait_all_tasks_blocked()
            refused = await invoker.invoke(call("wait_briefly"))
            gate.opened.set()

    assert isinstance(refused.error, RpcError)
    assert (refused.error.status, refused.error.message, gate.entered) == (
        Status.UNAVAILABLE,
        "com.example.UserService.wait_briefly makes 1 calls at once to 127.0.0.1:50051, and none ended within 0.05 seconds",
        ["wait_briefly"],
    )


async def test_actives_made_again_holds_calls_beyond_those_under_way_through_the_one_before(gate, call, url):
    limited = url.update_parameters({"actives": "1", "timeout": "50"})
    before = chain_filters(gate, [ActivesFilter(limited)])
    again = chain_filters(gate, [ActivesFilter(limited)])
    counts = active_counts(url)

    with anyio.fail_after(5):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(before.invoke, call("wait"))
            await anyio.wait_all_tasks_blocked()
            under_way = counts.get(url, "wait")
            held = await again.invoke(call("wait"))
            gate.opened.set()

    assert under_way == 1
    assert isinstance(held.error, RpcError)
    assert (held.error.status, gate.entered, counts.get(url, "wait")) == (Status.UNAVAILABLE, ["wait"], 0)


async def test_actives_gives_a_call_one_timeout_for_waiting_and_running(url, call):
    class Slow:
        url = None
        available = True

        async def invoke(self, invocation):
            # The time left reaches the protocol as the deadline of the call.
            budgets.append(anyio.current_effective_deadline() - anyio.current_time())
            await anyio.sleep(0.18)
            return Result(value="done")

        async def aclose(self):
            pass

    budgets: list[float] = []
    invoker = chain_filters(Slow(), [ActivesFilter(url.update_parameters({"actives": "1", "timeout": "250"}))])
    results: list[Result] = []

    async def invoke() -> None:
        results.append(await invoker.invoke(call("slow")))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(invoke)
        await anyio.wait_all_tasks_blocked()
        tasks.start_soon(invoke)

    first, second = results
    assert first.value == "done"
    assert isinstance(second.error, RpcError)
    assert second.error.status is Status.DEADLINE_EXCEEDED
    assert budgets[0] == pytest.approx(0.25)
    assert budgets[1] == pytest.approx(0.07, abs=0.01)


class _Opening:
    """Opens each call after ``delay`` seconds and records the calls under way meanwhile."""

    url = None
    available = True

    def __init__(self, counts, url, delay: float) -> None:
        self.delay, self.under_way, self.at_once, self._counts, self._url = delay, 0, [], counts, url

    async def invoke(self, invocation):
        self.under_way += 1
        self.at_once.append((self.under_way, self._counts.get(self._url, invocation.method)))
        try:
            await anyio.sleep(self.delay)
        finally:
            self.under_way -= 1
        return Result(value=invocation.method)

    async def aclose(self):
        pass


async def test_actives_lets_each_held_call_in_as_the_calls_ahead_of_it_end(url, call):
    counts = active_counts(url)
    opening = _Opening(counts, url, 0.1)
    invoker = chain_filters(opening, [ActivesFilter(url.update_parameters({"actives": "1", "timeout": "60000"}))])
    results: list[Result] = []

    async def invoke() -> None:
        results.append(await invoker.invoke(call("slow")))

    async with anyio.create_task_group() as tasks:
        for _ in range(3):
            tasks.start_soon(invoke)

    assert [result.value for result in results] == ["slow"] * 3
    assert opening.at_once == [(1, 1)] * 3


async def test_actives_gives_the_opening_of_a_streaming_call_no_timeout(url, streaming_call):
    counts = active_counts(url)
    opening = _Opening(counts, url, 0.2)
    invoker = chain_filters(opening, [ActivesFilter(url.update_parameters({"actives": "1", "timeout": "50"}))])

    result = await invoker.invoke(streaming_call())

    assert (result.error, opening.at_once) == (None, [(1, 1)])


@pytest.mark.parametrize("actives", ["0", "1"], ids=["no-limit", "limit"])
async def test_open_streams_count_as_under_way_but_take_no_room_of_actives(
    actives, ending, stream, streaming_call, url
):
    filter_ = ActivesFilter(url.update_parameters({"actives": actives, "timeout": "50"}))
    counts = active_counts(url)

    async def open_() -> StreamWrapper:
        result = await filter_.invoke(ending(Result(value=stream())).invoke, streaming_call())
        assert result.error is None
        return result.value

    async with await open_(), await open_():
        assert counts.get(url, "watch") == 2

    assert counts.get(url, "watch") == 0


async def test_actives_fails_a_streaming_call_held_beyond_its_timeout_as_unavailable(url, streaming_call):
    counts = active_counts(url)
    opening = _Opening(counts, url, 1)
    invoker = chain_filters(opening, [ActivesFilter(url.update_parameters({"actives": "1", "watch.timeout": "50"}))])
    results: list[Result] = []

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(invoker.invoke, streaming_call())
        await anyio.wait_all_tasks_blocked()
        results.append(await invoker.invoke(streaming_call()))

    [held] = results
    assert isinstance(held.error, RpcError)
    assert (held.error.status, opening.at_once) == (Status.UNAVAILABLE, [(1, 1)])
