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

import json

import pytest

from dubbo.metadata.info import MetadataInfo, ServiceInfo
from dubbo.metadata.instance import InstanceMetadata, read_metadata
from dubbo.url import URL

pytestmark = pytest.mark.anyio

_V1 = "org.apache.dubbo.metadata.MetadataService"
_V2 = "org.apache.dubbo.metadata.MetadataServiceV2"


def _metadata(params: object, **values: str) -> dict[str, str]:
    return {"dubbo.metadata.revision": "r1", "dubbo.metadata-service.url-params": json.dumps(params), **values}


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        pytest.param(
            _metadata({"protocol": "tri", "port": "50052", "version": "2.0.0"}, **{"meta-v": "2.0.0"}),
            URL(protocol="tri", host="10.0.0.1", port=50052, path=_V2, parameters={"version": "2.0.0"}),
            id="v2-over-tri",
        ),
        pytest.param(
            _metadata({"protocol": "dubbo", "port": "20880", "version": "1.0.0"}, **{"meta-v": "1.0.0"}),
            URL(
                protocol="dubbo",
                host="10.0.0.1",
                port=20880,
                path=_V1,
                parameters={"version": "1.0.0", "serialization": "hessian2"},
            ),
            id="v1-over-dubbo",
        ),
        pytest.param(
            _metadata({"protocol": "tri", "port": "50052"}),
            URL(
                protocol="tri",
                host="10.0.0.1",
                port=50052,
                path=_V1,
                parameters={"version": "1.0.0", "serialization": "hessian2"},
            ),
            id="v1-over-tri-without-meta-v",
        ),
        pytest.param(
            _metadata({"protocol": "dubbo"}, **{"meta-v": "2.0.0"}),
            URL(
                protocol="dubbo",
                host="10.0.0.1",
                port=50051,
                path=_V1,
                parameters={"version": "1.0.0", "serialization": "hessian2"},
            ),
            id="v1-at-the-instance-port-over-a-protocol-other-than-tri",
        ),
    ],
)
def test_local_metadata_locates_the_metadata_service_it_says(metadata: dict[str, str], expected: URL) -> None:
    instance = InstanceMetadata.from_metadata("10.0.0.1", 50051, metadata)

    assert instance is not None
    assert instance.metadata_service == expected


def test_an_instance_without_metadata_service_parameters_serves_none() -> None:
    instance = InstanceMetadata.from_metadata("10.0.0.1", 50051, {"dubbo.metadata.revision": "r1"})

    assert instance is not None
    assert instance.metadata_service is None


def test_remote_metadata_is_not_read_from_the_instance() -> None:
    metadata = _metadata({"protocol": "tri"}, **{"dubbo.metadata.storage-type": "remote"})

    instance = InstanceMetadata.from_metadata("10.0.0.1", 50051, metadata)

    assert instance is not None
    assert instance.metadata_service is None


@pytest.mark.parametrize(
    "params", [pytest.param([], id="not-an-object"), pytest.param({"port": "1"}, id="no-protocol")]
)
def test_metadata_service_parameters_that_cannot_be_read_fail(params: object) -> None:
    with pytest.raises(ValueError, match="cannot be read"):
        InstanceMetadata.from_metadata("10.0.0.1", 50051, _metadata(params))


@pytest.mark.parametrize(("params", "timestamp"), [({}, "1700"), ({"timestamp": "1800"}, "1800")])
def test_a_service_url_takes_the_timestamp_of_its_instance_unless_it_names_one(
    params: dict[str, str], timestamp: str
) -> None:
    instance = InstanceMetadata.from_metadata("10.0.0.1", 50051, {"dubbo.metadata.revision": "r1", "timestamp": "1700"})
    info = MetadataInfo.from_services(
        "app", [ServiceInfo(name="test.Greeter", protocol="tri", port=50051, path="test.Greeter", params=params)]
    )

    (url,) = instance.service_urls(info)

    assert url.parameters["timestamp"] == timestamp


@pytest.mark.parametrize("revision", [None, "", "0"], ids=["absent", "empty", "no-services"])
def test_an_instance_without_a_revision_or_with_the_revision_of_no_services_serves_no_metadata(
    revision: str | None,
) -> None:
    metadata = {} if revision is None else {"dubbo.metadata.revision": revision}

    assert InstanceMetadata.from_metadata("10.0.0.1", 50051, metadata) is None


@pytest.mark.parametrize(
    "values",
    [
        {"dubbo.metadata.storage-type": "elsewhere"},
        {"dubbo.endpoints": "{}"},
        {"dubbo.endpoints": '[{"protocol": "tri"}]'},
        {"dubbo.endpoints": '[{"port": 1}]'},
        {"dubbo.endpoints": "not json"},
    ],
    ids=["unknown-storage", "endpoints-not-an-array", "endpoint-without-port", "endpoint-without-protocol", "bad-json"],
)
def test_instance_metadata_that_cannot_be_read_fails_naming_the_instance(values: dict[str, str]) -> None:
    metadata = {"dubbo.metadata.revision": "r1", **values}

    with pytest.raises(ValueError, match=r"the metadata of the instance 10\.0\.0\.1:50051 cannot be read"):
        InstanceMetadata.from_metadata("10.0.0.1", 50051, metadata)


def test_a_service_without_a_port_is_at_the_endpoint_of_its_protocol_else_at_the_port_of_its_instance() -> None:
    instance = InstanceMetadata.from_metadata(
        "10.0.0.1",
        50051,
        {"dubbo.metadata.revision": "r1", "dubbo.endpoints": '[{"port": 20880, "protocol": "dubbo"}]'},
    )
    assert instance is not None
    info = MetadataInfo.from_services(
        "app",
        [
            ServiceInfo(name="a.Dubbo", protocol="dubbo", port=0, path="a.Dubbo"),
            ServiceInfo(name="a.Tri", protocol="tri", port=0, path="a.Tri"),
            ServiceInfo(name="a.Own", protocol="tri", port=7, path="a.Own"),
        ],
    )

    urls = instance.service_urls(info)

    assert {url.path: url.port for url in urls} == {"a.Dubbo": 20880, "a.Tri": 50051, "a.Own": 7}


async def test_remote_metadata_is_read_from_the_report_at_the_revision_of_the_instance() -> None:
    instance = InstanceMetadata.from_metadata(
        "10.0.0.1", 50051, {"dubbo.metadata.revision": "r1", "dubbo.metadata.storage-type": "remote"}
    )
    asked: list[tuple[str, str]] = []
    expected = MetadataInfo.from_services("app", [])

    class Report:
        async def get_app_metadata(self, app: str, revision: str) -> MetadataInfo:
            asked.append((app, revision))
            return expected

    assert instance is not None
    found = await read_metadata("app", instance, Report(), URL.parse("consumer://10.0.0.9/a.B"))  # ty: ignore[invalid-argument-type]

    assert (found, asked) == (expected, [("app", "r1")])


async def test_only_the_exact_remote_revision_can_be_read_from_an_offline_cache(tmp_path):
    class Report:
        url = URL(protocol="memory", host="report", parameters={"file": str(tmp_path / "report.db")})
        online = True

        async def get_app_metadata(self, app, revision):
            if not self.online:
                raise ConnectionError("report offline")
            return MetadataInfo.from_services(
                app, [ServiceInfo(name="test.Greeter", path="test.Greeter", protocol="tri", port=50051)]
            )

    report = Report()
    consumer = URL.parse("consumer://client/test.Greeter")

    async def lookup(app, revision):
        instance = InstanceMetadata.from_metadata(
            "10.0.0.1", 50051, {"dubbo.metadata.revision": revision, "dubbo.metadata.storage-type": "remote"}
        )
        assert instance is not None
        return await read_metadata(app, instance, report, consumer)

    original = await lookup("app", "java-revision")
    report.online = False
    assert await lookup("app", "java-revision") == original
    with pytest.raises(ConnectionError):
        await lookup("app", "other")
    with pytest.raises(ConnectionError):
        await lookup("other", "java-revision")


async def test_local_metadata_of_an_instance_that_serves_no_metadata_service_cannot_be_read() -> None:
    instance = InstanceMetadata.from_metadata("10.0.0.1", 50051, {"dubbo.metadata.revision": "r1"})

    assert instance is not None
    with pytest.raises(ValueError, match="the instance serves no MetadataService"):
        await read_metadata("app", instance, object(), URL.parse("consumer://10.0.0.9/a.B"))  # ty: ignore[invalid-argument-type]
