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

import math
import sqlite3
from contextlib import asynccontextmanager, closing

import anyio
import pytest

from dubbo.registry import snapshots
from dubbo.registry.retry import Deferred
from dubbo.registry.snapshots import cached, protected
from dubbo.url import URL
from dubbo.utils import Latest
from dubbo.utils.cache import Snapshot

pytestmark = pytest.mark.anyio


async def test_empty_protection_bounds_a_burst_of_empty_notifications_and_recovers(monkeypatch):
    # The grace is 30 seconds; a shorter one keeps the test within its time bound.
    monkeypatch.setattr(snapshots, "_EMPTY_PROTECTION_GRACE", 0.5)
    center = URL.parse("memory://r?enable-empty-protection=true")
    source = Latest()
    source.publish([])
    async with protected(center, aiter(source)) as incoming:
        assert await anext(incoming) == []
        source.publish(["first"])
        assert await anext(incoming) == ["first"]
        source.publish([])
        await anyio.sleep(0.25)
        source.publish(["second"])
        assert await anext(incoming) == ["second"]
        start = anyio.current_time()
        source.publish([])
        await anyio.sleep(0.3)
        source.publish([])
        assert await anext(incoming) == []
        assert anyio.current_time() == pytest.approx(start + 0.5)
        source.publish(["restored"])
        assert await anext(incoming) == ["restored"]


async def test_explicit_removal_is_not_an_empty_notification():
    center = URL.parse("memory://r?enable-empty-protection=true")
    source = Latest()
    source.publish([URL.parse("tri://provider:50051/service")])
    async with protected(center, aiter(source)) as incoming:
        assert await anext(incoming)
        removed = [URL.parse("empty://registry/service")]
        source.publish(removed)
        with anyio.fail_after(0.1):
            assert await anext(incoming) == removed


async def test_a_snapshot_is_isolated_by_center_lookup_and_credential_and_can_be_disabled(tmp_path):
    path = tmp_path / "registry.db"
    center = URL.parse("memory://a:private-password@r?group=one").update_parameters({"file": str(path)})
    snapshot = Snapshot.from_center(center, "interface", "api.A")
    assert snapshot is not None
    assert Snapshot.from_center(center.update_parameters({"file-cache": "false"}), "interface", "api.A") is None
    await snapshot.write("value")
    assert await snapshot.read() == "value"
    for other, service in [
        (center, "api.B"),
        (center.update_parameters({"group": "two"}), "api.A"),
        (center.replace(password="other"), "api.A"),
    ]:
        assert await Snapshot.from_center(other, "interface", service).read() is None
    assert b"private-password" not in path.read_bytes()


async def test_a_snapshot_is_read_however_old_and_corruption_never_blocks_discovery(tmp_path, monkeypatch):
    path = tmp_path / "registry.db"
    snapshot = Snapshot(path, "providers")
    now = [10.0]
    monkeypatch.setattr("dubbo.utils.cache.time.time", lambda: now[0])
    await snapshot.write("first")
    now[0] += 365 * 86400
    assert await snapshot.read() == "first"
    path.write_bytes(b"not a database")
    assert await snapshot.read() is None
    await snapshot.write("latest")
    assert path.read_bytes() == b"not a database"


async def test_expired_snapshots_of_an_earlier_release_do_not_become_permanent_on_upgrade(tmp_path):
    snapshot = Snapshot(tmp_path / "registry.db", "test")
    with closing(sqlite3.connect(snapshot.path)) as db, db:
        db.execute("CREATE TABLE dubbo_snapshot (key TEXT PRIMARY KEY, value TEXT, saved REAL, expires REAL)")
        db.execute("INSERT INTO dubbo_snapshot VALUES ('test', 'expired', 1, 2)")

    assert await snapshot.read() is None
    await snapshot.write("current")
    assert await snapshot.read() == "current"
    await snapshot.write(None)
    assert await snapshot.read() is None


async def test_the_file_keeps_the_snapshots_saved_last(tmp_path, monkeypatch):
    monkeypatch.setattr("dubbo.utils.cache._MAX_ENTRIES", 2)
    now = [10.0]
    monkeypatch.setattr("dubbo.utils.cache.time.time", lambda: now[0])
    snapshots = [Snapshot(tmp_path / "registry.db", key) for key in ("a", "b", "c")]

    for snapshot in snapshots:
        now[0] += 1
        await snapshot.write(snapshot.key)

    assert [await snapshot.read() for snapshot in snapshots] == [None, "b", "c"]


def _subscription(source: Latest, offline: list[bool]):
    @asynccontextmanager
    async def subscribe():
        if offline[0]:
            raise Deferred("offline")
        yield aiter(source)

    return subscribe


@pytest.fixture
def saved(monkeypatch):
    """What each write of a snapshot saved, in order, received once the write is done."""
    send, receive = anyio.create_memory_object_stream[str | None](math.inf)
    save = Snapshot.write

    async def write(self: Snapshot, value: str | None) -> None:
        await save(self, value)
        send.send_nowait(value)

    monkeypatch.setattr(Snapshot, "write", write)
    with send, receive:
        yield receive


async def test_a_snapshot_serves_a_restart_during_an_outage_until_the_registry_answers(tmp_path, monkeypatch, saved):
    now = [1000.0]
    monkeypatch.setattr("dubbo.utils.cache.time.time", lambda: now[0])
    snapshot = Snapshot(tmp_path / "registry.db", "test")
    provider, moved = URL.parse("tri://localhost:50051/api.Test"), URL.parse("tri://localhost:50052/api.Test")
    source = Latest()
    source.publish([provider])
    offline = [False]
    async with cached(snapshot, _subscription(source, offline)) as values:
        assert await anext(values) == [provider]
        assert await saved.receive() == '["tri://localhost:50051/api.Test"]'

    offline[0] = True
    now[0] += 86400
    async with cached(snapshot, _subscription(source, offline)) as values:
        started = anyio.current_time()
        assert await anext(values) == [provider]
        # The registry answers before the reference first subscribes again, half a second later at the earliest.
        with anyio.move_on_after(0.4) as waiting:
            await anext(values)
        assert waiting.cancelled_caught
        assert anyio.current_time() - started == pytest.approx(0.4)

        source.publish([moved])
        offline[0] = False
        assert await anext(values) == [moved]


@pytest.mark.parametrize("cancel", [False, True], ids=["exit", "cancel-subscription"])
async def test_an_empty_answer_of_the_registry_removes_the_snapshot(tmp_path, saved, cancel):
    snapshot = Snapshot(tmp_path / "registry.db", "test")
    source = Latest()
    source.publish([URL.parse("tri://localhost:50051/api.Test")])

    with anyio.CancelScope() as subscription:
        async with cached(snapshot, _subscription(source, [False])) as values:
            assert await anext(values) != []
            assert await saved.receive() == '["tri://localhost:50051/api.Test"]'
            source.publish([])
            assert await anext(values) == []
            # Close immediately, without giving a background writer another turn.
            if cancel:
                subscription.cancel()

    assert await snapshot.read() is None
    async with cached(snapshot, _subscription(source, [True])) as restarted:
        assert await anext(restarted) == []


async def test_a_notification_reaches_the_reference_before_the_file_is_written(tmp_path, monkeypatch):
    snapshot = Snapshot(tmp_path / "registry.db", "test")
    writing, release = anyio.Event(), anyio.Event()
    written: list[str | None] = []

    async def write(self: Snapshot, value: str | None) -> None:
        writing.set()
        await release.wait()
        written.append(value)

    monkeypatch.setattr(Snapshot, "write", write)
    providers = [[URL.parse(f"tri://localhost:{port}/api.Test")] for port in (1, 2, 3)]
    source = Latest()
    source.publish(providers[0])

    async with cached(snapshot, _subscription(source, [False])) as values:
        assert await anext(values) == providers[0]
        await writing.wait()
        source.publish(providers[1])
        assert await anext(values) == providers[1]
        source.publish(providers[2])
        assert await anext(values) == providers[2]
        release.set()

    assert written == ['["tri://localhost:1/api.Test"]', '["tri://localhost:3/api.Test"]']


async def test_a_blocked_writer_cannot_hold_a_closing_subscription_open(tmp_path, monkeypatch):
    async def write(self, value):
        await anyio.sleep_forever()

    monkeypatch.setattr(Snapshot, "write", write)
    source = Latest()
    source.publish([])
    async with cached(Snapshot(tmp_path / "registry.db", "test"), _subscription(source, [False])) as values:
        assert await anext(values) == []
        started = anyio.current_time()

    assert anyio.current_time() == pytest.approx(started + snapshots._FLUSH_TIMEOUT)


async def test_sensitive_provider_urls_do_not_reach_the_file(tmp_path, saved):
    path = tmp_path / "registry.db"
    snapshot = Snapshot(path, "test")
    providers = [URL.parse("tri://h:1/S?token=secret"), URL.parse("tri://user:private@h:2/S")]

    @asynccontextmanager
    async def subscribe():
        source = Latest()
        source.publish(providers)
        yield aiter(source)

    async with cached(snapshot, subscribe) as values:
        assert await anext(values) == providers
        assert await saved.receive() is None
    assert await snapshot.read() is None
    assert b"secret" not in path.read_bytes()
    assert b"private" not in path.read_bytes()
