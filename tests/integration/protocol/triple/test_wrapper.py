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

import abc
import typing
from collections.abc import AsyncIterator
from typing import Any

import grpc
import pytest
from google.protobuf.wrappers_pb2 import StringValue
from hessian2 import HessianObject, Long

import dubbo
from dubbo._proto.org.apache.dubbo.triple.triple_wrapper_pb2 import TripleRequestWrapper, TripleResponseWrapper
from dubbo.config import ProtocolConfig, ReferenceConfig, ServiceConfig
from dubbo.exceptions import RemoteError
from dubbo.protocol.triple import TripleProtocol
from dubbo.protocol.triple.grpc.framing import frame
from dubbo.rpc.client import GenericService, proxy
from dubbo.rpc.definition import Service
from dubbo.rpc.server import ServiceInvoker
from dubbo.serialization.hessian2 import Hessian2Serialization
from dubbo.transport.http.aio import AioHttpServer
from dubbo.transport.http.h2 import H2ServerStream
from dubbo.transport.http.h2.aio import AioH2Client
from dubbo.url import URL

pytestmark = pytest.mark.anyio


@pytest.fixture
def hessian2() -> Hessian2Serialization:
    return Hessian2Serialization(URL(protocol="tri"))


@dubbo.service("test.Users")
class Users(typing.Protocol):
    @dubbo.method("greet")
    async def greet(self, name: str, times: int) -> str: ...


@dubbo.service("test.Users")
class UsersServicer(abc.ABC):
    @dubbo.method("greet")
    @abc.abstractmethod
    async def greet(self, name: str, times: int) -> str: ...

    @dubbo.method("$invoke")
    @abc.abstractmethod
    async def echo_generic_call(
        self, method: str, types: tuple[str, ...] | None, arguments: tuple[Any, ...]
    ) -> Any: ...


class UsersImpl(UsersServicer):
    async def greet(self, name: str, times: int) -> str:
        return " ".join([f"hi {name}"] * times)

    async def echo_generic_call(self, method: str, types: tuple[str, ...] | None, arguments: tuple[Any, ...]) -> Any:
        return {"method": method, "types": types, "arguments": arguments, **dubbo.incoming().attachments}


@pytest.fixture
async def port() -> AsyncIterator[tuple[TripleProtocol, int]]:
    async with TripleProtocol() as protocol:
        url = URL.parse("tri://127.0.0.1:0/test.Users?serialization=hessian2")
        invoker = ServiceInvoker.from_implementation(UsersImpl(), url)
        exporter = await protocol.export(url, dubbo.get_definition(UsersServicer), invoker)
        yield protocol, exporter.url.port or 0


@dubbo.service("test.Users")
class LongUsers(typing.Protocol):
    @dubbo.method("greet")
    async def greet(self, name: str, times: Long) -> str: ...


async def test_a_long_argument_never_calls_the_int_overload() -> None:
    calls = []

    class Counting(UsersImpl):
        async def greet(self, name: str, times: int) -> str:
            calls.append((name, times))
            return "wrong overload"

    async with TripleProtocol() as protocol:
        served = URL.parse("tri://127.0.0.1:0/test.Users?serialization=hessian2")
        exporter = await protocol.export(
            served, dubbo.get_definition(UsersServicer), ServiceInvoker.from_implementation(Counting(), served)
        )
        called = served.replace(port=exporter.url.port)
        users = proxy(LongUsers, (await protocol.refer(called, dubbo.get_definition(LongUsers))).invoke)

        with pytest.raises(dubbo.RpcError, match=r"greet\(java.lang.String, long\).*int") as raised:
            await users.greet("bob", Long(7))

        assert raised.value.status == dubbo.Status.UNIMPLEMENTED
        assert calls == []


async def test_a_java_format_travels_wrapped_with_all_its_parameters(port: tuple[TripleProtocol, int]) -> None:
    protocol, number = port
    url = URL.parse(f"tri://127.0.0.1:{number}/test.Users?serialization=hessian2")

    users = proxy(Users, (await protocol.refer(url, dubbo.get_definition(Users))).invoke)

    assert await users.greet("bob", 2) == "hi bob hi bob"


@pytest.mark.parametrize("serialization", ["protobuf", "hessian2"])
async def test_a_generic_call_travels_as_wrapped_invoke_whatever_the_format(
    port: tuple[TripleProtocol, int], serialization: str
) -> None:
    protocol, number = port
    url = URL.parse(f"tri://127.0.0.1:{number}/test.Users?serialization={serialization}")
    invoker = await protocol.refer(url, Service(interface="test.Users", methods=()))
    users = GenericService("test.Users", invoker.invoke)

    received = await users.call("find", "bob", 7)
    typed = await users.call("find", "bob", 7, types=["java.lang.String", "long"])

    assert received["method"] == "find"
    assert received["types"] is None
    assert received["arguments"] == ["bob", 7]
    assert received["generic"] == "true"
    assert typed["types"] == ["java.lang.String", "long"]


async def test_a_response_flagged_as_an_exception_is_the_error_of_the_call(hessian2: Hessian2Serialization) -> None:
    thrown = HessianObject("java.lang.IllegalStateException", {"detailMessage": "broken"})
    message = TripleResponseWrapper(
        serializeType="hessian4", data=hessian2.codec((Any,)).encode((thrown,))
    ).SerializeToString()

    async def respond(stream: H2ServerStream) -> None:
        await stream.send_response(
            ((b":status", b"200"), (b"content-type", b"application/grpc+proto"), (b"tri-exception-code", b"3"))
        )
        await stream.send_data(frame(message))
        await stream.send_trailers(((b"grpc-status", b"0"),))

    async with (
        TripleProtocol() as protocol,
        AioHttpServer(URL(protocol="tri", host="127.0.0.1", port=0), h2=respond) as server,
    ):
        url = URL.parse(f"tri://127.0.0.1:{server.address[1]}/test.Users?serialization=hessian2")
        users = proxy(Users, (await protocol.refer(url, dubbo.get_definition(Users))).invoke)

        with pytest.raises(RemoteError) as raised:
            await users.greet("bob", 1)

    assert raised.value.class_name == "java.lang.IllegalStateException"
    assert raised.value.message == "broken"


async def test_an_exception_a_method_of_a_java_format_throws_reaches_the_caller_as_a_java_runtime_exception() -> None:
    class Failing(UsersImpl):
        async def greet(self, name: str, times: int) -> str:
            raise ValueError("broken")

    async with TripleProtocol() as protocol:
        served = URL.parse("tri://127.0.0.1:0/test.Users?serialization=hessian2")
        exporter = await protocol.export(
            served, dubbo.get_definition(UsersServicer), ServiceInvoker.from_implementation(Failing(), served)
        )
        called = URL.parse(f"tri://127.0.0.1:{exporter.url.port}/test.Users?serialization=hessian2")
        users = proxy(Users, (await protocol.refer(called, dubbo.get_definition(Users))).invoke)

        with pytest.raises(RemoteError) as raised:
            await users.greet("bob", 1)

    assert (raised.value.class_name, raised.value.message) == ("java.lang.RuntimeException", "ValueError: broken")


@dubbo.service("test.Overloaded")
class Overloaded(typing.Protocol):
    @dubbo.method("pick")
    async def pick_int(self, number: int) -> int: ...

    @dubbo.method("pick")
    async def pick_long(self, value: Long) -> str: ...

    @dubbo.method("pick")
    async def pick_box(self, number: int | None) -> str: ...

    @dubbo.method("pick")
    async def pick_pair(self, left: str, right: int = 3) -> str: ...

    @dubbo.method("pick")
    async def pick_list(self, values: list[str]) -> str: ...

    @dubbo.method("pick")
    async def pick_array(self, values: tuple[str, ...]) -> str: ...


class Picker(Overloaded):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def pick_int(self, number: int) -> int:
        self.calls.append("int")
        return number + 1

    async def pick_long(self, value: Long) -> str:
        self.calls.append("long")
        return f"long:{value}"

    async def pick_box(self, number: int | None) -> str:
        self.calls.append("box")
        return f"box:{number}"

    async def pick_pair(self, left: str, right: int = 3) -> str:
        self.calls.append("pair")
        return left * right

    async def pick_list(self, values: list[str]) -> str:
        self.calls.append("list")
        return "list:" + ",".join(values)

    async def pick_array(self, values: tuple[str, ...]) -> str:
        self.calls.append("array")
        return "array:" + ",".join(values)


async def test_integer_overflow_stops_a_wrapped_call_before_dispatch_or_before_returning_the_result():
    impl = Picker()
    async with TripleProtocol() as protocol:
        url = URL.parse("tri://127.0.0.1:0/test.Overloaded?serialization=hessian2")
        definition = dubbo.get_definition(Overloaded)
        exporter = await protocol.export(url, definition, ServiceInvoker.from_implementation(impl, url))
        invoker = await protocol.refer(url.replace(port=exporter.url.port), definition)
        picker = proxy(Overloaded, invoker.invoke)
        generic = GenericService(definition.interface, invoker.invoke)

        with pytest.raises(dubbo.RpcError, match=r"int.*32-bit"):
            await picker.pick_int(2**31)
        with pytest.raises(dubbo.RpcError, match=r"int.*32-bit"):
            await picker.pick_pair("bob", -(2**31) - 1)
        with pytest.raises(dubbo.RpcError, match=r"java\.lang\.Integer.*32-bit"):
            await generic.call("pick", -(2**31) - 1, types=["java.lang.Integer"])
        assert impl.calls == []

        with pytest.raises(dubbo.RpcError, match=r"cannot encode the response.*int.*32-bit") as failed:
            await picker.pick_int(2**31 - 1)
        assert failed.value.status == dubbo.Status.INTERNAL
        assert await picker.pick_long(Long(2**31)) == "long:2147483648"
        assert impl.calls == ["int", "long"]


@pytest.mark.real_clock
async def test_the_selected_overload_rejects_out_of_range_wire_values_before_dispatch(hessian2):
    impl = Picker()
    provider = dubbo.Dubbo(
        {"application": {"name": "picker"}}, protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)}
    )
    provider.export(impl, config=ServiceConfig(serialization="hessian2"))
    number = hessian2.codec((Long,)).encode((2**31,))
    request = TripleRequestWrapper(serializeType="hessian4", args=[number], argTypes=["int"])

    async with provider, grpc.aio.insecure_channel(f"127.0.0.1:{provider.exported_urls[0].port}") as channel:
        call = channel.unary_unary("/test.Overloaded/pick")
        with pytest.raises(grpc.aio.AioRpcError) as rejected:
            await call(request.SerializeToString(), timeout=3)

    assert rejected.value.code() == grpc.StatusCode.INTERNAL
    assert "32-bit" in rejected.value.details()
    assert impl.calls == []


@pytest.mark.real_clock
async def test_an_omitted_wrapper_signature_never_uses_values_to_break_a_tie(hessian2):
    impl = Picker()
    provider = dubbo.Dubbo(
        {"application": {"name": "picker"}}, protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)}
    )
    provider.export(impl, config=ServiceConfig(serialization="hessian2"))
    name = hessian2.codec((str,)).encode(("a",))
    number = hessian2.codec((int,)).encode((3,))

    async with provider, grpc.aio.insecure_channel(f"127.0.0.1:{provider.exported_urls[0].port}") as channel:
        call = channel.unary_unary(
            "/test.Overloaded/pick",
            request_serializer=TripleRequestWrapper.SerializeToString,
            response_deserializer=TripleResponseWrapper.FromString,
        )
        reply = await call(TripleRequestWrapper(serializeType="hessian4", args=[name, number]), timeout=3)
        assert hessian2.codec((str,)).decode(reply.data) == ("aaa",)

        with pytest.raises(grpc.aio.AioRpcError) as ambiguous:
            await call(TripleRequestWrapper(serializeType="hessian2", args=[number]), timeout=3)
        assert ambiguous.value.code() == grpc.StatusCode.INVALID_ARGUMENT

        with pytest.raises(grpc.aio.AioRpcError) as unknown:
            await call(
                TripleRequestWrapper(
                    serializeType="hessian2", args=[name, number], argTypes=["java.lang.String", "long"]
                ),
                timeout=3,
            )
        assert unknown.value.code() == grpc.StatusCode.UNIMPLEMENTED
    assert impl.calls == ["pair"]


@pytest.mark.parametrize("protocol", ["tri", "dubbo"])
async def test_each_overload_uses_its_own_arguments_handler_and_response(protocol: str) -> None:
    provider = dubbo.Dubbo(
        {"application": {"name": "picker"}}, protocols={protocol: ProtocolConfig(host="127.0.0.1", port=0)}
    )
    impl = Picker()
    provider.export(impl, config=ServiceConfig(serialization="hessian2"))
    async with provider:
        consumer = dubbo.Dubbo({"application": {"name": "caller"}})
        url = str(provider.exported_urls[0])
        picker = consumer.refer(Overloaded, url=url, config=ReferenceConfig(serialization="hessian2"))
        generic = consumer.refer_generic("test.Overloaded", name="generic", url=url)
        async with consumer:
            assert await picker.pick_int(number=7) == 8
            assert await picker.pick_long(value=Long(7)) == "long:7"
            assert await picker.pick_box(None) == "box:None"
            assert await picker.pick_pair("a") == "aaa"
            assert await picker.pick_list(["x"]) == "list:x"
            assert await picker.pick_array(("x",)) == "array:x"
            assert await generic.call("pick", 7, types=["long"]) == "long:7"
            assert await generic.call("pick", None, types=["java.lang.Integer"]) == "box:None"
            assert await generic.call("pick", "b", 2) == "bb"
            with pytest.raises(dubbo.RpcError, match=r"ambiguous.*pick"):
                await generic.call("pick", 7)
            with pytest.raises(dubbo.RpcError, match=r"pick\(float\)"):
                await generic.call("pick", 7, types=["float"])

    assert impl.calls == ["int", "long", "box", "pair", "list", "array", "long", "box", "pair"]


@dubbo.service("test.Echo")
class Echo(typing.Protocol):
    @dubbo.method("Say")
    async def say(self, request: StringValue) -> StringValue: ...


class EchoImpl(Echo):
    async def say(self, request: StringValue) -> StringValue:
        return StringValue(value=request.value.upper())


async def test_protobuf_messages_travel_as_themselves_where_the_service_names_a_java_format() -> None:
    async with TripleProtocol() as protocol:
        served = URL.parse("tri://127.0.0.1:0/test.Echo?serialization=hessian2")
        invoker = ServiceInvoker.from_implementation(EchoImpl(), served)
        exporter = await protocol.export(served, dubbo.get_definition(Echo), invoker)
        # A consumer of protobuf, as a gRPC client or a Java consumer of the proto file calls.
        called = URL.parse(f"tri://127.0.0.1:{exporter.url.port}/test.Echo")
        echo = proxy(Echo, (await protocol.refer(called, dubbo.get_definition(Echo))).invoke)

        assert (await echo.say(StringValue(value="bob"))).value == "BOB"


@pytest.mark.parametrize(
    ("media", "inner", "http", "status"),
    [
        (b"application/triple+wrapper; serialization=hessian2", "hessian4", b"200", b"0"),
        (b"application/triple+hessian2", "hessian2", b"200", b"0"),
        (b"application/triple+hessian2", "java", b"200", b"3"),
        (b"application/triple+wrapper; serialization=json", "hessian2", b"415", b"3"),
        (b"application/triple+hessian2; serialization=hessian2", "hessian2", b"415", b"3"),
        (b"application/grpc+json", "hessian4", b"415", b"3"),
    ],
)
async def test_only_an_allowed_wrapper_can_select_an_overload(media, inner, http, status, hessian2):
    impl = Picker()
    provider = dubbo.Dubbo(
        {"application": {"name": "picker"}}, protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0)}
    )
    provider.export(
        impl,
        config=ServiceConfig(
            content_types=("application/triple+wrapper", "application/triple+hessian2", "application/grpc+json")
        ),
    )
    name = hessian2.codec((str,)).encode(("a",))
    number = hessian2.codec((int,)).encode((3,))
    body = TripleRequestWrapper(serializeType=inner, args=[name, number]).SerializeToString()
    headers = (
        (b":method", b"POST"),
        (b":scheme", b"http"),
        (b":authority", b"127.0.0.1"),
        (b":path", b"/test.Overloaded/pick"),
        (b"content-type", media),
        (b"te", b"trailers"),
    )
    async with provider, AioH2Client(provider.exported_urls[0]) as client, await client.open_stream(headers) as stream:
        await stream.send_data(frame(body), end_stream=True)
        response = dict(await stream.receive_response())
        data = await stream.receive_data_exactly(1024)
        trailers = dict(await stream.receive_trailers() or ())
        assert response[b":status"] == http
        assert (response | trailers)[b"grpc-status"] == status
        if status == b"0":
            reply = TripleResponseWrapper.FromString(data[5:])
            assert reply.serializeType == inner
            assert hessian2.codec((str,)).decode(reply.data) == ("aaa",)
            assert impl.calls == ["pair"]
        else:
            assert not impl.calls
