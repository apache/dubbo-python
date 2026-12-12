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

import dubbo.registry.discovery as discovery
from dubbo.extension import ApplicationScope, Resource, extensions
from dubbo.metadata import MetadataInfo, MetadataReport, ServiceInfo
from dubbo.registry import InstanceRegistry, ServiceInstance
from dubbo.registry.discovery import subscribe_by_instance
from dubbo.url import APPLICATION_SCOPE, URL
from dubbo.utils import Latest

pytestmark = pytest.mark.anyio


async def test_an_unreadable_revision_is_read_again_without_watching_the_registry_again(
    isolated_extensions, monkeypatch
):
    monkeypatch.setattr(discovery, "backoff", lambda: iter([0.01] * 1000))
    info = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="test.Greeter")]
    )
    snapshots = Latest()
    subscriptions = 0
    failures = 0

    def instance(revision, host="10.0.0.5"):
        return ServiceInstance(
            app="demo",
            host=host,
            port=50051,
            metadata={"dubbo.metadata.revision": revision, "dubbo.metadata.storage-type": "remote"},
        )

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            nonlocal subscriptions
            subscriptions += 1
            yield aiter(snapshots)

        async def aclose(self):
            pass

    class Report(Resource):
        async def get_app_metadata(self, app, revision):
            nonlocal failures
            if revision != info.revision:
                failures += 1
                raise OSError("unreachable")
            return info

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())
    snapshots.publish([instance(info.revision), instance("new", host="10.0.0.6")])
    seen = []

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            async with subscribe_by_instance(url, "test.Greeter", ["demo"]) as urls, anyio.create_task_group() as tasks:

                async def collect():
                    async for each in urls:
                        seen.append(each)  # noqa: PERF401 - the iteration never ends, so each value is kept as it comes

                tasks.start_soon(collect)
                while failures < 5:
                    await anyio.sleep(0.01)
                tasks.cancel_scope.cancel()

    # Each retry reads the unreadable revision again; the instance with the readable one keeps its URLs throughout.
    assert subscriptions == 1
    assert seen
    assert all(each == [URL.parse("tri://10.0.0.5:50051/test.Greeter")] for each in seen)


@pytest.mark.parametrize("change", ["leaves", "endpoints", "expires", "unresponsive", "recovers"])
async def test_only_an_unchanged_endpoint_can_keep_its_urls_during_a_metadata_outage(
    isolated_extensions, change, monkeypatch
):
    # The suite bounds each test at ten virtual seconds.
    monkeypatch.setattr(discovery, "_STALE_TIMEOUT", 3.0)
    monkeypatch.setattr(discovery, "backoff", lambda: iter([0.5] * 20))
    info = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="test.Greeter")]
    )
    available = anyio.Event()
    snapshots = Latest()

    def instance(revision, port=50051):
        return ServiceInstance(
            app="demo",
            host="10.0.0.5",
            port=50051,
            metadata={
                "dubbo.metadata.revision": revision,
                "dubbo.metadata.storage-type": "remote",
                "dubbo.endpoints": f'[{{"protocol":"tri","port":{port}}}]',
            },
        )

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            yield aiter(snapshots)

        async def aclose(self):
            pass

    class Report(Resource):
        async def get_app_metadata(self, app, revision):
            if revision == info.revision:
                return info
            if change == "unresponsive":
                await available.wait()
            if not available.is_set():
                raise OSError("unreachable")
            return MetadataInfo.from_services(
                "demo", [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="new")]
            )

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())
    snapshots.publish([instance(info.revision)])

    with anyio.fail_after(6):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            async with subscribe_by_instance(url, "test.Greeter", ["demo"]) as urls:
                previous = [URL.parse("tri://10.0.0.5:50051/test.Greeter")]
                assert await anext(urls) == previous
                started = anyio.current_time()
                snapshots.publish([instance("new")])
                assert await anext(urls) == previous

                if change in {"leaves", "endpoints"}:
                    snapshots.publish([] if change == "leaves" else [instance("new", port=50052)])
                    assert await anext(urls) == []
                    assert anyio.current_time() == started
                    return

                if change == "expires":
                    await anyio.sleep(2)
                    snapshots.publish([instance("newer")])
                    assert await anext(urls) == previous
                if change != "recovers":
                    assert await anext(urls) == []
                    assert anyio.current_time() - started == pytest.approx(3)

                available.set()
                assert await anext(urls) == [URL.parse("tri://10.0.0.5:50051/new?interface=test.Greeter")]
                if change == "recovers":
                    assert anyio.current_time() - started < 3


async def test_an_instance_that_does_not_change_keeps_the_same_urls_when_another_is_replaced(isolated_extensions):
    info = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="test.Greeter")]
    )
    snapshots = Latest()

    def instance(host):
        return ServiceInstance(
            app="demo",
            host=host,
            port=50051,
            metadata={"dubbo.metadata.revision": info.revision, "dubbo.metadata.storage-type": "remote"},
        )

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            yield aiter(snapshots)

        async def aclose(self):
            pass

    class Report(Resource):
        async def get_app_metadata(self, app, revision):
            return info

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())
    snapshots.publish([instance("10.0.0.5"), instance("10.0.0.6")])

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            async with subscribe_by_instance(url, "test.Greeter", ["demo"]) as urls:
                kept, _ = await anext(urls)
                snapshots.publish([instance("10.0.0.5"), instance("10.0.0.7")])
                after = await anext(urls)

    assert after == [kept, URL.parse("tri://10.0.0.7:50051/test.Greeter")]
    assert after[0] is kept


async def test_an_instance_whose_metadata_holds_no_valid_url_leaves_the_others_of_its_application(
    isolated_extensions,
):
    good = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="test.Greeter")]
    )
    bad = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="test.Other", protocol="tri", port=65536, path="test.Other")]
    )
    infos = {good.revision: good, bad.revision: bad}

    def instance(host, revision):
        return ServiceInstance(
            app="demo",
            host=host,
            port=50051,
            metadata={"dubbo.metadata.revision": revision, "dubbo.metadata.storage-type": "remote"},
        )

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            snapshots = Latest()
            snapshots.publish([instance("10.0.0.5", good.revision), instance("10.0.0.6", bad.revision)])
            yield aiter(snapshots)

        async def aclose(self):
            pass

    class Report(Resource):
        async def get_app_metadata(self, app, revision):
            return infos[revision]

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            async with subscribe_by_instance(url, "test.Greeter", ["demo"]) as urls:
                assert await anext(urls) == [URL.parse("tri://10.0.0.5:50051/test.Greeter")]


async def test_a_service_is_found_by_its_interface_when_its_path_differs(isolated_extensions):
    info = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="com.acme.Catalog", protocol="tri", port=50051, path="catalog-v1")]
    )
    snapshots = Latest()

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            yield aiter(snapshots)

        async def aclose(self):
            pass

    class Report(Resource):
        async def get_app_metadata(self, app, revision):
            return info

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())
    snapshots.publish(
        [
            ServiceInstance(
                app="demo",
                host="10.0.0.5",
                port=50051,
                metadata={"dubbo.metadata.revision": info.revision, "dubbo.metadata.storage-type": "remote"},
            )
        ]
    )

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            async with subscribe_by_instance(url, "com.acme.Catalog", ["demo"]) as urls:
                found = await anext(urls)

    assert found == [URL.parse("tri://10.0.0.5:50051/catalog-v1?interface=com.acme.Catalog")]


async def test_a_revision_is_read_from_the_next_instance_while_one_does_not_answer(monkeypatch):
    info = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="test.Greeter")]
    )
    read = []

    async def read_metadata(app, instance, report, consumer):
        read.append(instance.host)
        if instance.host == "10.0.0.5":
            await anyio.sleep_forever()
        if instance.host == "10.0.0.6":
            raise OSError("unreachable")
        return info

    monkeypatch.setattr(discovery, "read_metadata", read_metadata)
    metadata = discovery._AppMetadata(
        app="demo",
        report=None,  # ty: ignore[invalid-argument-type]
        consumer=URL.parse("consumer://h"),
        task_group=None,  # ty: ignore[invalid-argument-type]
        publish=lambda services: None,
    )
    instances = [
        discovery.InstanceMetadata.from_metadata(
            host, 50051, {"dubbo.metadata.revision": "r", "dubbo.metadata.storage-type": "local"}
        )
        for host in ("10.0.0.5", "10.0.0.6", "10.0.0.7", "10.0.0.8")
    ]
    started = anyio.current_time()

    with anyio.fail_after(5):
        await metadata._read("r", instances)

    # The silent instance holds the read up for one stagger; the failing one hands over at once; the rest is never read.
    assert anyio.current_time() - started == pytest.approx(discovery._READ_STAGGER)
    assert (metadata.infos, read) == ({"r": info}, ["10.0.0.5", "10.0.0.6", "10.0.0.7"])


async def test_a_revision_that_is_never_answered_holds_back_neither_the_others_nor_later_instances(
    isolated_extensions,
):
    info = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="test.Greeter")]
    )
    silent = MetadataInfo.from_services(
        "demo", [ServiceInfo(name="test.Greeter", protocol="tri", port=50052, path="test.Greeter")]
    )
    answering = anyio.Event()
    snapshots = Latest()

    def instance(revision, host):
        return ServiceInstance(
            app="demo",
            host=host,
            port=50051,
            metadata={"dubbo.metadata.revision": revision, "dubbo.metadata.storage-type": "remote"},
        )

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            yield aiter(snapshots)

        async def aclose(self):
            pass

    class Report(Resource):
        async def get_app_metadata(self, app, revision):
            if revision == silent.revision:
                await answering.wait()
                return silent
            return info

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())
    snapshots.publish([instance(info.revision, "10.0.0.5"), instance(silent.revision, "10.0.0.6")])
    first, second, late = (
        URL.parse("tri://10.0.0.5:50051/test.Greeter"),
        URL.parse("tri://10.0.0.7:50051/test.Greeter"),
        URL.parse("tri://10.0.0.6:50052/test.Greeter"),
    )

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            started = anyio.current_time()
            async with subscribe_by_instance(url, "test.Greeter", ["demo"]) as urls:
                assert await anext(urls) == [first]
                assert anyio.current_time() - started == pytest.approx(discovery._READ_WAIT)

                snapshots.publish(
                    [
                        instance(info.revision, "10.0.0.5"),
                        instance(silent.revision, "10.0.0.6"),
                        instance(info.revision, "10.0.0.7"),
                    ]
                )
                assert await anext(urls) == [first, second]

                answering.set()
                assert await anext(urls) == [first, late, second]


def _info(app: str) -> MetadataInfo:
    return MetadataInfo.from_services(
        app, [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="test.Greeter")]
    )


def _registered(app: str, host: str, info: MetadataInfo | None) -> ServiceInstance:
    metadata = (
        {} if info is None else {"dubbo.metadata.revision": info.revision, "dubbo.metadata.storage-type": "remote"}
    )
    return ServiceInstance(app=app, host=host, port=50051, metadata=metadata)


async def test_an_application_that_leaves_the_mapping_leaves_its_urls_behind(isolated_extensions):
    infos = {app: _info(app) for app in ("a", "b")}
    hosts = {"a": "10.0.0.5", "b": "10.0.0.6"}
    mapping: Latest[frozenset[str]] = Latest()
    mapping.publish(frozenset({"a", "b"}))

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            snapshots = Latest()
            snapshots.publish([_registered(app, hosts[app], infos[app])])
            yield aiter(snapshots)

        async def aclose(self):
            pass

    class Report(Resource):
        @asynccontextmanager
        async def subscribe_service_app_mapping(self, interface):
            yield aiter(mapping)

        async def get_app_metadata(self, app, revision):
            return infos[app]

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            async with subscribe_by_instance(url, "test.Greeter", None) as urls:
                both = await anext(urls)
                mapping.publish(frozenset({"a"}))
                left = await anext(urls)

    assert [url.host for url in both] == ["10.0.0.5", "10.0.0.6"]
    assert [url.host for url in left] == ["10.0.0.5"]


async def test_an_instance_that_registers_no_metadata_revision_has_no_urls(isolated_extensions, caplog):
    info = _info("demo")

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            snapshots = Latest()
            snapshots.publish([_registered("demo", "10.0.0.5", info), _registered("demo", "10.0.0.6", None)])
            yield aiter(snapshots)

        async def aclose(self):
            pass

    class Report(Resource):
        async def get_app_metadata(self, app, revision):
            return info

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            async with subscribe_by_instance(url, "test.Greeter", ["demo"]) as urls:
                found = await anext(urls)

    assert [url.host for url in found] == ["10.0.0.5"]
    assert caplog.records == []


async def test_an_application_whose_instance_subscription_ends_is_watched_again(
    isolated_extensions, monkeypatch, caplog
):
    monkeypatch.setattr("dubbo.utils.async_.backoff", lambda: iter([0] * 1000))
    info = _info("demo")
    subscriptions = 0

    class Instances(Resource):
        @asynccontextmanager
        async def subscribe(self, app):
            nonlocal subscriptions
            subscriptions += 1
            host = f"10.0.0.{subscriptions}"

            async def snapshots():
                yield [_registered("demo", host, info)]
                if subscriptions > 1:
                    await anyio.sleep_forever()

            yield snapshots()

        async def aclose(self):
            pass

    class Report(Resource):
        async def get_app_metadata(self, app, revision):
            return info

        async def aclose(self):
            pass

    extensions.register(InstanceRegistry, "memory", lambda url: Instances())
    extensions.register(MetadataReport, "memory", lambda url: Report())
    hosts = []

    with anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL.parse("memory://registry").replace(attributes={APPLICATION_SCOPE: scope})
            async with subscribe_by_instance(url, "test.Greeter", ["demo"]) as urls:
                async for found in urls:
                    hosts.extend(url.host for url in found)
                    if len(hosts) == 2:
                        break

    assert hosts == ["10.0.0.1", "10.0.0.2"]
    assert any("stopped after its first value" in record.getMessage() for record in caplog.records)
