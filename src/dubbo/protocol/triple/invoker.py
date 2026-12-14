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

import platform
from collections.abc import Mapping

import attrs
from multidict import MultiDict

from dubbo.constants import (
    APPLICATION_KEY,
    DEFAULT_JAVA_SERIALIZATION,
    GENERIC_KEY,
    GROUP_KEY,
    RETURN_KEY,
    SERIALIZATION_KEY,
    SSL_ENABLED_KEY,
    TOKEN_KEY,
    TRI_CONTENT_TYPE_KEY,
    TRI_HTTP_VERSION_KEY,
    VERSION_KEY,
)
from dubbo.exceptions import RpcError, Status
from dubbo.extension import ExtensionError
from dubbo.protocol.generic import GENERIC_INVOKE, invoke_arguments
from dubbo.protocol.media import PROTO, accepts, is_http, media_header, media_type, parse_media
from dubbo.protocol.served import ClientPool, PooledInvoker, call_within
from dubbo.rpc.definition import DispatchKey, Method, RpcType, Service, method_key
from dubbo.rpc.invocation import Invocation, Result, method_timeout
from dubbo.serialization import JavaSerialization, Serialization, get_java_serialization
from dubbo.transport.http.headers import HttpHeader
from dubbo.url import URL
from dubbo.utils.converters import boolean
from dubbo.utils.release import RELEASE

from .connection import TripleClient
from .formats import messages_for
from .grpc import GrpcMethod
from .grpc.headers import GrpcHeader, content_type
from .headers import TripleHeader
from .messages import GrpcMessages, grpc_messages
from .rest.client import HttpMethod
from .settings import TripleSettings, transport_url
from .streams import Headers

__all__ = ["TripleInvoker"]

# The headers that carry URL parameters, by parameter key.
_PARAMETER_HEADERS = (
    (TripleHeader.SERVICE_GROUP, GROUP_KEY),
    (TripleHeader.SERVICE_VERSION, VERSION_KEY),
    (TripleHeader.CONSUMER_APPLICATION, APPLICATION_KEY),
)
# The library, its version and the platform, in the form gRPC recommends.
_USER_AGENT = (
    f"grpc-python-dubbo/{RELEASE} ({platform.system()}; {platform.python_implementation()}/{platform.python_version()})"
).encode()


class TripleInvoker(PooledInvoker[TripleClient]):
    """Calls the methods of one remote service over a share in an HTTP/2 client of ``clients``.

    Each method's call is prepared when the invoker is made, so a call only
    encodes, sends and receives. Closing the invoker refuses new calls, waits
    for those running as long as ``shutwait``, ten seconds when absent, then
    gives the share back. It is available while open and while the client is.
    A streaming call runs until its stream exits. A unary call runs until its
    result, for at most the milliseconds of ``{method}.timeout``, else of
    ``timeout``, and then ends with ``DEADLINE_EXCEEDED``.

    Each call attaches the ``token`` of ``url``, which the provider
    registers; one that carries a ``token`` itself fails with
    ``INVALID_ARGUMENT``.

    A generic call travels as ``$invoke`` of the service, its values wrapped
    in the format of ``serialization`` when that carries Java objects, else
    in ``hessian2``.

    ``compressor`` names the compression of the requests, such as ``gzip``;
    they are sent as they are when it is absent. ``max-receive-message-size``
    is the bytes of the largest response, 4 MiB when absent.

    Raises:
        ValueError: A parameter is invalid, or names no installed compressor.
    """

    def __init__(
        self,
        url: URL,
        definition: Service,
        connections: tuple[TripleClient, ...],
        serialization: Serialization,
        messages: Mapping[DispatchKey, GrpcMessages],
        clients: ClientPool[TripleClient],
    ) -> None:
        """``messages`` tells how the values of each method of ``definition`` travel in ``serialization``, but for those ``url`` names a content type for."""
        if not url.get_parameter(RETURN_KEY, boolean, True) or not all(
            url.get_method_parameters(RETURN_KEY, boolean).values()
        ):
            raise ValueError("one-way calls require the dubbo protocol")
        self._url = url
        self._path = url.path or definition.interface
        self._serialization = serialization
        self._settings = settings = TripleSettings.from_url(transport_url(url))
        scheme = b"https" if url.get_parameter(SSL_ENABLED_KEY, boolean, False) else b"http"
        # Pseudo-header fields precede the others; :path follows them in each method's headers.
        self._pseudo: Headers = (
            (HttpHeader.METHOD, b"POST"),
            (HttpHeader.SCHEME, scheme),
            (HttpHeader.AUTHORITY, url.address.encode()),
        )
        # The fields after :path and content-type.
        self._fields: Headers = (
            (HttpHeader.TE, b"trailers"),
            (HttpHeader.USER_AGENT, _USER_AGENT),
            (GrpcHeader.ACCEPT_ENCODING, settings.compressors.accept_encoding),
            *(((GrpcHeader.ENCODING, settings.encoding),) if settings.compressor is not None else ()),
            *((name, url.parameters[key].encode()) for name, key in _PARAMETER_HEADERS if url.parameters.get(key)),
        )

        self._definition = definition
        self._media = url.get_parameter(TRI_CONTENT_TYPE_KEY, media_type, None)
        self._http1 = url.parameters.get(TRI_HTTP_VERSION_KEY) == "1.1"
        self._method_media = url.get_method_parameters(TRI_CONTENT_TYPE_KEY, media_type)
        self._formats: dict[tuple[DispatchKey, str], GrpcMethod | HttpMethod] = {}
        # Every method of the service, and the call of each that travels in the serialization of the reference:
        # those the reference names no content type for.
        self._keys = {method_key(definition, method.name, method): method for method in definition.methods}
        self._methods = {
            key: self._grpc_method(method, messages[key]) for key, method in self._keys.items() if key in messages
        }
        self._generic: tuple[GrpcMethod, JavaSerialization] | None = None
        self._timeouts = {
            method.name: method_timeout(url, method.name)
            for method in definition.methods
            if method.rpc_type is RpcType.UNARY
        }
        self._token = url.parameters.get(TOKEN_KEY)
        super().__init__(url, connections, clients)

    @property
    def url(self) -> URL:
        return self._url

    async def invoke(self, invocation: Invocation) -> Result:
        media = invocation.content_type or self._method_media.get(invocation.method, self._media)
        method: GrpcMethod | HttpMethod
        if media is not None:
            try:
                invocation = _checked(invocation, media)
            except ValueError as error:
                return Result(error=RpcError(Status.INVALID_ARGUMENT, str(error)))
        if self._http1 and (media is None or not is_http(media)):
            return Result(error=RpcError(Status.INVALID_ARGUMENT, "HTTP/1.1 requires a unary HTTP content type"))
        if invocation.generic is not None:
            if media not in (None, PROTO):
                return Result(error=RpcError(Status.INVALID_ARGUMENT, "generic calls use the legacy gRPC Wrapper"))
            try:
                method, serialization = self._generic_method()
                arguments = invoke_arguments(serialization, invocation.definition, invocation.arguments)
            except (ExtensionError, TypeError, ValueError) as error:
                # The cause of a plugin that cannot load tells what to install.
                reason = f"{error}: {error.__cause__}" if error.__cause__ is not None else str(error)
                message = f"cannot call {invocation.method} generically: {reason}"
                return Result(error=RpcError(Status.UNIMPLEMENTED, message))
            timeout = method_timeout(self._url, invocation.method)
        else:
            # A name that is a key itself has no overloads to tell apart.
            name = invocation.method
            key = name if name in self._keys else method_key(self._definition, name, invocation.definition)
            if key not in self._keys:
                return Result(error=RpcError(Status.UNIMPLEMENTED, f"the service has no method {invocation.method!r}"))
            arguments, timeout = invocation.arguments, self._timeouts.get(invocation.method)
            if media is None:
                method = self._methods[key]
            else:
                try:
                    method = self._selected(key, invocation.definition, media)
                except (TypeError, ValueError, ExtensionError) as error:
                    return Result(error=RpcError(Status.INVALID_ARGUMENT, str(error)))
        if self._closed:
            return Result(error=RpcError(Status.UNAVAILABLE, "the invoker is closed"))
        if TOKEN_KEY in invocation.attachments:
            return Result(error=RpcError(Status.INVALID_ARGUMENT, "the attachment token is the protocol's to set"))

        if self._token or invocation.generic is not None:
            # A copy: each attempt on another provider sends its own attachments.
            attachments = MultiDict(invocation.attachments)
            if self._token:
                attachments[TOKEN_KEY] = self._token
            if invocation.generic is not None:
                attachments[GENERIC_KEY] = invocation.generic
            invocation = attrs.evolve(invocation, arguments=arguments, attachments=attachments)

        self._calls.enter()
        # A unary call has a timeout; a streaming one runs until its stream exits.
        if timeout is not None:
            try:
                return await call_within(
                    timeout, invocation.method, method.call(self._select_client(), invocation, timeout)
                )
            finally:
                self._calls.leave()

        try:
            assert isinstance(method, GrpcMethod)
            result = await method.open(self._select_client(), invocation, on_exit=self._calls.leave)
        except BaseException:
            self._calls.leave()
            raise

        if result.error is not None:
            self._calls.leave()
        return result

    def _selected(self, key: DispatchKey, method: Method, media: str) -> GrpcMethod | HttpMethod:
        identity = (key, media)
        if identity in self._formats:
            return self._formats[identity]
        messages = messages_for(self._url, method, media, overloaded=not isinstance(key, str))
        selected: GrpcMethod | HttpMethod
        if is_http(media):
            headers = tuple(
                (k, v)
                for k, v in self._fields
                if k not in (HttpHeader.TE, GrpcHeader.ENCODING, GrpcHeader.ACCEPT_ENCODING)
            )
            selected = HttpMethod(
                f"/{self._path}/{method.name}".encode(), self._pseudo, headers, media, messages, self._settings
            )
        else:
            selected = self._grpc_method(method, messages, media)
        self._formats[identity] = selected
        return selected

    def _grpc_method(self, method: Method, messages: GrpcMessages, media: str | None = None) -> GrpcMethod:
        """Return the call of ``method`` of the service, its values travelling as ``messages``."""
        headers = (
            *self._pseudo,
            (HttpHeader.PATH, f"/{self._path}/{method.name}".encode()),
            (HttpHeader.CONTENT_TYPE, media_header(media) if media else content_type(messages.content_subtype)),
            *self._fields,
        )
        return GrpcMethod(method, headers, messages, self._settings, expected=media)

    def _generic_method(self) -> tuple[GrpcMethod, JavaSerialization]:
        """Return the call of ``$invoke`` and the format of Java objects of its values, made on the first generic call.

        Raises:
            ExtensionError: The format of Java objects it needs cannot be loaded.
            ValueError: That format carries no Java objects.
        """
        if self._generic is None:
            java = self._serialization
            if not isinstance(java, JavaSerialization):
                java = get_java_serialization(
                    self._url.update_parameters({SERIALIZATION_KEY: DEFAULT_JAVA_SERIALIZATION})
                )
            self._generic = self._grpc_method(GENERIC_INVOKE, grpc_messages(java, GENERIC_INVOKE)), java

        return self._generic


def _checked(invocation: Invocation, media: str) -> Invocation:
    """Reject conflicting user fields and write the selected media only once."""
    if not invocation.attachments:
        return invocation
    fields = MultiDict[str | bytes]()
    for key, value in invocation.attachments.items():
        if key.lower() == "content-type":
            if not isinstance(value, str) or parse_media(value) != media:
                raise ValueError("Content-Type attachment conflicts with the selected media type")
        elif is_http(media) and key.lower() == "accept":
            if not isinstance(value, str) or not accepts(value, media):
                raise ValueError("Accept excludes the selected media type")
        elif is_http(media) and key.lower() in ("host", "content-encoding"):
            raise ValueError(f"attachment key {key!r} is reserved")
        else:
            fields.add(key, value)
    return attrs.evolve(invocation, attachments=fields)
