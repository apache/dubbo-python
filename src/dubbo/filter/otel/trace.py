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

"""OpenTelemetry distributed tracing filters for Dubbo providers and consumers."""

from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from types import TracebackType
from typing import Any, Generic, TypeVar

import anyio
import attrs
from multidict import MultiDict

from dubbo.constants import GROUP_KEY, VERSION_KEY
from dubbo.exceptions import EndOfStream
from dubbo.filter.base import Filter
from dubbo.rpc.context import incoming
from dubbo.rpc.definition import RpcType
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.rpc.stream import BidiStream, ClientStream, ServerStream
from dubbo.url import URL
from dubbo.utils import require_optional_dependency
from dubbo.utils.net import split_address
from dubbo.utils.release import RELEASE

with require_optional_dependency("opentelemetry", extra="otel"):
    from opentelemetry import context as otel_context
    from opentelemetry import propagate, trace
    from opentelemetry.propagators import textmap
    from opentelemetry.trace import Span, SpanKind, StatusCode

__all__ = ["OtelClientTraceFilter", "OtelServerTraceFilter"]

_TRACER_NAME = "apache-dubbo"

_RPC_SYSTEM_KEY = "rpc.system"
_RPC_SYSTEM_DUBBO = "apache_dubbo"
_RPC_SERVICE_KEY = "rpc.service"
_RPC_METHOD_KEY = "rpc.method"
_DUBBO_GROUP_KEY = "dubbo.group"
_DUBBO_VERSION_KEY = "dubbo.version"
_SERVER_ADDRESS_KEY = "server.address"
_SERVER_PORT_KEY = "server.port"
_NETWORK_PEER_ADDRESS_KEY = "network.peer.address"
_NETWORK_PEER_PORT_KEY = "network.peer.port"

_CONSUMER_PROTOCOL = "consumer"

T_contra = TypeVar("T_contra", contravariant=True)
T_co = TypeVar("T_co", covariant=True)
R = TypeVar("R")


class _AttachmentGetter(textmap.Getter[Mapping[str, str | bytes]]):
    """Reads text attachments case-insensitively for OpenTelemetry context extraction."""

    def get(self, carrier: Mapping[str, str | bytes], key: str) -> list[str] | None:
        target = key.lower()
        values = [value for name, value in carrier.items() if name.lower() == target and isinstance(value, str)]
        return values or None

    def keys(self, carrier: Mapping[str, str | bytes]) -> list[str]:
        return list(dict.fromkeys(carrier.keys()))


class _AttachmentSetter(textmap.Setter[MultiDict[str | bytes]]):
    """Writes text attachments for OpenTelemetry context injection, replacing existing case-insensitive entries."""

    def set(self, carrier: MultiDict[str | bytes], key: str, value: str) -> None:
        _pop_case_insensitive(carrier, key)
        carrier[key] = value


_ATTACHMENT_GETTER = _AttachmentGetter()
_ATTACHMENT_SETTER = _AttachmentSetter()


class _OtelTraceFilter(Filter):
    """Shared setup for OpenTelemetry server and client tracing filters."""

    def __init__(self, url: URL) -> None:
        """Create a tracing filter configured from ``url``.

        Args:
            url: URL of the service, reference or provider attempt this filter
                runs around.
        """
        self._url = url
        self._group = url.parameters.get(GROUP_KEY) or None
        self._version = url.parameters.get(VERSION_KEY) or None
        self._tracer = trace.get_tracer(_TRACER_NAME, RELEASE)

    def _base_attributes(self, invocation: Invocation) -> dict[str, str | int]:
        attributes: dict[str, str | int] = {
            _RPC_SYSTEM_KEY: _RPC_SYSTEM_DUBBO,
            _RPC_SERVICE_KEY: invocation.interface,
            _RPC_METHOD_KEY: invocation.method,
        }
        if self._group is not None:
            attributes[_DUBBO_GROUP_KEY] = self._group
        if self._version is not None:
            attributes[_DUBBO_VERSION_KEY] = self._version

        return attributes


class OtelServerTraceFilter(_OtelTraceFilter):
    """Traces calls served by a provider as OpenTelemetry ``SERVER`` spans.

    Extracts the parent trace context from incoming call attachments with the
    configured global OpenTelemetry ``TextMapPropagator``, runs the downstream
    filter chain and handler inside the new span context, and records peer
    address attributes and errors on the span.
    """

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        """Trace one served call around ``call_next``.

        Args:
            call_next: Next invoker in the service filter chain.
            invocation: Incoming RPC invocation.

        Returns:
            The result returned by ``call_next``.
        """
        parent_context = propagate.get_global_textmap().extract(
            carrier=invocation.attachments, getter=_ATTACHMENT_GETTER
        )
        attributes = self._base_attributes(invocation)
        _add_peer_attributes(attributes)

        span = self._tracer.start_span(
            _span_name(invocation),
            context=parent_context,
            kind=SpanKind.SERVER,
            attributes=attributes,
        )
        token = otel_context.attach(trace.set_span_in_context(span, parent_context))
        try:
            result = await call_next(invocation)
        except anyio.get_cancelled_exc_class():
            _record_cancelled(span)
            raise
        except Exception as error:
            _record_error(span, error)
            raise
        else:
            if result.error is not None:
                _record_error(span, result.error)
            return result
        finally:
            otel_context.detach(token)
            span.end()


class OtelClientTraceFilter(_OtelTraceFilter):
    """Traces outgoing consumer calls as OpenTelemetry ``CLIENT`` spans.

    Works on both ``reference.filter`` (one span per logical call across
    retries) and ``reference.attempt-filter`` (one span per attempt on a
    specific provider, recording ``server.address`` and ``server.port``).

    Injects the span context into an isolated copy of the outgoing attachments
    with the global OpenTelemetry ``TextMapPropagator``, replacing any stale
    inherited propagation headers. For streaming calls, the span remains open
    until the returned stream's ``async with`` block exits; a returned stream
    that is never entered does not end its span.
    """

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        """Trace one outgoing call or attempt around ``call_next``.

        Args:
            call_next: Next invoker in the reference or attempt filter chain.
            invocation: Outgoing RPC invocation.

        Returns:
            The result returned by ``call_next``, wrapping the stream value of
            a started streaming call so the span ends when the stream exits.
        """
        attributes = self._base_attributes(invocation)
        if self._url.protocol != _CONSUMER_PROTOCOL and self._url.host is not None:
            attributes[_SERVER_ADDRESS_KEY] = self._url.host
            if self._url.port is not None:
                attributes[_SERVER_PORT_KEY] = self._url.port

        span = self._tracer.start_span(
            _span_name(invocation),
            kind=SpanKind.CLIENT,
            attributes=attributes,
        )
        span_context = trace.set_span_in_context(span)
        propagator = propagate.get_global_textmap()
        attachments = _prepare_outgoing_attachments(invocation.attachments, propagator)
        propagator.inject(carrier=attachments, context=span_context, setter=_ATTACHMENT_SETTER)
        traced = attrs.evolve(invocation, attachments=attachments)

        handed_off = False
        token = otel_context.attach(span_context)
        try:
            result = await call_next(traced)
        except anyio.get_cancelled_exc_class():
            _record_cancelled(span)
            raise
        except Exception as error:
            _record_error(span, error)
            raise
        else:
            if result.error is not None:
                _record_error(span, result.error)
                return result

            if invocation.definition.rpc_type is not RpcType.UNARY:
                wrapped = _wrap_stream(result.value, span)
                handed_off = True
                return attrs.evolve(result, value=wrapped)

            return result
        finally:
            otel_context.detach(token)
            if not handed_off:
                span.end()


class _TracedStreamBase:
    """Ends a client span when a streaming call finishes, fails or is cancelled."""

    def __init__(self, stream: Any, span: Span) -> None:
        self._stream = stream
        self._span = span
        self._ended = False
        self._failed = False

    @property
    def response_attachments(self) -> Mapping[str, str | bytes]:
        return self._stream.response_attachments

    async def __aenter__(self) -> Any:
        try:
            await self._stream.__aenter__()
        except anyio.get_cancelled_exc_class():
            self._finish(cancelled=True)
            raise
        except Exception as error:
            self._finish(error=error)
            raise

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        cancelled_cls = anyio.get_cancelled_exc_class()
        try:
            await self._stream.__aexit__(exc_type, exc, traceback)
        except cancelled_cls:
            self._finish(cancelled=True)
            raise
        except Exception as error:
            self._finish(error=error)
            raise
        else:
            if isinstance(exc, cancelled_cls):
                self._finish(cancelled=True)
            elif isinstance(exc, Exception):
                self._finish(error=exc)
            else:
                self._finish()

    async def _call(self, operation: Callable[[], Awaitable[R]], *, ignore_eos: bool = False) -> R:
        try:
            return await operation()
        except EndOfStream:
            if ignore_eos:
                raise
            self._record(cancelled=False, error=EndOfStream())
            raise
        except anyio.get_cancelled_exc_class():
            self._record(cancelled=True)
            raise
        except Exception as error:
            self._record(error=error)
            raise

    def _record(self, *, error: Exception | None = None, cancelled: bool = False) -> None:
        if self._failed:
            return
        if cancelled:
            self._failed = True
            _record_cancelled(self._span)
        elif error is not None:
            self._failed = True
            _record_error(self._span, error)

    def _finish(self, *, error: Exception | None = None, cancelled: bool = False) -> None:
        if self._ended:
            return
        self._record(error=error, cancelled=cancelled)
        self._ended = True
        self._span.end()


class _TracedServerStream(_TracedStreamBase, ServerStream[T_co], Generic[T_co]):
    async def receive(self) -> T_co:
        return await self._call(self._stream.receive, ignore_eos=True)


class _TracedClientStream(_TracedStreamBase, ClientStream[T_contra, T_co], Generic[T_contra, T_co]):
    async def send(self, message: T_contra) -> None:
        await self._call(lambda: self._stream.send(message))

    async def end(self) -> None:
        await self._call(self._stream.end)

    async def receive(self) -> T_co:
        return await self._call(self._stream.receive, ignore_eos=True)


class _TracedBidiStream(_TracedStreamBase, BidiStream[T_contra, T_co], Generic[T_contra, T_co]):
    async def send(self, message: T_contra) -> None:
        await self._call(lambda: self._stream.send(message))

    async def end(self) -> None:
        await self._call(self._stream.end)

    async def receive(self) -> T_co:
        return await self._call(self._stream.receive, ignore_eos=True)


def _wrap_stream(
    stream: ServerStream[Any] | ClientStream[Any, Any] | BidiStream[Any, Any], span: Span
) -> ServerStream[Any] | ClientStream[Any, Any] | BidiStream[Any, Any]:
    if isinstance(stream, BidiStream):
        return _TracedBidiStream(stream, span)
    if isinstance(stream, ClientStream):
        return _TracedClientStream(stream, span)
    return _TracedServerStream(stream, span)


def _span_name(invocation: Invocation) -> str:
    return f"{invocation.interface}/{invocation.method}"


def _add_peer_attributes(attributes: dict[str, str | int]) -> None:
    peer = incoming().peer
    if peer is None:
        return

    host, port = split_address(peer)
    if host:
        attributes[_NETWORK_PEER_ADDRESS_KEY] = host
    if port is not None and port.isdigit():
        attributes[_NETWORK_PEER_PORT_KEY] = int(port)


def _prepare_outgoing_attachments(
    attachments: MutableMapping[str, str | bytes], propagator: textmap.TextMapPropagator
) -> MultiDict[str | bytes]:
    copied: MultiDict[str | bytes] = MultiDict(attachments)
    for field in propagator.fields:
        _pop_case_insensitive(copied, field)

    return copied


def _pop_case_insensitive(mapping: MultiDict[str | bytes], key: str) -> None:
    target = key.lower()
    for existing in [name for name in mapping if name.lower() == target]:
        mapping.popall(existing, None)


def _record_error(span: Span, error: Exception) -> None:
    span.record_exception(error)
    span.set_status(StatusCode.ERROR, str(error))


def _record_cancelled(span: Span) -> None:
    span.set_status(StatusCode.ERROR, "cancelled")
