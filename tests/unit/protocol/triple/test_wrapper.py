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

import dataclasses
import re
from pathlib import Path
from typing import Annotated, Any

import pytest
from hessian2 import BigInteger, Long, java_class

from dubbo._proto.org.apache.dubbo.triple.triple_wrapper_pb2 import TripleRequestWrapper, TripleResponseWrapper
from dubbo.exceptions import RemoteError
from dubbo.protocol.generic import GENERIC_INVOKE
from dubbo.protocol.triple.messages import grpc_messages, wrapped_codec, wrapped_messages
from dubbo.rpc.definition import JavaType, Method, Parameter
from dubbo.serialization.hessian2 import Hessian2Serialization

pytestmark = pytest.mark.anyio


@java_class("org.apache.dubbo.samples.User")
@dataclasses.dataclass
class User:
    id: Long
    name: str
    email: str


def test_java_and_python_read_each_others_wrapped_requests_responses_and_errors(hessian2: Hessian2Serialization):
    lines = Path(__file__).with_name("data").joinpath("wrappers.hex").read_text().splitlines()
    samples = {name: bytes.fromhex(data) for name, data in (line.split() for line in lines)}
    find = wrapped_messages(hessian2, Method(name="getUser", request=Long, response=User))
    pick = wrapped_messages(hessian2, Method(name="pick", request=User, response=str))
    alice = User(Long(1), "Alice", "alice@example.com")

    assert find.request.decode(samples["long"]) == (1,)
    assert pick.request.decode(samples["user"]) == (alice,)
    assert find.response.decode(samples["response"]) == (alice,)
    assert find.exception is not None
    (error,) = find.exception.decode(samples["exception"])
    assert isinstance(error, RemoteError)
    assert (error.class_name, error.message) == ("java.lang.IllegalArgumentException", "no user has ID 42")
    assert pick.request.encode((alice,)) == find.response.encode((alice,)) == samples["python"]


def test_each_value_travels_alone_beside_its_java_type(hessian2: Hessian2Serialization) -> None:
    codec = wrapped_codec(hessian2, (str, int | None, tuple[str, ...]))

    data = codec.encode(("bob", 7, ("a",)))

    wrapper = TripleRequestWrapper.FromString(data)
    assert wrapper.serializeType == "hessian2"
    assert list(wrapper.argTypes) == ["java.lang.String", "java.lang.Integer", "[Ljava.lang.String;"]
    assert [hessian2.codec((Any,)).decode(argument)[0] for argument in wrapper.args] == ["bob", 7, ["a"]]
    assert codec.decode(data) == ("bob", 7, ("a",))


@pytest.mark.parametrize(
    ("annotation", "name", "bits"),
    [
        (int, "int", 32),
        (int | None, "java.lang.Integer", 32),
        (Long, "long", 64),
        (Long | None, "java.lang.Long", 64),
        (Annotated[Long, JavaType("int")], "int", 32),
        (Annotated[int, JavaType("long")], "long", 64),
    ],
    ids=["int", "Integer", "long", "Long", "declared-int", "declared-long"],
)
def test_wrapped_integers_use_the_range_of_the_declared_java_type(hessian2, annotation, name, bits):
    codec = wrapped_codec(hessian2, (annotation,))
    limit = 1 << (bits - 1)

    for value in (-limit, limit - 1):
        assert codec.decode(codec.encode((value,))) == (value,)

    message = rf"out of range.*{re.escape(name)}.*{bits}-bit"
    for value in (-limit - 1, limit):
        with pytest.raises(TypeError, match=message) as raised:
            codec.encode((value,))
        assert str(value) not in str(raised.value)

        data = hessian2.codec((int,)).encode((value,))
        response = TripleResponseWrapper(serializeType="hessian4", data=data, type="java.math.BigInteger")
        with pytest.raises(ValueError, match=message):
            codec.decode(response.SerializeToString())


def test_wrapped_nulls_and_unbounded_integers_keep_their_declared_meanings(hessian2):
    codec = wrapped_codec(hessian2, (int | None, Long | None, BigInteger, Any))
    values = (None, None, 2**80, -(2**80))

    assert codec.decode(codec.encode(values)) == values


@pytest.mark.parametrize("method", ["$invoke", "$invokeAsync"])
def test_generic_wrappers_check_explicit_java_types_without_guessing_omitted_types(hessian2, method):
    request = wrapped_messages(hessian2, Method(name=method, request=GENERIC_INVOKE.request, response=Any)).request
    arguments = ("pick", None, ("bob", 2**31))
    data = request.encode(arguments)

    assert request.decode(data) == arguments
    wrapper = TripleRequestWrapper.FromString(data)
    wrapper.args[1] = hessian2.codec((tuple[str, ...],)).encode((("java.lang.String", "int"),))
    with pytest.raises(ValueError, match=r"int.*32-bit"):
        request.decode(wrapper.SerializeToString())


def test_an_omitted_signature_and_a_polymorphic_response_do_not_select_overloads(
    hessian2: Hessian2Serialization,
) -> None:
    method = Method(name="say", request=(Parameter(name="name", type=str),), response=Any)
    messages = wrapped_messages(hessian2, method)
    value = hessian2.codec((str,)).encode(("bob",))
    request = TripleRequestWrapper(serializeType="hessian4", args=[value])
    response = TripleResponseWrapper(serializeType="hessian4", data=value, type="java.lang.String")

    assert messages.request.decode(request.SerializeToString()) == ("bob",)
    assert messages.response.decode(response.SerializeToString()) == ("bob",)


def test_one_value_is_a_response_wrapper(hessian2: Hessian2Serialization) -> None:
    codec = wrapped_codec(hessian2, (str,))
    value = hessian2.codec((str,)).encode(("bob",))

    assert (
        codec.encode(("bob",))
        == TripleResponseWrapper(serializeType="hessian2", data=value, type="java.lang.String").SerializeToString()
    )


def test_a_wrapper_that_names_hessian4_is_read_as_hessian2(hessian2: Hessian2Serialization) -> None:
    codec = wrapped_codec(hessian2, (str,))
    value = hessian2.codec((str,)).encode(("bob",))

    assert codec.decode(TripleResponseWrapper(serializeType="hessian4", data=value).SerializeToString()) == ("bob",)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"\xff", "not a wrapped message"),
        (TripleRequestWrapper(serializeType="fastjson2", args=[b"N"]).SerializeToString(), "in 'fastjson2'"),
        (TripleRequestWrapper(serializeType="hessian2", args=[b"N", b"N"]).SerializeToString(), "expected 1 values"),
    ],
)
def test_a_wrapper_must_hold_one_value_of_each_type_in_the_format(
    hessian2: Hessian2Serialization, data: bytes, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        wrapped_codec(hessian2, (Any,)).decode(data)


def test_a_value_without_a_java_type_cannot_be_wrapped(hessian2: Hessian2Serialization) -> None:
    @dataclasses.dataclass
    class Unnamed:
        value: int

    with pytest.raises(TypeError, match=r"a wrapped value needs a Java type: .*Unnamed.* has no Java type"):
        wrapped_codec(hessian2, (str, Unnamed))

    method = Method(name="find", request=(Parameter(name="query", type=Unnamed),), response=str)
    with pytest.raises(TypeError, match=r"hessian2: the request of find: .*Unnamed.* has no Java type"):
        grpc_messages(hessian2, method)
