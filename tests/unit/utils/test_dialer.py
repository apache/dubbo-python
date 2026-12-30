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

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress

import anyio
import pytest

import dubbo.utils.dialer as dialer_module
from dubbo.utils.dialer import DialedResource, Dialer

pytestmark = pytest.mark.anyio


class _Peer:
    """A peer whose attempts wait for ``answer`` and then succeed or fail as ``refuse`` says."""

    def __init__(self) -> None:
        self.attempts = 0
        self.refuse = False
        self.answer = anyio.Event()
        self.answer.set()

    async def connect(self) -> int:
        self.attempts += 1
        await self.answer.wait()
        if self.refuse:
            raise ConnectionRefusedError(f"refused {self.attempts}")
        return self.attempts


async def _until(condition) -> None:
    with anyio.fail_after(5):
        while not condition():
            await anyio.sleep(0.001)


async def test_lazy_connection_and_no_background_reconnection_still_allow_demand() -> None:
    peer = _Peer()
    dialer = Dialer.from_parameters(peer.connect, {"lazy": "true", "reconnect": "false"})
    dialer.start()
    await anyio.sleep(1)
    assert dialer.lazy
    assert not dialer.connected
    assert peer.attempts == 0
    assert await dialer.connect() == 1
    assert not dialer.lazy
    assert dialer.connected
    dialer.lost()
    await anyio.sleep(1)
    assert peer.attempts == 1
    assert await dialer.connect() == 2
    await dialer.aclose()


@pytest.mark.parametrize("settings", [{"reconnect.interval": "500"}, {"reconnect": "500"}])
async def test_a_fixed_interval_replaces_the_retry_backoff(settings) -> None:
    peer = _Peer()
    dialer = Dialer.from_parameters(peer.connect, settings)
    assert await dialer.connect() == 1
    dialer.lost()
    await anyio.sleep(0.49)
    assert peer.attempts == 1
    await anyio.sleep(0.02)
    assert peer.attempts == 2
    await dialer.aclose()


async def test_waiters_share_one_attempt_that_outlives_those_that_stop_waiting() -> None:
    peer = _Peer()
    peer.answer = anyio.Event()
    dialer = Dialer(peer.connect)
    results = []

    async def wait() -> None:
        results.append(await dialer.connect())

    with anyio.move_on_after(0.01):
        await dialer.connect()
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(wait)
        task_group.start_soon(wait)
        await anyio.wait_all_tasks_blocked()
        peer.answer.set()

    assert (peer.attempts, results) == (1, [1, 1])
    assert dialer.connected
    await dialer.aclose()


async def test_each_waiter_raises_its_own_copy_of_the_failure() -> None:
    peer = _Peer()
    peer.answer = anyio.Event()
    peer.refuse = True
    dialer = Dialer(peer.connect)
    raised = []

    async def wait() -> None:
        try:
            await dialer.connect()
        except ConnectionRefusedError as error:
            raised.append(error)

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(wait)
        task_group.start_soon(wait)
        await anyio.wait_all_tasks_blocked()
        peer.answer.set()

    first, second = raised
    assert first is not second
    assert str(first) == str(second) == "refused 1"
    await dialer.aclose()


async def test_a_dialer_is_connected_from_a_success_until_a_failure(monkeypatch) -> None:
    monkeypatch.setattr(dialer_module, "backoff", lambda: iter([0.01] * 10))
    peer = _Peer()
    peer.refuse = True
    dialer = Dialer(peer.connect)
    assert not dialer.connected

    dialer.start()
    # Connects again in the background after each backoff.
    await _until(lambda: peer.attempts >= 3)
    assert not dialer.connected

    peer.refuse = False
    await _until(lambda: dialer.connected)
    await dialer.aclose()
    assert not dialer.connected


async def test_a_lost_connection_is_not_connected_until_the_attempt_after_the_backoff_succeeds(monkeypatch) -> None:
    monkeypatch.setattr(dialer_module, "backoff", lambda: iter([0.05] * 10))
    peer = _Peer()
    dialer = Dialer(peer.connect)
    assert await dialer.connect() == 1
    assert dialer.connected

    dialer.lost()

    assert not dialer.connected
    assert peer.attempts == 1
    await _until(lambda: dialer.connected)
    assert peer.attempts == 2
    await dialer.aclose()


async def test_a_loss_reported_while_an_attempt_runs_is_left_to_that_attempt() -> None:
    peer = _Peer()
    peer.answer = anyio.Event()
    dialer = Dialer(peer.connect)
    dialer.start()
    await anyio.wait_all_tasks_blocked()

    dialer.lost()

    assert not dialer.connected
    peer.answer.set()
    assert await dialer.connect() == 1
    assert (peer.attempts, dialer.connected) == (1, True)
    await dialer.aclose()


async def test_a_second_loss_before_the_retry_leaves_one_attempt_after_the_later_backoff(monkeypatch) -> None:
    monkeypatch.setattr(dialer_module, "backoff", lambda: iter([0.1, 0.1, 0.1]))
    peer = _Peer()
    dialer = Dialer(peer.connect)
    assert await dialer.connect() == 1

    dialer.lost()
    await anyio.sleep(0.05)
    dialer.lost()
    started = anyio.current_time()
    await _until(lambda: peer.attempts == 2)

    assert anyio.current_time() - started == pytest.approx(0.1, abs=0.01)
    await anyio.sleep(0.3)
    assert peer.attempts == 2
    await dialer.aclose()


async def test_closing_cancels_the_attempt_and_the_retry_and_connects_no_more(monkeypatch) -> None:
    monkeypatch.setattr(dialer_module, "backoff", lambda: iter([0.01] * 10))
    peer = _Peer()
    peer.answer = anyio.Event()
    dialer = Dialer(peer.connect)
    dialer.start()
    await anyio.wait_all_tasks_blocked()

    await dialer.aclose()
    dialer.start()
    dialer.lost()
    await anyio.sleep(0.05)

    assert peer.attempts == 1
    assert await dialer.connect() is None


async def test_a_failure_that_cannot_be_copied_reaches_the_waiter_as_it_is() -> None:
    class _Keyword(Exception):
        def __init__(self, message: str, *, code: int) -> None:
            super().__init__(message)
            self.code = code

    async def connect() -> int:
        raise _Keyword("refused", code=3)

    dialer = Dialer(connect)

    with pytest.raises(_Keyword, match="refused"):
        await dialer.connect()
    await dialer.aclose()


async def test_a_closed_dialer_leaves_no_attempt_or_retry_whenever_the_use_before_it_is_cancelled(
    cancel_at_every_step,
) -> None:
    attempts: list[int] = []
    running: list[int] = []
    dialers: list[Dialer[int]] = []

    async def connect() -> int:
        attempts.append(len(attempts) + 1)
        running.append(1)
        try:
            await anyio.sleep(0.5)
            if len(attempts) == 1:
                raise ConnectionRefusedError("refused")
            return len(attempts)
        finally:
            running.pop()

    async def run() -> None:
        attempts.clear()
        dialer = Dialer(connect)

        async def wait() -> None:
            with suppress(ConnectionRefusedError):
                await dialer.connect()

        dialers[:] = [dialer]
        try:
            async with anyio.create_task_group() as waiters:
                # A waiter that leaves while the attempt runs, and one that stays to see it fail.
                waiters.start_soon(wait)
                with anyio.move_on_after(0.1):
                    await dialer.connect()
            # The connection is lost while a backoff runs.
            assert await dialer.connect() == 2
            dialer.lost()
            await anyio.sleep(0.2)
        finally:
            await dialer.aclose()

    async def check(completed: bool) -> None:
        [dialer] = dialers
        made = len(attempts)

        assert not running
        assert not dialer.connected
        # Nothing starts again, whatever the backoff.
        await anyio.sleep(5)
        assert len(attempts) == made
        assert await dialer.connect() is None

    await cancel_at_every_step(run, check)


async def test_with_fail_fast_a_connect_while_the_retry_waits_raises_the_last_failure_without_an_attempt() -> None:
    peer = _Peer()
    peer.refuse = True
    dialer = Dialer(peer.connect, interval=0.5, fail_fast=True)
    with pytest.raises(ConnectionRefusedError, match="refused 1"):
        await dialer.connect()

    with pytest.raises(ConnectionRefusedError, match="refused 1"):
        await dialer.connect()
    assert peer.attempts == 1

    peer.refuse = False
    await anyio.sleep(0.5)
    await anyio.wait_all_tasks_blocked()
    assert (peer.attempts, dialer.connected) == (2, True)
    await dialer.aclose()


class _Opened:
    """What `_Opener` opens: the number of its attempt, and whether it is still open."""

    def __init__(self, attempt: int) -> None:
        self.attempt = attempt
        self.open = True


class _Opener:
    """Opens a resource in a second, refusing the attempts whose number is in ``refused``, and starts a task group as it does."""

    def __init__(self, refused: set[int]) -> None:
        self.refused = refused
        self.opened: list[_Opened] = []
        self.attempts = 0

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[_Opened]:
        self.attempts += 1
        await anyio.sleep(1)
        if self.attempts in self.refused:
            raise ConnectionRefusedError(f"refused {self.attempts}")
        # A task group must be exited in the task that entered it.
        async with anyio.create_task_group():
            opened = _Opened(self.attempts)
            self.opened.append(opened)
            try:
                yield opened
            finally:
                opened.open = False


async def test_a_dialed_resource_is_shared_and_after_a_failure_fails_at_once_until_the_attempt_5_seconds_later() -> (
    None
):
    opener = _Opener(refused={1})
    failed: list[tuple[float, str]] = []

    async def get() -> None:
        try:
            await resource.opened()
        except ConnectionRefusedError as error:
            failed.append((anyio.current_time(), str(error)))

    async with DialedResource(opener.open) as resource:
        async with anyio.create_task_group() as callers:
            callers.start_soon(get)
            callers.start_soon(get)
        await get()
        # Within the attempt that starts at 6.
        await anyio.sleep(5.5)
        opened = await resource.opened()
        got_at = anyio.current_time()
        assert await resource.opened() is opened

    assert failed == [(1, "refused 1")] * 3
    assert (got_at, opener.attempts, opened.attempt, opened.open) == (7, 2, 2, False)


async def test_closing_a_dialed_resource_cancels_the_attempt_under_way_and_leaves_nothing_open() -> None:
    opener = _Opener(refused=set())

    async with DialedResource(opener.open):
        await anyio.sleep(0.5)

    await anyio.sleep(1)
    assert (opener.attempts, opener.opened) == (1, [])
