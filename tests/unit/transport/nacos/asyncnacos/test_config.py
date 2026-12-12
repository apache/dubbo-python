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

import hashlib
import logging
from contextlib import asynccontextmanager

import anyio
import asyncnacos
import msgspec
import pytest
from asyncnacos.config import ConfigItem, ConfigKey

from dubbo.transport.nacos import NacosError
from dubbo.transport.nacos.asyncnacos import AsyncnacosConfigClient, config
from dubbo.url import URL

pytestmark = pytest.mark.anyio


class _Configs:
    """A configuration client of asyncnacos holding one content for every name it accepts, as asyncnacos checks them."""

    def __init__(self):
        self.exits = 0
        self.content = None
        self.read = []
        self.published = []
        self.watched = []
        # What the next read, watch or connection fails with, and what every write fails with.
        self.failure = None
        self.write_failure = None
        # Writes by others that land between a read and the write after it.
        self.conflicts = 0
        # Writes that get no answer, and whether they land.
        self.unanswered = 0
        self.unanswered_land = False

    async def get(self, data_id, *, group):
        _check(data_id, group)
        self._fail()
        self.read.append((data_id, group))
        return self._item(data_id, group)

    async def publish(self, data_id, content, *, group, cas_md5):
        self.published.append((data_id, group, content, cas_md5))
        if self.conflicts:
            self.conflicts -= 1
            self.content += "+"
            raise asyncnacos.ConflictError(f"{data_id} of group {group} has changed")
        if self.write_failure is not None:
            raise self.write_failure
        if self.unanswered:
            self.unanswered -= 1
            if self.unanswered_land:
                self.content = content
            raise asyncnacos.UnansweredError("the connection was lost")
        self.content = content

    def watch(self, data_id, *, group):
        _check(data_id, group)

        async def items():
            yield self._item(data_id, group)
            await anyio.sleep_forever()

        @asynccontextmanager
        async def watching():
            self._fail()
            self.watched.append((data_id, group))
            try:
                yield items()
            finally:
                self.watched.remove((data_id, group))

        return watching()

    async def __aenter__(self):
        self._fail()
        return self

    async def __aexit__(self, *exc_info):
        self.exits += 1

    def _item(self, data_id, group):
        if self.content is None:
            return None

        return ConfigItem(data_id=data_id, group=group, content=self.content, md5=_md5(self.content))

    def _fail(self):
        failure, self.failure = self.failure, None
        if failure is not None:
            raise failure


def _check(data_id, group):
    msgspec.convert({"data_id": data_id, "group": group}, ConfigKey)


def _md5(content):
    return hashlib.md5(content.encode()).hexdigest()


@pytest.fixture
def store(monkeypatch):
    fake = _Configs()
    monkeypatch.setattr(config, "ConfigClient", lambda **args: fake)
    return fake


async def test_asyncnacos_reads_writes_and_watches_under_names_with_dollar_signs_and_slashes_replaced(store):
    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        await client.update("a/b$c", "d/e$f", lambda content: "x")
        read = await client.get("a/b$c", "d/e$f")
        async with client.watch("a/b$c", "d/e$f") as contents:
            watched = list(store.watched)
            first = await anext(contents)

    assert (read, first) == ("x", "x")
    assert [name[:2] for name in (*store.read, *store.published, *watched)] == [("a-b___c", "d-e___f")] * 4
    assert store.watched == []


@pytest.mark.parametrize(("current", "md5"), [(None, "0"), ("a", _md5("a"))], ids=["missing", "stored"])
async def test_asyncnacos_writes_a_configuration_if_it_is_still_what_was_read(store, current, md5):
    store.content = current

    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        await client.update("d", "g", lambda content: (content or "") + "b")

    assert store.published == [("d", "g", (current or "") + "b", md5)]


async def test_asyncnacos_reads_and_watches_a_configuration_that_does_not_exist_as_none(store):
    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        read = await client.get("d", "g")
        async with client.watch("d", "g") as contents:
            first = await anext(contents)

    assert (read, first) == (None, None)


async def test_asyncnacos_does_not_write_content_that_an_update_leaves_as_it_was(store):
    store.content = "a"

    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        await client.update("d", "g", lambda content: content or "")

    assert store.published == []


async def test_asyncnacos_writes_an_update_that_a_conflict_delayed_on_the_content_it_found_last(store):
    store.content = "a"
    store.conflicts = 3

    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        await client.update("d", "g", lambda content: f"{content}!")

    assert store.content == "a+++!"
    assert store.published[-1] == ("d", "g", "a+++!", _md5("a+++"))


async def test_asyncnacos_tries_a_conflicting_update_again_for_ten_seconds_then_fails(store):
    store.content = "a"
    store.conflicts = 1000

    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        started = anyio.current_time()
        with pytest.raises(NacosError, match="cannot write d: it kept changing"):
            await client.update("d", "g", lambda content: f"{content}!")
        elapsed = anyio.current_time() - started

    # Waits double from 0.2 s to 1 s, a random half of each spent; none passes the ten seconds.
    assert 9 <= elapsed <= 10


@pytest.mark.parametrize(
    "failure",
    [asyncnacos.AuthError("no right"), ValueError("blank content")],
    ids=["forbidden", "refused-before-sending"],
)
async def test_asyncnacos_fails_an_update_that_fails_for_another_reason_than_a_conflict_at_once(store, failure):
    store.write_failure = failure

    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        with pytest.raises(NacosError, match=f"cannot write d: {failure}") as raised:
            await client.update("d", "g", lambda content: "x")

    assert (store.published, raised.value.__cause__) == ([("d", "g", "x", "0")], failure)


@pytest.mark.parametrize(("landed", "writes"), [(True, 1), (False, 2)], ids=["landed", "lost"])
async def test_asyncnacos_reads_again_after_a_write_that_got_no_answer_and_writes_only_what_did_not_land(
    store, landed, writes
):
    store.content = "a"
    store.unanswered = 1
    store.unanswered_land = landed

    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        await client.update("d", "g", lambda content: content if content.endswith("!") else f"{content}!")

    assert (store.content, len(store.published)) == ("a!", writes)


@pytest.mark.parametrize(
    "operation",
    [
        lambda client: client.get("d", "g"),
        lambda client: client.update("d", "g", lambda content: "x"),
        lambda client: client.watch("d", "g").__aenter__(),
    ],
    ids=["get", "update", "watch"],
)
async def test_asyncnacos_fails_an_operation_the_server_fails_with_nacos_error_that_keeps_the_cause(store, operation):
    failure = asyncnacos.UnavailableError("the server is away")

    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        store.failure = failure
        with pytest.raises(NacosError, match="the server is away") as raised:
            await operation(client)

    assert raised.value.__cause__ is failure
    assert (store.published, store.watched) == ([], [])


async def test_asyncnacos_neither_reads_nor_watches_a_name_asyncnacos_refuses_and_warns_of_it_once(store, caplog):
    store.content = "rule"

    with caplog.at_level(logging.WARNING, logger="dubbo.transport.nacos.asyncnacos.config"):
        async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
            async with client.watch("Echo:*:blue.condition-router", "dubbo") as contents:
                first = await anext(contents)
            async with client.watch("Echo::blue.condition-router", "dubbo") as contents:
                valid = await anext(contents)
            async with client.watch("Echo:*:blue.condition-router", "dubbo") as contents:
                again = await anext(contents)
            read = await client.get("Echo:*:blue.condition-router", "dubbo")

    assert (first, valid, again, read) == (None, "rule", None, None)
    assert store.read == []
    warnings = [record for record in caplog.records if "Echo:*:blue.condition-router" in record.getMessage()]
    assert len(warnings) == 1


async def test_asyncnacos_fails_an_update_of_a_name_asyncnacos_refuses(store):
    async with AsyncnacosConfigClient(URL.parse("nacos://n")) as client:
        with pytest.raises(NacosError, match=r"cannot read Echo:\*:blue") as raised:
            await client.update("Echo:*:blue", "dubbo", lambda content: "x")

    assert isinstance(raised.value.__cause__, ValueError)
    assert store.published == []


async def test_asyncnacos_that_cannot_connect_fails_with_nacos_error_and_stays_closed(store):
    store.failure = asyncnacos.UnavailableError("No config server was ready within 3.0 s")
    client = AsyncnacosConfigClient(URL.parse("nacos://n:8848"))

    with pytest.raises(NacosError, match=r"cannot connect to Nacos at n:8848: No config server was ready"):
        await client.__aenter__()
    await client.aclose()

    assert store.exits == 0
    with pytest.raises(RuntimeError, match="the Nacos configuration client is not connected"):
        await client.get("d", "g")
    with pytest.raises(RuntimeError, match="the Nacos configuration client is not connected"):
        await client.update("d", "g", lambda content: "x")
    with pytest.raises(RuntimeError, match="the Nacos configuration client is not connected"):
        async with client.watch("d", "g"):
            pass


async def test_asyncnacos_that_is_closed_twice_disconnects_once(store):
    client = await AsyncnacosConfigClient(URL.parse("nacos://n")).__aenter__()

    await client.aclose()
    await client.aclose()

    assert store.exits == 1
