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

from contextlib import asynccontextmanager

import anyio
import pytest

from dubbo.registry.retry import Deferred
from dubbo.registry.snapshots import cached, protected
from dubbo.url import URL
from dubbo.utils import Latest
from dubbo.utils.cache import Snapshot

pytestmark = pytest.mark.anyio


async def test_empty_protection_bounds_a_burst_of_empty_notifications_and_recovers():
    center = URL.parse("memory://r?enable-empty-protection=true&empty-protection-timeout=500")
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
    snapshot = Snapshot.for_center(center, "interface", "api.A")
    assert snapshot is not None
    assert Snapshot.for_center(center.update_parameters({"file-cache": "false"}), "interface", "api.A") is None
    await snapshot.write("value")
    assert (await snapshot.read())[0] == "value"
    for other, service in [
        (center, "api.B"),
        (center.update_parameters({"group": "two"}), "api.A"),
        (center.replace(password="other"), "api.A"),
    ]:
        assert await Snapshot.for_center(other, "interface", service).read() is None
    assert b"private-password" not in path.read_bytes()


async def test_snapshot_expiry_and_corruption_never_block_discovery(tmp_path, monkeypatch):
    path = tmp_path / "registry.db"
    snapshot = Snapshot(path, "providers", 30)
    now = [10]
    monkeypatch.setattr("dubbo.utils.cache.time.time", lambda: now[0])
    await snapshot.write("first")
    now[0] += 29
    assert await snapshot.read() == ("first", 1)
    now[0] += 1
    assert await snapshot.read() is None
    path.write_bytes(b"not a database")
    assert await snapshot.read() is None
    await snapshot.write("latest")
    assert path.read_bytes() == b"not a database"


async def test_cached_addresses_expire_during_initial_outage_and_are_cleared_on_authoritative_empty(tmp_path):
    path = tmp_path / "registry.db"
    snapshot = Snapshot(path, "test", 0.5)
    provider = URL.parse("tri://localhost:50051/api.Test")
    source = Latest()
    source.publish([provider])
    offline = False

    @asynccontextmanager
    async def subscribe():
        if offline:
            raise Deferred("offline")
        yield aiter(source)

    async with cached(snapshot, subscribe) as values:
        assert await anext(values) == [provider]

    offline = True
    async with cached(snapshot, subscribe) as values:
        assert await anext(values) == [provider]
        with anyio.fail_after(1):
            assert await anext(values) == []
        offline = False
        assert await anext(values) == [provider]
        source.publish([])
        assert await anext(values) == []
    assert await snapshot.read() is None


async def test_sensitive_provider_urls_do_not_reach_the_file(tmp_path):
    path = tmp_path / "registry.db"
    snapshot = Snapshot(path, "test", 30)
    providers = [URL.parse("tri://h:1/S?token=secret"), URL.parse("tri://user:private@h:2/S")]

    @asynccontextmanager
    async def subscribe():
        source = Latest()
        source.publish(providers)
        yield aiter(source)

    async with cached(snapshot, subscribe) as values:
        assert await anext(values) == providers
    assert await snapshot.read() is None
    assert b"secret" not in path.read_bytes()
    assert b"private" not in path.read_bytes()
