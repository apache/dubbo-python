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

from dubbo.extension import ApplicationScope
from dubbo.metadata import MetadataInfo
from dubbo.metadata.report.nacos import NacosMetadataReport
from dubbo.transport.nacos import NacosError
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio


def _report(scope: ApplicationScope) -> NacosMetadataReport:
    return NacosMetadataReport(URL.parse("nacos://n:8848?client=memory").replace(attributes={APPLICATION_SCOPE: scope}))


async def test_a_report_that_is_not_connected_refuses_to_read_write_or_subscribe(memory_nacos_config) -> None:
    report = NacosMetadataReport(URL.parse("nacos://n:8848?client=memory"))

    with pytest.raises(RuntimeError, match="the metadata report is not connected"):
        await report.get_app_metadata("demo", "r1")
    with pytest.raises(RuntimeError, match="the metadata report is not connected"):
        await report.register_service_app_mapping("test.Greeter", "demo")
    with pytest.raises(RuntimeError, match="the metadata report is not connected"):
        async with report.subscribe_service_app_mapping("test.Greeter"):
            pass


@pytest.mark.parametrize(
    ("stored", "expected", "writes"),
    [
        (None, "demo", 1),
        ("orders", "orders,demo", 1),
        ("orders,billing", "orders,billing,demo", 1),
        ("orders,demo", "orders,demo", 0),
        ("demo, orders", "demo, orders", 0),
        ("orders, demo ,billing", "orders, demo ,billing", 0),
    ],
    ids=["none", "other", "others", "listed", "listed-with-space", "listed-between-spaces"],
)
async def test_a_mapping_adds_an_application_once_and_keeps_the_others(
    memory_nacos_config, stored, expected, writes
) -> None:
    if stored is not None:
        memory_nacos_config.put("test.Greeter", "mapping", stored)

    async with ApplicationScope() as scope, _report(scope) as report:
        await report.register_service_app_mapping("test.Greeter", "demo")

    assert memory_nacos_config.contents == {("test.Greeter", "mapping"): expected}
    assert len(memory_nacos_config.writes) == writes


async def test_a_mapping_write_that_another_replaces_is_made_again_on_what_replaced_it(memory_nacos_config) -> None:
    memory_nacos_config.replacing.append("orders")

    async with ApplicationScope() as scope, _report(scope) as report:
        await report.register_service_app_mapping("test.Greeter", "demo")

    assert memory_nacos_config.contents == {("test.Greeter", "mapping"): "orders,demo"}
    assert len(memory_nacos_config.writes) == 2


async def test_a_mapping_whose_every_write_another_replaces_fails_after_three(memory_nacos_config) -> None:
    memory_nacos_config.replacing.extend(["orders", "billing", "users", "unused"])

    async with ApplicationScope() as scope, _report(scope) as report:
        with pytest.raises(NacosError, match="cannot keep demo in the mapping"):
            await report.register_service_app_mapping("test.Greeter", "demo")

    assert memory_nacos_config.contents == {("test.Greeter", "mapping"): "users"}
    assert len(memory_nacos_config.writes) == 3


async def test_a_mapping_subscriber_reads_the_names_of_each_change_and_none_for_a_missing_entry(
    memory_nacos_config,
) -> None:
    async with (
        ApplicationScope() as scope,
        _report(scope) as report,
        report.subscribe_service_app_mapping("test.Greeter") as names,
    ):
        seen = []
        with anyio.fail_after(5):
            seen.append(await anext(names))
            for content in ("orders", "billing, orders,,", None, "a"):
                memory_nacos_config.put("test.Greeter", "mapping", content)
                seen.append(await anext(names))

    assert seen == [
        frozenset(),
        frozenset({"orders"}),
        frozenset({"billing", "orders"}),
        frozenset(),
        frozenset({"a"}),
    ]


async def test_metadata_is_stored_as_its_json_under_its_application_and_revision_and_kept_once_stored(
    memory_nacos_config,
) -> None:
    metadata = MetadataInfo(app="demo")

    async with ApplicationScope() as scope, _report(scope) as report:
        assert await report.get_app_metadata("demo", metadata.revision) is None
        await report.publish_app_metadata(metadata)
        stored = dict(memory_nacos_config.contents)
        memory_nacos_config.put("demo", metadata.revision, "stored first")
        await report.publish_app_metadata(metadata)

        assert stored == {("demo", metadata.revision): metadata.to_json()}
        assert memory_nacos_config.contents == {("demo", metadata.revision): "stored first"}
        assert len(memory_nacos_config.writes) == 1


@pytest.mark.parametrize("stored", ['{"app":"other","revision":"r1"}', '{"app":"demo","revision":"r2"}'])
async def test_a_report_cannot_substitute_a_different_application_or_revision(memory_nacos_config, stored):
    memory_nacos_config.put("demo", "r1", stored)
    async with ApplicationScope() as scope, _report(scope) as report:
        with pytest.raises(ValueError, match="another application or revision"):
            await report.get_app_metadata("demo", "r1")


@pytest.mark.parametrize("stored", ["not json", "[]", '{"services": {}}'], ids=["not-json", "not-an-object", "no-app"])
async def test_metadata_that_cannot_be_read_fails_as_a_value_error(memory_nacos_config, stored) -> None:
    memory_nacos_config.put("demo", "r1", stored)

    async with ApplicationScope() as scope, _report(scope) as report:
        with pytest.raises(ValueError, match="invalid metadata JSON"):
            await report.get_app_metadata("demo", "r1")
