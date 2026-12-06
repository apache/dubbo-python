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
import threading
from contextlib import aclosing

import anyio
import pytest

from dubbo import RemoteError, Result
from dubbo.cluster import StaticDirectory, create_cluster, failback
from dubbo.cluster.failback import FailbackCluster
from dubbo.url import URL

pytestmark = pytest.mark.anyio


@pytest.fixture
def retry_timer(monkeypatch):
    monkeypatch.setattr(failback, "_RETRY_INTERVAL", 0)


async def test_failback_returns_nothing_and_retries_until_the_first_success(
    retry_timer, provider, unavailable, open_cluster, call, caplog
):
    remote = provider("a", unavailable, unavailable, Result(value="ok"), unavailable)

    async with open_cluster("failback", remote) as cluster:
        assert await cluster.invoke(call) == Result()
        await anyio.wait_all_tasks_blocked()

    assert remote.calls == 3
    assert [(record.name, record.levelno, record.exc_info[1]) for record in caplog.records] == [
        ("dubbo.cluster.failback", logging.WARNING, unavailable.error)
    ]


async def test_failback_retries_on_a_different_candidate_than_the_last(
    retry_timer, provider, unavailable, open_cluster, call
):
    down, up = provider("a", unavailable), provider("b", Result(value="ok"))

    async with open_cluster("failback", down, up) as cluster:
        result = await cluster.invoke(call)
        await anyio.wait_all_tasks_blocked()

    assert (result, down.calls, up.calls) == (Result(), 1, 1)


@pytest.mark.parametrize(
    ("query", "calls", "levels"),
    [
        ("", 4, [logging.WARNING, logging.ERROR]),
        ("retries=1", 2, [logging.WARNING, logging.ERROR]),
        ("retries=0", 1, [logging.WARNING]),
    ],
    ids=["default", "one-retry", "no-retry"],
)
async def test_failback_drops_a_call_after_its_retry_budget(
    retry_timer, query, calls, levels, provider, unavailable, open_cluster, call, caplog
):
    remote = provider("a", unavailable)

    async with open_cluster("failback", remote, query=query) as cluster:
        assert await cluster.invoke(call) == Result()
        await anyio.wait_all_tasks_blocked()

    assert remote.calls == calls
    assert [record.levelno for record in caplog.records] == levels


@pytest.mark.parametrize("streaming", [False, True], ids=["remote-exception", "failed-stream-opening"])
async def test_failback_does_not_retry_a_method_exception_or_stream_opening(
    streaming, provider, unavailable, open_cluster, call, streaming_call
):
    failed = unavailable if streaming else Result(error=RemoteError("java.lang.IllegalStateException", "bad"))
    remote = provider("a", failed)

    async with open_cluster("failback", remote) as cluster:
        result = await cluster.invoke(streaming_call if streaming else call)
        await anyio.wait_all_tasks_blocked()

    assert (result, remote.calls) == (failed, 1)


async def test_failback_drops_overflow_and_cancels_queued_retries_when_closed(
    provider, unavailable, open_cluster, call, caplog
):
    remote = provider("a", unavailable)

    async with open_cluster("failback", remote, query="failbacktasks=1") as cluster:
        assert await cluster.invoke(call) == Result()
        assert await cluster.invoke(call) == Result()

    assert (remote.calls, remote.closed) == (2, True)
    assert [(record.name, record.levelno) for record in caplog.records] == [
        ("dubbo.cluster.failback", logging.WARNING),
        ("dubbo.cluster.failback", logging.ERROR),
    ]


@pytest.mark.parametrize("query", ["retries=-1", "failbacktasks=0"], ids=["negative-retries", "no-queue-capacity"])
async def test_failback_refuses_invalid_retry_settings(query, open_cluster):
    with pytest.raises(ValueError, match="retries must not be negative and failbacktasks must be positive"):
        async with open_cluster("failback", query=query):
            pass


async def test_failback_makes_the_call_again_with_the_arguments_it_was_given(
    retry_timer, provider, unavailable, open_cluster, invocation
) -> None:
    remote = provider("a", unavailable, Result(value="ok"))
    seen: list[tuple] = []
    invoke = remote.invoke

    async def record(call):
        seen.append((list(call.arguments[0]), dict(call.attachments)))
        return await invoke(call)

    remote.invoke = record
    message = ["first"]
    call = invocation(arguments=(message,), trace="1")

    async with open_cluster("failback", remote) as cluster:
        assert await cluster.invoke(call) == Result()
        # The caller reuses its objects once the call returned.
        message[0] = "next"
        call.attachments["trace"] = "2"
        await anyio.wait_all_tasks_blocked()

    assert seen == [(["first"], {"trace": "1"}), (["first"], {"trace": "1"})]


async def test_failback_drops_a_call_whose_arguments_it_cannot_keep_without_making_it_again(
    retry_timer, provider, unavailable, open_cluster, invocation, caplog
) -> None:
    remote = provider("a", unavailable, Result(value="ok"))

    async with open_cluster("failback", remote) as cluster:
        # A lock cannot be copied.
        result = await cluster.invoke(invocation(arguments=(threading.Lock(),)))
        await anyio.wait_all_tasks_blocked()

    assert (result, remote.calls) == (Result(), 1)
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (logging.ERROR, "A call of test.Greeter.greet failed, and its arguments cannot be kept; it is dropped")
    ]


async def test_failback_gives_the_room_of_a_call_made_again_that_raises_to_the_next_failed_call(
    retry_timer, provider, unavailable, open_cluster, call, caplog
) -> None:
    remote = provider("a", unavailable)
    invoke = remote.invoke

    async def raising_retry(invocation):
        # The second call of the provider is the first one made again.
        if remote.calls == 1:
            remote.calls += 1
            raise RuntimeError("broken")
        return await invoke(invocation)

    remote.invoke = raising_retry

    async with open_cluster("failback", remote, query="failbacktasks=1&retries=1") as cluster:
        assert await cluster.invoke(call) == Result()
        await anyio.wait_all_tasks_blocked()
        assert await cluster.invoke(call) == Result()
        await anyio.wait_all_tasks_blocked()

    # The second failed call was made again, not dropped for lack of room.
    assert [record.getMessage() for record in caplog.records] == [
        "A call of test.Greeter.greet failed; it returns None and is made again in the background",
        "A call of test.Greeter.greet failed to be made again; it is dropped",
        "A call of test.Greeter.greet failed; it returns None and is made again in the background",
        "A call of test.Greeter.greet failed 1 more times; it is dropped",
    ]


async def test_failback_spends_its_retries_while_no_provider_is_there_to_call(
    retry_timer, provider, unavailable, call, caplog
) -> None:
    remote = provider("a", unavailable, Result(value="ok"))

    class Directory(StaticDirectory):
        gone = False

        def candidates(self, invocation):
            return () if self.gone else super().candidates(invocation)

    directory = Directory([remote])
    url = URL.parse("consumer://127.0.0.1/test.Greeter?cluster=failback&retries=2")

    async with aclosing(await create_cluster(url, directory)) as cluster:
        assert await cluster.invoke(call) == Result()
        # The providers are gone before the first retry.
        directory.gone = True
        await anyio.wait_all_tasks_blocked()

    assert remote.calls == 1
    assert caplog.records[-1].getMessage() == "A call of test.Greeter.greet failed 2 more times; it is dropped"


async def test_a_failback_cluster_that_was_not_entered_refuses_a_failed_call_instead_of_dropping_its_retry(
    provider, unavailable, call
) -> None:
    cluster = FailbackCluster(
        URL.parse("consumer://127.0.0.1/test.Greeter?cluster=failback"), StaticDirectory([provider("a", unavailable)])
    )

    with pytest.raises(RuntimeError, match="not open"):
        await cluster.invoke(call)
