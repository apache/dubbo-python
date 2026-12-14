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

import asyncio
import logging
import math
from functools import partial
from typing import Any, Self, cast

import anyio
import attrs

from dubbo.constants import (
    ACCEPTS_KEY,
    DEFAULT_MAX_CONCURRENT_CALLS,
    DEFAULT_SHUTWAIT,
    DUBBO_VERSION,
    DUBBO_VERSION_KEY,
    GROUP_KEY,
    MAX_CONCURRENT_CALLS_KEY,
    PATH_KEY,
    SERIALIZATION_IDS,
    SERIALIZATION_KEY,
    SHUTWAIT_KEY,
    TIMEOUT_KEY,
)
from dubbo.exceptions import RemoteError, RpcError, Status
from dubbo.extension import Resource
from dubbo.protocol.generic import builtin_methods
from dubbo.protocol.java import java_exception
from dubbo.protocol.served import ServedService
from dubbo.rpc.context import serving
from dubbo.rpc.definition import Method, RpcType, Service
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.serialization import JavaSerialization
from dubbo.transport.http.h1.aio.server import first_bytes_timeouts
from dubbo.transport.listener import SharedPort, abort_handshakes, create_listener, stop_listening
from dubbo.transport.tls import get_ssl_context, ssl_handshake_timeout
from dubbo.url import SERVICE_PAYLOAD, SHARED_PORT, URL
from dubbo.utils import release_shield, wait_then_cancel
from dubbo.utils.converters import milliseconds

from .body import (
    DubboMessages,
    RequestHead,
    ResponseCodec,
    ResponseStatus,
    read_request_head,
    supports_response_attachments,
    to_attachments,
)
from .connection import FLAG_REQUEST, FLAG_TWO_WAY, SERIALIZATION_MASK, ConnectionSettings, DubboConnection, EventBodies

__all__ = ["DubboServer"]

_logger = logging.getLogger(__name__)

# A service is found by its path, group and version.
_ServiceKey = tuple[str, str, str]
# A method is found by its interface, the version of its service, its name and its descriptor, whatever the group.
_MethodKey = tuple[str, str, str, str]


@attrs.define(frozen=True, kw_only=True)
class _Exported:
    service: ServedService
    payload: int | None
    # The definition and the codec of each method, by name, and what serves its calls.
    methods: dict[tuple[str, str], tuple[Method, DubboMessages, Invoke]]


@attrs.define(kw_only=True, eq=False)
class _Call:
    """One call the server serves: running while its handler executes, then answering until its response is written.

    Attributes:
        connection: The connection of its caller.
        request_id: The id its response carries.
        two_way: Whether its caller waits for a response.
        task: The task that serves it.
        running: Whether its handler has yet to return; a running call
            takes one of the ``max-concurrent-calls``.
        scope: Cancels its handler; set while a two-way call runs.
        response: The status and the body that answer it, once known.
        answered: Whether a response was written.
    """

    connection: DubboConnection
    request_id: int
    two_way: bool
    task: asyncio.Task[None] | None = None
    running: bool = True
    scope: anyio.CancelScope | None = None
    response: tuple[int, bytes] | None = None
    answered: bool = False


@attrs.define(frozen=True, kw_only=True)
class _Request:
    """A request read to the end, for an exported service."""

    head: RequestHead
    arguments: tuple[Any, ...]
    attachments: dict[str, Any]
    exported: _Exported


class DubboServer(Resource):
    """Serves the services exported on one address, finding each request's by path, group and version.

    Entering it starts listening; closing it stops listening and serving
    new calls, waits for the running ones as long as ``shutwait``, ten
    seconds when absent, cancels the rest and closes the connections. A
    connection that cannot write stops reading. With TLS, each handshake
    may take the milliseconds of ``ssl-handshake-timeout``, 10000 when
    absent.

    A two-way call runs for the milliseconds of its ``timeout`` attachment,
    or until its caller leaves; then its handler is cancelled as AnyIO
    cancels, so that what it shields from cancellation finishes first, and a
    call past its timeout is answered with ``SERVER_TIMEOUT``. One cancelled
    as its service or the server stops is answered at once: with its
    response if its handler has returned, else with ``CHANNEL_INACTIVE``,
    so that its caller tries another provider. A request for no exported service or
    method, or whose parameter descriptor matches none, is answered with
    ``SERVICE_NOT_FOUND``; one without the two-way flag gets no response. A
    request beyond the ``max-concurrent-calls`` whose handlers run at once,
    200 when absent and any number for 0, is answered with
    ``SERVER_THREADPOOL_EXHAUSTED_ERROR``; a call that waits for its
    connection to take its response is not among them. Each service also serves the
    `dubbo.protocol.generic.builtin_methods`, such as ``$echo``. A request
    that has not arrived whole ``request-header-timeout`` after its first
    byte, 10 seconds when absent and never for 0, closes its connection. The services
    of one path and version in several groups may declare a method of one
    descriptor with other Python types only if they decode alike.

    Whatever a handler raises is answered with an exception, as
    `dubbo.protocol.java.java_exception` names it; the statuses other than
    OK stand for failures of the server itself. A call that ends with an
    `RpcError` of ``UNAVAILABLE``, as a filter refuses one beyond its limit,
    is answered with ``SERVER_THREADPOOL_EXHAUSTED_ERROR`` too, which
    callers retry on another provider. An invoker that raises
    instead of returning a result is answered with ``SERVICE_ERROR`` and the
    type and message of what it raised.

    Raises:
        ValueError: The URL has no host, or a setting is invalid.
        OSError: A TLS file cannot be read.
    """

    def __init__(self, url: URL, serialization: JavaSerialization, serialization_id: int) -> None:
        if url.host is None:
            raise ValueError(f"a Dubbo server needs a host to listen on: {url}")

        self._host = url.host
        self._port = url.port or 0
        self._shared = cast(SharedPort | None, url.attributes.get(SHARED_PORT))
        self.shutwait = url.get_parameter(SHUTWAIT_KEY, milliseconds, DEFAULT_SHUTWAIT)
        self._settings = ConnectionSettings.from_url(url)
        # A request has as long to arrive as the head of an HTTP request on the same port.
        _, self._header_timeout = first_bytes_timeouts(url)
        self._ssl_context = get_ssl_context(url, server=True)
        self._ssl_handshake_timeout = ssl_handshake_timeout(url)
        self._call_limit = _max_concurrent_calls(url)
        self._accepts = url.get_parameter(ACCEPTS_KEY, int, 0)
        if self._accepts < 0:
            raise ValueError("accepts must be non-negative")
        self._serialization = serialization
        self._serialization_id = serialization_id
        self._responses = ResponseCodec(serialization)
        self._events = EventBodies.from_serialization(serialization)
        self._late = self._responses.encode_message("the call ran out of the time its caller gave it")
        self._stopped = self._responses.encode_message("the provider stopped serving the call")
        self._services: dict[_ServiceKey, _Exported] = {}
        # The codec that reads the arguments of each method, shared by the groups that export it, as the group follows them.
        self._methods: dict[_MethodKey, DubboMessages] = {}
        self._connections: set[DubboConnection] = set()
        # The calls being served, and how many of them are running.
        self._calls: set[_Call] = set()
        self._running = 0
        self._listener: asyncio.Server | None = None
        # Set once closing begins; a connection made from then on is closed at once.
        self._closing = False
        self._address: tuple[str, int] | None = None

    @property
    def address(self) -> tuple[str, int]:
        if self._address is None:
            raise RuntimeError("the Dubbo server is not listening")
        return self._address

    def add(self, service: ServedService, definition: Service) -> None:
        """Start serving the methods of ``definition`` with ``service``, found by its exported path ``service.path``.

        Raises:
            TypeError: A method is not unary, or the serialization cannot
                carry it.
            ValueError: Another service is exported with the same path,
                group and version, or with the same path and version
                and a method of the same name and descriptor but other
                Python parameter types.
        """
        interface = definition.interface
        key = (service.path, service.group, service.version)
        if key in self._services:
            raise ValueError(f"{service.key} is already exported on {self._host}:{self._port}")

        methods: dict[tuple[str, str], tuple[Method, DubboMessages, Invoke]] = {}
        for method in definition.methods:
            if method.rpc_type is not RpcType.UNARY:
                raise TypeError(f"Dubbo carries unary calls, but {method.name} is {method.rpc_type.value}")
            codec = DubboMessages(self._responses, interface, service.version, method)
            shared = self._methods.get((interface, service.version, method.name, codec.descriptor))
            if shared is not None and shared.parameter_types != codec.parameter_types:
                raise ValueError(
                    f"{interface}.{method.name}({codec.descriptor}) is exported elsewhere with other parameter types"
                )
            if (method.name, codec.descriptor) in methods:
                raise TypeError(f"duplicate Java signature {method.name}({codec.descriptor})")
            methods[method.name, codec.descriptor] = (method, codec, service.invoker.invoke)
        for method, serve in builtin_methods(definition, service.invoker.invoke, self._serialization):
            codec = DubboMessages(self._responses, interface, service.version, method)
            methods[method.name, codec.descriptor] = (method, codec, serve)

        payload = cast(int | None, service.invoker.url.attributes.get(SERVICE_PAYLOAD))
        self._services[key] = _Exported(service=service, methods=methods, payload=payload)
        self._index()

    def remove(self, service: ServedService) -> None:
        """Stop serving ``service``; its new calls are answered with ``SERVICE_NOT_FOUND``."""
        self._services = {key: exported for key, exported in self._services.items() if exported.service is not service}
        self._index()

    def check(self, url: URL) -> None:
        """Check that ``url`` asks for the serialization and the settings this server runs with.

        Raises:
            ValueError: The serialization, a connection setting or
                ``max-concurrent-calls`` differs.
        """
        asked = (SERIALIZATION_IDS.get(url.parameters.get(SERIALIZATION_KEY, "")), ConnectionSettings.from_url(url))
        if (*asked, _max_concurrent_calls(url), url.get_parameter(ACCEPTS_KEY, int, 0)) != (
            self._serialization_id,
            self._settings,
            self._call_limit,
            self._accepts,
        ):
            raise ValueError(
                f"the Dubbo server at {self._host}:{self.address[1]} runs with another serialization or settings"
            )

    def announce_shutdown(self) -> None:
        """Tell every connected consumer that the server stops taking calls, while serving on."""
        for connection in tuple(self._connections):
            connection.announce_shutdown()

    async def aclose(self) -> None:
        listener, self._listener = self._listener, None
        if self._closing or (listener is None and self._shared is None):
            return

        self._closing = True
        if self._shared is not None:
            self._shared.dubbo = None
        if listener is not None:
            stop_listening(listener)
        # Calls that arrive from now on find no service, so that their callers try another provider.
        self._services, self._methods = {}, {}
        try:
            await wait_then_cancel({call.task for call in self._calls if call.task is not None}, self.shutwait)
            async with anyio.create_task_group() as closing:
                for connection in tuple(self._connections):
                    closing.start_soon(connection.aclose)
        except BaseException:
            # Cancelled: the connections still open close at once.
            for connection in tuple(self._connections):
                connection.abort()
            raise
        finally:
            if listener is not None:
                abort_handshakes(listener)
                with release_shield():
                    await listener.wait_closed()

    async def __aenter__(self) -> Self:
        if self._shared is not None:
            if self._shared.address is None:
                raise ValueError("a shared port requires the asyncio Triple listener")
            self._address = self._shared.address
            self._shared.dubbo = self._create_connection
            return self
        listener, address = await create_listener(
            self._create_connection,
            self._host,
            self._port,
            self._ssl_context,
            self._ssl_handshake_timeout,
            keep_alive=self._settings.keep_alive,
        )
        try:
            await listener.start_serving()
        except BaseException:
            # No one owns the server until it has started, so a start that fails closes its listener.
            listener.close()
            raise

        self._listener, self._address = listener, address
        return self

    def _index(self) -> None:
        methods: dict[_MethodKey, DubboMessages] = {}
        for (_, _, version), exported in self._services.items():
            for (name, descriptor), (_, codec, _) in exported.methods.items():
                methods.setdefault((exported.service.interface, version, name, descriptor), codec)
        self._methods = methods

    def _create_connection(self) -> DubboConnection:
        return DubboConnection(
            on_frame=self._receive,
            on_connected=self._connected,
            on_closed=self._connection_closed,
            serialization_id=self._serialization_id,
            events=self._events,
            heartbeat=None,
            idle_timeout=self._settings.idle_timeout,
            header_timeout=self._header_timeout,
            max_body=self._settings.max_body,
            pause_reading=True,
        )

    def _connected(self, connection: DubboConnection) -> None:
        # The listener may have accepted a connection just before it closed, whose protocol is made only after.
        if self._closing or (self._accepts and len(self._connections) >= self._accepts):
            connection.close()
        else:
            self._connections.add(connection)
            if self._shared is not None:
                self._shared.dubbo_connections = len(self._connections)

    def _connection_closed(self, connection: DubboConnection) -> None:
        self._connections.discard(connection)
        if self._shared is not None:
            self._shared.dubbo_connections = len(self._connections)
        # No one waits for the answers of a caller that left, so its running calls end and free their places.
        for call in tuple(self._calls):
            if call.connection is connection and call.scope is not None:
                call.scope.cancel()

    def _receive(
        self, connection: DubboConnection, flags: int, status: int, request_id: int, body: bytes | None
    ) -> None:
        # A server takes requests alone, and a request too large to receive closes the connection.
        if not flags & FLAG_REQUEST or body is None:
            return

        two_way = bool(flags & FLAG_TWO_WAY)
        received = flags & SERIALIZATION_MASK
        if received != self._serialization_id:
            message = (
                f"the request is in {_serialization_name(received)}, "
                f"but this server reads {_serialization_name(self._serialization_id)}"
            )
            self._fail(connection, two_way, request_id, ResponseStatus.SERIALIZATION_ERROR, message)
            return
        if self._call_limit and self._running >= self._call_limit:
            message = f"the server runs {self._call_limit} calls at once, its most"
            self._fail(connection, two_way, request_id, ResponseStatus.SERVER_THREADPOOL_EXHAUSTED_ERROR, message)
            return

        try:
            request = self._read(body)
        except ValueError as error:
            # At debug, as a peer that keeps sending such requests would flood a higher level.
            _logger.debug("Cannot read a request from %s: %s; it is answered with BAD_REQUEST", connection.peer, error)
            self._fail(connection, two_way, request_id, ResponseStatus.BAD_REQUEST, f"cannot read the request: {error}")
            return
        except _NotFound as error:
            self._fail(connection, two_way, request_id, ResponseStatus.SERVICE_NOT_FOUND, str(error))
            return

        # The call counts as running before its task exists, so that every call has an owner whatever the task does.
        loop = asyncio.get_running_loop()
        call = _Call(connection=connection, request_id=request_id, two_way=two_way)
        self._calls.add(call)
        self._running += 1
        if two_way:
            timeout = _timeout(request.attachments.get(TIMEOUT_KEY))
            deadline = math.inf if timeout is None else loop.time() + timeout
            serving = self._serve(call, request, deadline)
        else:
            serving = self._serve_oneway(call, request)
        task = call.task = loop.create_task(serving)
        # An eager task factory may already have run the call to completion inside create_task.
        if task.done():
            self._ended(call, task)
        else:
            task.add_done_callback(partial(self._ended, call))
        request.exported.service.track(task)

    def _read(self, body: bytes) -> _Request:
        """Return the request ``body`` holds, reading its arguments as the parameters of the method it names.

        Raises:
            ValueError: The body holds no request, or no arguments of those
                parameters.
            _NotFound: No exported service or method matches the request.
        """
        reader = self._serialization.reader(body)
        head = read_request_head(reader)
        codec = self._methods.get((head.interface, head.version, head.method, head.descriptor))
        if codec is None:
            raise _NotFound(
                f"no exported method matches {head.interface}.{head.method}({head.descriptor}) "
                f"(version {head.version!r})"
            )
        arguments, attachments = codec.read_arguments(reader)

        # The head names the interface; the path attachment names the exported service, which a context path may
        # make differ from it.
        group = attachments.get(GROUP_KEY) or ""
        path = attachments.get(PATH_KEY) or head.interface
        if not isinstance(group, str) or not isinstance(path, str):
            raise ValueError(f"the attachments {GROUP_KEY} and {PATH_KEY} must be text")
        exported = self._services.get((path, group, head.version))
        if exported is None or exported.service.interface != head.interface:
            raise _NotFound(f"no exported service matches {path} (group {group!r}, version {head.version!r})")
        if exported.payload is not None and len(body) > exported.payload:
            raise ValueError(f"request exceeds the service payload limit of {exported.payload} bytes")
        # The codec read the arguments for any group; the method of this group must take them too.
        method = exported.methods.get((head.method, head.descriptor))
        if method is None:
            raise _NotFound(
                f"{path} (group {group!r}, version {head.version!r}) has no method {head.method}({head.descriptor})"
            )

        return _Request(head=head, arguments=arguments, attachments=attachments, exported=exported)

    async def _serve(self, call: _Call, request: _Request, deadline: float) -> None:
        """Run ``request`` and answer it, as the two-way ``call`` that ends at ``deadline``."""
        connection = call.connection
        # 1. Run the handler in a scope that ends at its deadline or when its caller leaves, so that its shields hold.
        # The scope is made in the task: outside one, AnyIO may not tell which event loop runs.
        try:
            with anyio.CancelScope(deadline=deadline) as scope:
                call.scope = scope
                result = await self._outcome(connection, request)
        finally:
            self._leave(call)

        # 2. Past its timeout; a caller that left waits for no answer.
        if scope.cancelled_caught:
            if connection in self._connections:
                self._answer(call, ResponseStatus.SERVER_TIMEOUT, self._late)
            return

        # 3. Answer once the connection takes the response.
        status, body = self._respond(request, result)
        limit = request.exported.payload
        if limit is not None and len(body) > limit:
            status = ResponseStatus.BAD_RESPONSE
            body = self._responses.encode_message(f"response exceeds the service payload limit of {limit} bytes")
        call.response = status, body
        await connection.wait_writable()
        self._answer(call, status, body)

    async def _serve_oneway(self, call: _Call, request: _Request) -> None:
        """Run ``request``, as the one-way ``call``, which no one waits to be answered."""
        try:
            await self._outcome(call.connection, request)
        finally:
            self._leave(call)

    def _leave(self, call: _Call) -> None:
        """Take ``call`` out of the running ones, as its handler has returned or never will."""
        # Done as the handler returns: the done callback of its task may run only after the next requests are read.
        if call.running:
            call.running, call.scope = False, None
            self._running -= 1

    def _answer(self, call: _Call, status: int, body: bytes) -> None:
        call.answered = True
        try:
            call.connection.write_frame(0, status, call.request_id, body)
        except ValueError as error:
            message = self._responses.encode_message(str(error))
            call.connection.write_frame(0, ResponseStatus.BAD_RESPONSE, call.request_id, message)

    def _ended(self, call: _Call, task: asyncio.Task[None]) -> None:
        """Forget ``call``, whose task has ended, answering it if the task was cancelled before it did."""
        self._calls.discard(call)
        # A task cancelled before it started never ran the handler.
        self._leave(call)
        # Cancelled as its service or the server stops: its caller gets the response it waited to write, or learns
        # at once to try another provider.
        if call.two_way and not call.answered and task.cancelled():
            status, body = call.response or (ResponseStatus.CHANNEL_INACTIVE, self._stopped)
            self._answer(call, status, body)

    async def _outcome(self, connection: DubboConnection, request: _Request) -> Result | Exception:
        """Return the result of running the method ``request`` names, or the exception it raised instead."""
        try:
            method, _, invoke = request.exported.methods[request.head.method, request.head.descriptor]
            attachments = to_attachments(request.attachments)
            invocation = Invocation(
                interface=request.head.interface,
                method=request.head.method,
                arguments=request.arguments,
                attachments=attachments,
                definition=method,
            )
            with serving(attachments, peer=connection.peer):
                return await invoke(invocation)
        except Exception as error:
            if not isinstance(error, RpcError):
                _logger.exception(
                    "Serving %s.%s raised instead of returning a result; its caller receives the error",
                    request.head.interface,
                    request.head.method,
                )
            return error

    def _respond(self, request: _Request, result: Result | Exception) -> tuple[int, bytes]:
        """Return the status and the body of the response to ``request``, which ended with ``result``."""
        if isinstance(result, Exception):
            return ResponseStatus.SERVICE_ERROR, self._responses.encode_message(f"{type(result).__name__}: {result}")

        error = result.error
        # Refused, as a filter refuses a call beyond its limit: the caller tries another provider.
        if isinstance(error, RpcError) and not isinstance(error, RemoteError) and error.status is Status.UNAVAILABLE:
            return ResponseStatus.SERVER_THREADPOOL_EXHAUSTED_ERROR, self._responses.encode_message(error.message)

        attachments = self._attachments(request.head, result.attachments)
        try:
            if result.error is not None:
                exception = java_exception(self._serialization, result.error)
                return ResponseStatus.OK, self._responses.encode_exception(exception, attachments)
            _, codec, _ = request.exported.methods[request.head.method, request.head.descriptor]
            return ResponseStatus.OK, codec.encode_value(result.value, attachments)
        except (TypeError, ValueError) as encode_error:
            head = request.head
            _logger.warning(
                "Cannot encode the response of %s.%s: %s; its caller receives BAD_RESPONSE",
                head.interface,
                head.method,
                encode_error,
            )
            return ResponseStatus.BAD_RESPONSE, self._responses.encode_message(
                f"cannot encode the response: {encode_error}"
            )

    def _attachments(self, head: RequestHead, attachments: Any) -> dict[str, Any] | None:
        """Return the attachments a response to ``head`` carries, or ``None`` when its consumer reads none."""
        if not supports_response_attachments(head.dubbo_version):
            return None
        return {**attachments, DUBBO_VERSION_KEY: DUBBO_VERSION}

    def _fail(self, connection: DubboConnection, two_way: bool, request_id: int, status: int, message: str) -> None:
        if two_way:
            connection.write_frame(0, status, request_id, self._responses.encode_message(message))


def _max_concurrent_calls(url: URL) -> int:
    """Return the calls a server of ``url`` runs at once, from ``max-concurrent-calls``; 200 when absent, 0 for any number.

    Raises:
        ValueError: The parameter is negative.
    """
    limit = url.get_parameter(MAX_CONCURRENT_CALLS_KEY, int, DEFAULT_MAX_CONCURRENT_CALLS)
    if limit < 0:
        raise ValueError(f"{MAX_CONCURRENT_CALLS_KEY} must not be negative")
    return limit


def _timeout(value: object) -> float | None:
    """Return the seconds the ``timeout`` attachment ``value`` gives a call, or ``None`` for no positive whole milliseconds."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    try:
        seconds = milliseconds(value)
    except (ValueError, OverflowError):
        return None
    return seconds or None


def _serialization_name(serialization_id: int) -> str:
    """Return the name of the serialization ``serialization_id`` stands for, with the id."""
    names = [name for name, value in SERIALIZATION_IDS.items() if value == serialization_id]
    return f"{names[0]} ({serialization_id})" if names else f"serialization {serialization_id}"


class _NotFound(Exception):
    """No exported service or method matches a request."""
