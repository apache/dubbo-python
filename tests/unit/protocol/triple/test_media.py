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
import json
from collections import OrderedDict
from pathlib import Path

import pytest
from google.protobuf import descriptor_pb2, proto_builder

import dubbo
from dubbo.protocol.media import (
    HESSIAN2,
    HTTP_JSON,
    HTTP_PROTO,
    JSON,
    PROTO,
    WRAPPER,
    accepts,
    advertise,
    media_type,
    parse_media,
    supports,
)
from dubbo.protocol.triple.formats import messages_for
from dubbo.protocol.triple.grpc.framing import frame
from dubbo.url import URL

Payload = proto_builder.MakeSimpleProtoClass(
    OrderedDict(
        text=descriptor_pb2.FieldDescriptorProto.TYPE_STRING, count=descriptor_pb2.FieldDescriptorProto.TYPE_INT64
    ),
    full_name="org.apache.dubbo.js.interop.Payload",
)


@dubbo.service("org.apache.dubbo.js.interop.TripleInterop")
class TripleInterop:
    @dubbo.method("Unary")
    async def unary(self, message: Payload) -> Payload:
        return message


@dubbo.service("org.apache.dubbo.js.interop.LegacyService")
class LegacyService:
    @dubbo.method("describe")
    async def describe(self, name: str, count: int) -> str:
        return f"{name}:{count}"


def test_java_and_js_wire_vectors():
    data = Path(__file__).with_name("data").joinpath("content-type-vectors.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == "8d7a404b65fe5e51eb1f803e4c51950a38cc9a650e80420405e8287c64a8695d"
    wire = json.loads(data)
    url = URL(protocol="tri")
    method = dubbo.get_definition(TripleInterop).methods[0]
    sample = Payload(text="OK", count=7)
    for media, key in ((PROTO, "protoFrame"), (JSON, "jsonFrame"), (HTTP_JSON, "protoJson"), (HTTP_PROTO, "proto")):
        codec = messages_for(url, method, media)
        raw = codec.request.encode((sample,))
        expected = wire[key].encode() if media == HTTP_JSON else bytes.fromhex(wire[key])
        assert (frame(raw) if media in (PROTO, JSON) else raw) == expected
        assert codec.response.decode(raw) == (sample,)
    legacy = dubbo.get_definition(LegacyService).methods[0]
    for media in (PROTO, HESSIAN2, WRAPPER):
        wrapped = messages_for(url, legacy, media)
        for side, key, values in (
            (wrapped.request, "wrapperFrame", ("Ada", 3)),
            (wrapped.response, "wrapperReplyFrame", ("Ada:3",)),
        ):
            body = bytes.fromhex(wire[key])
            assert frame(side.encode(values)) == body
            assert side.decode(body[5:]) == values
    for media in (JSON, HTTP_JSON):
        assert messages_for(url, legacy, media).request.encode(("Ada", 3)) == wire["legacyJson"].encode()


@pytest.mark.parametrize(
    "value",
    [
        "application/json; charset=latin1",
        "application/json;charset=utf8;charset=utf8",
        "application/proto; charset=utf-8",
        "application/grpc+proto; f=1",
        "application/triple+wrapper; serialization=java",
        "application/triple+wrapper;serialization=hessian2;serialization=hessian2",
        "application/triple+hessian2;serialization=hessian2",
        "application/grpc+unknown",
        "application/vnd.triple../path",
        "application/json,application/json",
        "application/json\r\n",
        "",
    ],
)
def test_bad_media(value):
    assert parse_media(value) is None
    with pytest.raises(ValueError, match="content type"):
        media_type(value)


def test_media_and_accept():
    assert media_type(" Application/Grpc ") == PROTO
    assert media_type('application/grpc+json; CHARSET="UTF-8"') == JSON
    assert media_type("application/triple+wrapper; serialization=hessian4") == WRAPPER
    assert accepts("application/*; q=0.1", HTTP_JSON)
    assert not accepts("application/json; q=0, */*", HTTP_JSON)
    assert not accepts("*/*, application/*;q=0", HTTP_PROTO)


def test_capabilities_are_intersections_and_not_an_upgrade_of_old_providers():
    params = advertise({"Say": {PROTO, HTTP_PROTO}, "Other": {JSON, PROTO}, "Java": {HESSIAN2, WRAPPER}})
    assert params["tri.content-types.h1"] == HTTP_PROTO
    assert params["tri.serializations"] == "hessian2"
    assert supports(params, "say", HTTP_PROTO, True)
    assert not supports(params, "Other", HTTP_PROTO, True)
    assert not supports(params, "Say", JSON, False)
    assert supports(params, "Java", WRAPPER, False)
    assert not supports({**params, "Java.tri.serializations": "json"}, "Java", HESSIAN2, False)
    assert not supports({**params, "tri.http1.port": "65536"}, "Say", HTTP_PROTO, True)
    assert not supports({**params, "tri.content-types.h2": JSON}, "Java", WRAPPER, False)
    assert not supports({"tri.content-types": WRAPPER}, "Java", WRAPPER, False)
    assert supports({}, "Say", PROTO, False)
    assert not supports({}, "Say", HTTP_JSON, False)
    assert supports({}, "Say", HTTP_JSON, True, direct=True)
