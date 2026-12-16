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

from collections.abc import Awaitable, Callable, Mapping
from types import TracebackType
from typing import Any, Generic, TypeVar

import anyio
import attrs
from multidict import MultiDict

from dubbo.constants import GROUP_KEY, VERSION_KEY
from dubbo.exceptions import EndOfStream
from dubbo.filter.base import Filter
from dubbo.rpc.definition import RpcType
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.rpc.stream import BidiStream, ClientStream, ServerStream
from dubbo.url import URL
from dubbo.utils import require_optional_dependency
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
_NET_PEER_NAME_KEY = "net.peer.name"
_NET_PEER_PORT_KEY = "net.peer.port"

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
        target = key.lower()
        for existing in [name for name in carrier if name.lower() == target]:
            carrier.popall(existing, None)
        carrier[key] = value


_ATTACHMENT_GETTER = _AttachmentGetter()
_ATTACHMENT_SETTER = _AttachmentSetter()


class _OtelTraceFilter(Filter):
    """Shared setup for OpenTelemetry server and client tracing filters."""

    def __init__(self, url: URL) -> None:
        """Create a tracing filter configured from ``url``.

        Args:
            url: URL of the service or provider attempt this filter runs around.
        """
        attributes: dict[str, str | int] = {
            _RPC_SYSTEM_KEY: _RPC_SYSTEM_DUBBO,
            _RPC_SERVICE_KEY: url.path,
        }
        if group := url.parameters.get(GROUP_KEY):
            attributes[_DUBBO_GROUP_KEY] = group
        if version := url.parameters.get(VERSION_KEY):
            attributes[_DUBBO_VERSION_KEY] = version

        self._attributes = attributes
        self._tracer = trace.get_tracer(_TRACER_NAME, RELEASE)


class OtelServerTraceFilter(_OtelTraceFilter):
    """Traces calls served by a provider as OpenTelemetry ``SERVER`` spans.

    Extracts the parent trace context from incoming call attachments with the
    configured global OpenTelemetry ``TextMapPropagator``, runs the downstream
    filter chain and handler inside the new span context, and records call
    errors and cancellations on the span.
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
        attributes = {**self._attributes, _RPC_METHOD_KEY: invocation.method}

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
    """Traces each outgoing provider attempt as an OpenTelemetry ``CLIENT`` span.

    Records ``net.peer.name`` and ``net.peer.port`` from the provider URL and
    injects the span context into an isolated copy of the outgoing attachments
    with the global OpenTelemetry ``TextMapPropagator``. For streaming calls,
    the span remains open until the returned stream's ``async with`` block
    exits; a returned stream that is never entered does not end its span.
    """

    def __init__(self, url: URL) -> None:
        """Create a client tracing filter for attempts to ``url``.

        Args:
            url: Provider URL this attempt filter runs around.
        """
        super().__init__(url)
        if url.host is not None:
            self._attributes[_NET_PEER_NAME_KEY] = url.host
        if url.port is not None:
            self._attributes[_NET_PEER_PORT_KEY] = url.port

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        """Trace one outgoing provider attempt around ``call_next``.

        Args:
            call_next: Next invoker in the attempt filter chain.
            invocation: Outgoing RPC invocation.

        Returns:
            The result returned by ``call_next``, wrapping the stream value of
            a started streaming call so the span ends when the stream exits.
        """
        attributes = {**self._attributes, _RPC_METHOD_KEY: invocation.method}

        span = self._tracer.start_span(
            _span_name(invocation),
            kind=SpanKind.CLIENT,
            attributes=attributes,
        )
        span_context = trace.set_span_in_context(span)
        attachments: MultiDict[str | bytes] = MultiDict(invocation.attachments)
        propagate.get_global_textmap().inject(carrier=attachments, context=span_context, setter=_ATTACHMENT_SETTER)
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


class _TracedStreamBase(Generic[T_co]):
    """Ends a client span when a streaming call finishes, fails or is cancelled."""

    def __init__(self, stream: Any, span: Span) -> None:
        self._stream = stream
        self._span = span
        self._failed = False

    @property
    def response_attachments(self) -> Mapping[str, str | bytes]:
        return self._stream.response_attachments

    async def receive(self) -> T_co:
        try:
            return await self._stream.receive()
        except EndOfStream:
            raise
        except anyio.get_cancelled_exc_class():
            self._record(cancelled=True)
            raise
        except Exception as error:
            self._record(error=error)
            raise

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

    async def _call(self, operation: Callable[[], Awaitable[R]]) -> R:
        try:
            return await operation()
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
        self._record(error=error, cancelled=cancelled)
        self._span.end()


class _TracedSendStream(_TracedStreamBase[T_co], Generic[T_contra, T_co]):
    """Adds traced ``send`` and ``end`` methods on top of `_TracedStreamBase`."""

    async def send(self, message: T_contra) -> None:
        await self._call(lambda: self._stream.send(message))

    async def end(self) -> None:
        await self._call(self._stream.end)


class _TracedServerStream(_TracedStreamBase[T_co], ServerStream[T_co], Generic[T_co]):
    pass


class _TracedClientStream(_TracedSendStream[T_contra, T_co], ClientStream[T_contra, T_co]):
    pass


class _TracedBidiStream(_TracedSendStream[T_contra, T_co], BidiStream[T_contra, T_co]):
    pass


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


def _record_error(span: Span, error: Exception) -> None:
    span.record_exception(error)
    span.set_status(StatusCode.ERROR, str(error))


def _record_cancelled(span: Span) -> None:
    span.set_status(StatusCode.ERROR, "cancelled")
