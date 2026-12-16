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

import base64
import dataclasses
from urllib.parse import urlencode

import anyio
import pytest
from google.protobuf.wrappers_pb2 import StringValue

import dubbo
from dubbo import RpcError, Status
from dubbo.config import (
    ApplicationConfig,
    ConsumerConfig,
    MethodConfig,
    ProtocolConfig,
    ProviderConfig,
    ReferenceConfig,
    ServiceConfig,
    TripleConfig,
)
from dubbo.extension import extensions
from dubbo.protocol.media import HESSIAN2, HTTP_JSON, HTTP_PROTO, JSON, PROTO, WRAPPER
from dubbo.protocol.triple import TripleCodec

pytestmark = pytest.mark.anyio
BASE64 = "application/vnd.triple.base64"


class Base64:
    content_type = BASE64

    def encode(self, message):
        return base64.b64encode(message.SerializeToString())

    def decode(self, data, message_type):
        return message_type.FromString(base64.b64decode(data, validate=True))


@pytest.mark.parametrize("version", ["1.1", "2"])
async def test_calls_share_a_connection_without_sharing_media_or_attachments(
    version, isolated_extensions, protocol, impl, export, refer
):
    extensions.register(TripleCodec, "base64", Base64)
    types = [HTTP_JSON, HTTP_PROTO, BASE64]
    if version == "2":
        types.extend([PROTO, JSON])
    exporter = await export(
        protocol, impl, "?" + urlencode({"tri.content-types": ",".join((PROTO, JSON, HTTP_PROTO, HTTP_JSON, BASE64))})
    )
    caps = exporter.url.parameters
    assert caps["tri.content-types.h1"] == ",".join(sorted((HTTP_PROTO, HTTP_JSON, BASE64)))
    assert caps["Count.tri.content-types"] == f"{JSON},{PROTO}"
    client = await refer(protocol, exporter, f"?tri.http-version={version}&tri.content-type={HTTP_JSON}")

    async def one(media, i):
        tag = str(i)
        with dubbo.outgoing({"Tenant": tag}, content_type=media), dubbo.outgoing() as current:
            assert current.content_type == media
            result = await client.say(StringValue(value=media))
            assert result.value == f"{media}|{tag}"
            assert current.response_attachments["Served-By"] == "echo"

    async with anyio.create_task_group() as group:
        for i, media in enumerate(types * 3):
            group.start_soon(one, media, i)
    assert (await client.say(StringValue())).value == "|-"


async def test_only_framed_protojson_streams(protocol, impl, export, refer):
    exporter = await export(protocol, impl, "?" + urlencode({"tri.content-types": ",".join((PROTO, JSON, HTTP_JSON))}))
    echo = await refer(protocol, exporter, "?" + urlencode({"tri.content-type": JSON}))
    async with echo.count(StringValue(value="3")) as responses:
        assert [r.value async for r in responses] == ["0", "1", "2"]
    async with echo.join() as upload:
        await upload.send(StringValue(value="first"))
        await upload.end()
        assert (await upload.receive()).value == "first"
    async with echo.chat() as chat:
        await chat.send(StringValue(value="hi"))
        assert (await chat.receive()).value == "HI"
        await chat.end()
    with dubbo.outgoing(content_type=HTTP_JSON), pytest.raises(RpcError, match="cannot carry"):
        async with echo.chat():
            pytest.fail("bare streaming opened")


@dubbo.service("orders.Orders", java_interface="com.example.Orders")
class Orders:
    @dubbo.method("Place")
    async def place(self, message: StringValue) -> StringValue:
        return StringValue(value=message.value.upper())

    @dubbo.method("Cancel")
    async def cancel(self, message: StringValue) -> StringValue:
        return message


async def test_allow_lists_intersect_and_method_and_call_override_the_reference():
    protocol = ProtocolConfig(host="127.0.0.1", port=0, triple=TripleConfig(content_types=(PROTO, JSON, HTTP_JSON)))
    server = dubbo.Dubbo(
        application=ApplicationConfig(name="orders"),
        protocols={"tri": protocol},
        provider=ProviderConfig(content_types=(PROTO, HTTP_JSON, HTTP_PROTO)),
    )
    server.export(
        Orders(),
        config=ServiceConfig(
            content_types=(PROTO, JSON, HTTP_JSON, HTTP_PROTO),
            methods={"Cancel": MethodConfig(content_types=(HTTP_JSON,))},
        ),
    )
    client = dubbo.Dubbo(application=ApplicationConfig(name="caller"), consumer=ConsumerConfig(content_type=HTTP_PROTO))
    async with server:
        endpoint = server.exported_urls[0]
        assert endpoint.parameters["tri.content-types"] == f"{PROTO},{HTTP_JSON}"
        assert endpoint.parameters["Cancel.tri.content-types"] == HTTP_JSON
        orders = client.refer(
            Orders,
            url=str(endpoint),
            config=ReferenceConfig(content_type=PROTO, methods={"Cancel": MethodConfig(content_type=HTTP_JSON)}),
        )
        async with client:
            request = StringValue(value="id")
            assert (await orders.place(request)).value == "ID"
            assert await orders.cancel(request) == request
            with dubbo.outgoing(content_type=PROTO), pytest.raises(RpcError, match="no compatible") as exc:
                await orders.cancel(request)
            assert exc.value.status == Status.FAILED_PRECONDITION
            with dubbo.outgoing(content_type=HTTP_JSON):
                assert (await orders.place(request)).value == "ID"
            with dubbo.outgoing({"Content-Type": "application/json"}), pytest.raises(RpcError, match="conflicts"):
                await orders.place(request)
            assert await orders.cancel(request) == request


@dubbo.service("example.Legacy")
class Legacy:
    def __init__(self):
        self.calls = 0

    @dubbo.method("describe")
    async def describe(self, text: str, count: int) -> str:
        self.calls += 1
        return f"{text}:{count}"


async def test_explicit_wrappers_share_java_type_checks_and_json_has_no_wrapper():
    types = (PROTO, JSON, HTTP_JSON, WRAPPER, HESSIAN2)
    legacy = Legacy()
    server = dubbo.Dubbo(
        application=ApplicationConfig(name="orders"), protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)}
    )
    server.export(legacy, config=ServiceConfig(content_types=types))
    caller = dubbo.Dubbo(application=ApplicationConfig(name="client"))
    async with server:
        endpoint = server.exported_urls[0]
        assert endpoint.parameters["tri.serializations"] == "hessian2"
        client = caller.refer(Legacy, url=f"tri://{endpoint.address}", config=ReferenceConfig(content_type=WRAPPER))
        async with caller:
            for media in types:
                with dubbo.outgoing(content_type=media):
                    assert await client.describe("Ada", 3) == "Ada:3"
                    if media in (WRAPPER, HESSIAN2, PROTO):
                        with pytest.raises(RpcError, match="out of range"):
                            await client.describe("Ada", 2**31)
            assert legacy.calls == len(types)


async def test_a_direct_generic_call_cannot_bypass_a_wrapper_only_policy():
    service = Legacy()
    server = dubbo.Dubbo(
        application=ApplicationConfig(name="provider"), protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)}
    )
    server.export(service, config=ServiceConfig(content_types=(WRAPPER,)))
    caller = dubbo.Dubbo(application=ApplicationConfig(name="client"))
    async with server:
        target = caller.refer_generic("example.Legacy", url=f"tri://{server.exported_urls[0].address}")
        async with caller:
            with pytest.raises(RpcError, match="no service serves") as rejected:
                await target.call("describe", "Ada", 3, types=["java.lang.String", "int"])
            assert rejected.value.status == Status.UNIMPLEMENTED
            assert service.calls == 0


@dataclasses.dataclass
class Note:
    text: str


@dubbo.service("notes.Mixed")
class Mixed:
    async def note(self, request: Note) -> Note:
        return Note(text=request.text.upper())

    async def say(self, request: StringValue) -> StringValue:
        return request


async def test_a_service_serves_a_method_that_only_the_content_type_it_names_can_carry():
    server = dubbo.Dubbo(
        application=ApplicationConfig(name="provider"), protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)}
    )
    server.export(Mixed(), config=ServiceConfig(methods={"note": MethodConfig(content_types=(JSON,))}))
    caller = dubbo.Dubbo(application=ApplicationConfig(name="client"))

    async with server:
        address = server.exported_urls[0].address
        reference = ReferenceConfig(methods={"note": MethodConfig(content_type=JSON)})
        client = caller.refer(Mixed, url=f"tri://{address}", config=reference)
        async with caller:
            answers = (await client.note(Note(text="a")), await client.say(StringValue(value="b")))

    assert answers == (Note(text="A"), StringValue(value="b"))
