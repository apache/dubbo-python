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

"""How the values of a method travel as gRPC messages: in the format itself, or wrapped."""

from collections.abc import Callable, Sequence
from functools import partial
from typing import Any

import attrs
from google.protobuf.message import DecodeError, Message

from dubbo._proto.org.apache.dubbo.triple.triple_wrapper_pb2 import TripleRequestWrapper
from dubbo.protocol.java import caller_error, java_exception, java_type_name
from dubbo.rpc.definition import DispatchKey, Method, Service, method_key
from dubbo.serialization import Codec, JavaSerialization, Serialization
from dubbo.serialization.protobuf import ProtobufSerialization
from dubbo.url import URL
from dubbo.utils.annotations import unannotated

from .exceptions import SignatureMismatch

__all__ = [
    "GrpcMessages",
    "WrappedCodec",
    "grpc_messages",
    "method_codecs",
    "read_wrapper",
    "service_messages",
    "takes_messages",
    "wrapped_codec",
    "wrapped_messages",
]


@attrs.define(frozen=True, kw_only=True)
class GrpcMessages:
    """How the values of one method travel as gRPC messages, made once for each method.

    An error travels as the gRPC status of the call. In the wrapped messages
    of a format of Java objects, an exception the method threw may instead
    travel as the response message, flagged by ``tri-exception-code``.

    Attributes:
        content_subtype: Names the format of the messages in their content
            type, such as ``proto``.
        request: Codec of a request: the values of all the parameters.
        response: Codec of a response: the one value returned.
        exception: Codec of a response that is an exception the method
            threw, which encodes any exception and decodes as the error the
            caller receives; ``None`` where exceptions travel only as
            statuses.
    """

    content_subtype: str
    request: Codec[tuple[Any, ...]]
    response: Codec[tuple[Any, ...]]
    exception: Codec[tuple[Any, ...]] | None = None


def service_messages(serialization: Serialization, definition: Service) -> dict[DispatchKey, GrpcMessages]:
    """Build every codec and reject overloads indistinguishable on the wire."""
    result = {}
    signatures = set()
    for method in definition.methods:
        key = method_key(definition, method.name, method)
        messages = grpc_messages(serialization, method)
        if not isinstance(key, str):
            if not isinstance(messages.request, WrappedCodec):
                raise TypeError(f"{method.name} overloads require wrapped Java requests")
            signature = messages.request.signature
            if (method.name, signature) in signatures:
                raise TypeError(f"duplicate Java signature {method.name}({', '.join(signature)})")
            signatures.add((method.name, signature))
        result[key] = messages

    return result


def grpc_messages(serialization: Serialization, method: Method) -> GrpcMessages:
    """Return how the values of ``method`` travel in ``serialization``.

    The values of a format of Java objects, such as ``hessian2``, each travel
    wrapped in a protobuf message, unless the method takes and returns
    protobuf messages, which travel as themselves; the values of another
    format, such as protobuf, travel as its messages.

    Raises:
        TypeError: ``serialization`` cannot carry the request or response of ``method``.
    """
    try:
        if isinstance(serialization, JavaSerialization):
            if not takes_messages(method):
                return wrapped_messages(serialization, method)
            serialization = _PROTOBUF

        request, response = method_codecs(serialization.codec, method)
    except TypeError as error:
        if isinstance(serialization, ProtobufSerialization):
            raise TypeError(f'{error}. For a Java interface, set serialization="hessian2"') from None
        raise TypeError(f"{serialization.content_subtype}: {error}") from None

    return GrpcMessages(content_subtype=serialization.content_subtype, request=request, response=response)


_PROTOBUF = ProtobufSerialization(URL(protocol="tri"))


def takes_messages(method: Method) -> bool:
    """Return whether ``method`` takes one protobuf message and returns one."""
    types = [unannotated(each) for each in (*(parameter.type for parameter in method.request), method.response)]
    return len(types) == 2 and all(isinstance(t, type) and issubclass(t, Message) for t in types)


def method_codecs(
    codec: Callable[[Sequence[Any]], Codec[tuple[Any, ...]]],
    method: Method,
    *,
    request_codec: Callable[[Sequence[Any]], Codec[tuple[Any, ...]]] | None = None,
) -> tuple[Codec[tuple[Any, ...]], Codec[tuple[Any, ...]]]:
    """Return the codecs ``codec`` makes of the requests and of the responses of ``method``.

    A separate ``request_codec`` can check the method signature on incoming requests.

    Raises:
        TypeError: ``codec`` cannot carry the request or response of ``method``.
    """
    try:
        request = (request_codec or codec)(tuple(parameter.type for parameter in method.request))
    except TypeError as error:
        raise TypeError(f"the request of {method.name}: {error}") from None

    try:
        response = codec((method.response,))
    except TypeError as error:
        raise TypeError(f"the response of {method.name}: {error}") from None

    return request, response


# The other names peers give a format in a wrapper.
_ALIASES = {"hessian2": "hessian4"}
_INTEGER_BITS = {"int": 32, "java.lang.Integer": 32, "long": 64, "java.lang.Long": 64}
_GENERIC_SIGNATURE = ("java.lang.String", "[Ljava.lang.String;", "[Ljava.lang.Object;")


def wrapped_messages(serialization: JavaSerialization, method: Method, *, wire_name: str | None = None) -> GrpcMessages:
    """Return how the values of ``method`` travel wrapped, each in ``serialization``.

    An exception the method throws travels as a response of one value too,
    which ``tri-exception-code`` flags: as `dubbo.protocol.java.java_exception`
    names it, and decoded as `dubbo.protocol.java.caller_error` takes it.

    Raises:
        TypeError: ``serialization`` cannot carry the request or response of
            ``method``, or one of its types has no Java type.
    """
    codec = partial(wrapped_codec, serialization, wire_name=wire_name)
    request, response = method_codecs(codec, method, request_codec=partial(codec, request_method=method.name))
    thrown = codec((Exception,))

    def encode_exception(values: tuple[Any, ...]) -> bytes:
        return thrown.encode((java_exception(serialization, values[0]),))

    def decode_exception(data: bytes) -> tuple[Any, ...]:
        return (caller_error(thrown.decode(data)[0]),)

    exception = Codec(encode=encode_exception, decode=decode_exception)
    return GrpcMessages(content_subtype="proto", request=request, response=response, exception=exception)


@attrs.define(frozen=True, kw_only=True)
class WrappedCodec(Codec[tuple[Any, ...]]):
    """A codec that can also read a wrapper already parsed to select an overload."""

    signature: tuple[str, ...]
    decode_wrapper: Callable[[TripleRequestWrapper], tuple[Any, ...]]


def read_wrapper(data: bytes) -> TripleRequestWrapper:
    try:
        return TripleRequestWrapper.FromString(data)
    except DecodeError as error:
        raise ValueError(f"not a wrapped message: {error}") from None


def wrapped_codec(
    serialization: JavaSerialization,
    types: Sequence[Any],
    *,
    request_method: str | None = None,
    wire_name: str | None = None,
) -> WrappedCodec:
    """Return the codec of one value of each of ``types``, carried in a ``TripleRequestWrapper``.

    Each value is encoded alone in ``serialization``, and travels beside the
    Java type of its annotation. A wrapper of one value has the bytes of a
    ``TripleResponseWrapper`` of that value, as their fields have the same
    numbers and kinds, so the codec of one value is that of a response.
    For a request, check the signature when the peer sends one. Field 3
    of a response is the return type and does not select an overload.
    Both directions enforce the signed range of declared Java int and long
    values, including their boxes and explicitly typed generic arguments.

    Raises:
        TypeError: ``serialization`` cannot carry a type, or it has no Java type.
    """
    name = serialization.content_subtype
    names = {name, _ALIASES.get(name, name)}
    codecs = [serialization.codec((annotation,)) for annotation in types]
    try:
        java_types = tuple(java_type_name(serialization, annotation) for annotation in types)
    except TypeError as error:
        raise TypeError(f"a wrapped value needs a Java type: {error}") from None

    generic = request_method in ("$invoke", "$invokeAsync") and java_types == _GENERIC_SIGNATURE
    check_range = generic or any(name in _INTEGER_BITS for name in java_types)

    def check_integers(values: tuple[Any, ...], error: type[Exception]) -> None:
        # Generic calls carry the target's parameter types beside its Object[].
        if generic:
            _, declared, arguments = values
            if declared is None or arguments is None:
                return
        else:
            declared, arguments = java_types, values

        # Leave arity errors to the request codec or the generic dispatcher.
        for declared_type, value in zip(declared, arguments, strict=False):
            bits = _INTEGER_BITS.get(declared_type)
            if bits and isinstance(value, int):
                limit = 1 << (bits - 1)
                if not -limit <= value < limit:
                    raise error(f"value out of range for Java type {declared_type} (signed {bits}-bit integer)")

    def encode(values: tuple[Any, ...]) -> bytes:
        if check_range:
            check_integers(values, TypeError)
        arguments = [codec.encode((value,)) for codec, value in zip(codecs, values, strict=True)]
        return TripleRequestWrapper(
            serializeType=wire_name or name, args=arguments, argTypes=java_types
        ).SerializeToString()

    def decode_wrapper(wrapper: TripleRequestWrapper) -> tuple[Any, ...]:
        if wrapper.serializeType not in names:
            raise ValueError(f"the values are in {wrapper.serializeType!r}, not {name!r}")
        if request_method is not None and wrapper.argTypes and tuple(wrapper.argTypes) != java_types:
            raise SignatureMismatch(
                f"no such method {request_method}({', '.join(wrapper.argTypes)}), "
                f"expected {request_method}({', '.join(java_types)})"
            )
        if len(wrapper.args) != len(codecs):
            raise ValueError(f"expected {len(codecs)} values, not {len(wrapper.args)}")

        values = tuple(codec.decode(argument)[0] for codec, argument in zip(codecs, wrapper.args, strict=True))
        if check_range:
            check_integers(values, ValueError)
        return values

    return WrappedCodec(
        encode=encode,
        decode=lambda data: decode_wrapper(read_wrapper(data)),
        signature=java_types,
        decode_wrapper=decode_wrapper,
    )
