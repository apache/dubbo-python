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

"""A TCP connection that carries Dubbo frames.

It is an asyncio protocol: the I/O layer that AnyIO does not cover.
"""

import asyncio
import itertools
import logging
import math
import struct
from collections.abc import Callable
from typing import Any, Self, cast

import anyio
import attrs

from dubbo.constants import (
    CONNECT_TIMEOUT_KEY,
    DEFAULT_CONNECT_TIMEOUT,
    DEFAULT_HEARTBEAT,
    DEFAULT_PAYLOAD,
    DUBBO_MAGIC,
    HEARTBEAT_KEY,
    HEARTBEAT_TIMEOUT_KEY,
    KEEP_ALIVE_KEY,
    PAYLOAD_KEY,
)
from dubbo.serialization import JavaSerialization
from dubbo.transport.tls import TLS_KEYS
from dubbo.url import SSL_CONTEXT, TLS_KEY_PASSWORD, URL
from dubbo.utils import close_then_abort
from dubbo.utils.converters import boolean, milliseconds
from dubbo.utils.net import READ_BUFFER_SIZE, format_address, read_buffer

__all__ = [
    "FLAG_REQUEST",
    "FLAG_TWO_WAY",
    "SERIALIZATION_MASK",
    "ConnectionSettings",
    "DubboConnection",
    "EventBodies",
    "next_request_id",
]

_logger = logging.getLogger(__name__)

# Magic, flags with the serialization id, status, request id and body length.
_HEADER = struct.Struct(">HBBqI")
FLAG_REQUEST = 0x80
FLAG_TWO_WAY = 0x40
_FLAG_EVENT = 0x20
SERIALIZATION_MASK = 0x1F  # The bits of the flags that hold the serialization id.
_OK = 20
_READONLY = "R"  # The event data that tells consumers a provider stops taking calls.
_WRITABLE = "W"  # The event data that tells consumers a provider takes calls again.

# The id of each request a process sends, unique among all its connections.
next_request_id = itertools.count(1).__next__

# Called with the connection, the flags with the serialization id, the status, the request id and the body.
_FrameHandler = Callable[["DubboConnection", int, int, int, bytes | None], None]


@attrs.define(frozen=True, kw_only=True)
class ConnectionSettings:
    """How the connections of a consumer or a provider behave, from the parameters of its URL.

    Attributes:
        connect_timeout: Seconds a consumer waits for a connection, its TLS
            handshake included, from ``connect-timeout`` in milliseconds; 3
            when absent.
        heartbeat: Seconds without reading, or without writing, before a
            consumer sends a heartbeat, from ``heartbeat`` in milliseconds;
            60 when absent.
        idle_timeout: Seconds without reading before a connection closes,
            from ``heartbeat.timeout`` in milliseconds; three heartbeats when
            absent.
        max_body: Bytes of the largest body, from ``payload``; 8 MiB when
            absent.
        tls: The TLS parameters and context of the URL, as
            `dubbo.transport.tls.get_ssl_context` reads them; connections of
            other TLS share no client or server.
    """

    connect_timeout: float
    heartbeat: float
    idle_timeout: float
    max_body: int
    tls: tuple[Any, ...]
    keep_alive: bool | None = None

    @classmethod
    def from_url(cls, url: URL) -> Self:
        """Return the settings ``url`` gives.

        Raises:
            ValueError: A setting is not a positive number, or the idle
                timeout is shorter than two heartbeats.
        """
        connect_timeout = url.get_parameter(CONNECT_TIMEOUT_KEY, milliseconds, DEFAULT_CONNECT_TIMEOUT)
        heartbeat = url.get_parameter(HEARTBEAT_KEY, milliseconds, DEFAULT_HEARTBEAT)
        idle_timeout = url.get_parameter(HEARTBEAT_TIMEOUT_KEY, milliseconds, 3 * heartbeat)
        max_body = url.get_parameter(PAYLOAD_KEY, int, DEFAULT_PAYLOAD)
        if connect_timeout <= 0 or heartbeat <= 0 or max_body <= 0:
            raise ValueError(f"{CONNECT_TIMEOUT_KEY}, {HEARTBEAT_KEY} and {PAYLOAD_KEY} must be positive")
        if idle_timeout < 2 * heartbeat:
            raise ValueError(f"{HEARTBEAT_TIMEOUT_KEY} must be at least two heartbeats")

        tls = (
            *(url.parameters.get(key) for key in TLS_KEYS),
            url.attributes.get(SSL_CONTEXT),
            url.attributes.get(TLS_KEY_PASSWORD),
        )
        return cls(
            connect_timeout=connect_timeout,
            heartbeat=heartbeat,
            idle_timeout=idle_timeout,
            max_body=max_body,
            tls=tls,
            keep_alive=url.get_parameter(KEEP_ALIVE_KEY, boolean, None),
        )


@attrs.define(frozen=True, kw_only=True)
class EventBodies:
    """The bodies of the events a connection sends, serialized once, and how it reads those it receives.

    Attributes:
        heartbeat: A heartbeat, a serialized null.
        readonly: The notice that a provider stops taking calls.
        read: Returns the value an event body holds; raises `ValueError`
            for a body that holds none.
    """

    heartbeat: bytes
    readonly: bytes
    read: Callable[[bytes], Any]

    @classmethod
    def from_serialization(cls, serialization: JavaSerialization) -> Self:
        """Return the bodies ``serialization`` writes and reads."""
        return cls(
            heartbeat=serialization.codec((None,)).encode((None,)),
            readonly=serialization.codec((str,)).encode((_READONLY,)),
            read=lambda body: serialization.reader(body).load(Any),
        )


class DubboConnection(asyncio.BufferedProtocol):
    """One connection, of a consumer or a provider, that hands each frame to ``on_frame``.

    It handles the events itself: it answers heartbeat requests, each in
    the serialization it came in, and marks
    itself `readonly` while the provider says it takes no calls. It
    closes once nothing has been read for ``idle_timeout`` seconds, or once
    the header of a frame has not arrived whole ``header_timeout`` seconds
    after its first byte. A frame goes out at once while its call is the
    only two-way call on the connection not yet answered; with others, the
    frames of a loop iteration go out together at its end, but for the first
    request, which goes at once so that the provider starts on it. With
    ``heartbeat``, it sends a heartbeat after that many seconds without
    reading, or without writing. A frame that does not start with the Dubbo magic, or
    a request whose body is larger than ``max_body`` bytes, closes it; a
    response that large is dropped, and ``on_frame`` gets ``None`` as its
    body.

    Args:
        on_frame: Called with each request and response that is no event,
            in the event loop.
        on_connected: Called once the connection is made, after the TLS
            handshake if any.
        on_closed: Called once a made connection is lost.
        serialization_id: The id each frame it writes carries.
        events: The bodies of the events, in the serialization.
        heartbeat: Seconds without reading, or without writing, before it
            sends a heartbeat; ``None`` sends none.
        idle_timeout: Seconds without reading before it closes.
        header_timeout: Seconds the header of a frame may take to arrive,
            from its first byte to its last; infinite by default. Its body
            takes as long as it reads more within ``idle_timeout``.
        max_body: Bytes of the largest body it reads or writes.
        pause_reading: Whether it stops reading while it cannot write, so
            that a peer that reads no responses cannot make it buffer more.
    """

    # Set when the connection is made.
    _transport: asyncio.Transport
    _loop: asyncio.AbstractEventLoop

    def __init__(
        self,
        *,
        on_frame: _FrameHandler,
        on_connected: Callable[["DubboConnection"], None] | None = None,
        on_closed: Callable[["DubboConnection"], None],
        serialization_id: int,
        events: EventBodies,
        heartbeat: float | None,
        idle_timeout: float,
        header_timeout: float = math.inf,
        max_body: int,
        pause_reading: bool = False,
    ) -> None:
        self.max_body = max_body
        self.peer: str | None = None
        # Set when the provider says it stops serving; a consumer then calls others.
        self.readonly = False
        self._on_frame = on_frame
        self._on_connected = on_connected
        self._on_closed = on_closed
        self._serialization_id = serialization_id
        self._events = events
        self._heartbeat = heartbeat
        self._idle_timeout = idle_timeout
        self._header_timeout = header_timeout
        self._pause_reading = pause_reading
        self._timer: asyncio.TimerHandle | None = None
        # Pending while the header of a frame is partly received.
        self._header_timer: asyncio.TimerHandle | None = None
        self._last_read = self._last_write = 0.0
        # Received bytes are view[start:end]; a partly received frame needs ``frame_size`` bytes from start. The view
        # is of the thread's read buffer while nothing is left unread, else of ``buffer``, the connection's own.
        self._buffer: bytearray | None = None
        self._view = memoryview(b"")
        self._start = self._end = 0
        self._frame_size = 0
        # Bytes still to drop of a response too large to receive.
        self._skipping = 0
        self._closed = anyio.Event()
        self._writable = anyio.Event()
        self._writable.set()
        # Two-way requests sent or received and not yet answered.
        self._unanswered = 0
        # The frames that go out together at the end of this loop iteration; None while none is to.
        self._gathered: list[bytes] | None = None

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def write_frame(
        self, flags: int, status: int, request_id: int, body: bytes, serialization_id: int | None = None
    ) -> None:
        """Send a frame, in the serialization of the connection unless ``serialization_id`` names that of ``body``; ignored once the connection is closing.

        Raises:
            ValueError: The body is larger than ``max_body``.
        """
        if len(body) > self.max_body:
            raise ValueError(f"the body has {len(body)} bytes, more than the {self.max_body} the connection allows")
        if self._transport.is_closing():
            return

        if serialization_id is None:
            serialization_id = self._serialization_id
        header = _HEADER.pack(DUBBO_MAGIC, flags | serialization_id, status, request_id, len(body))
        self._last_write = self._loop.time()
        # 1. A frame of the only call under way, or an event, goes at once, after those gathered.
        if flags & _FLAG_EVENT:
            alone = True
        elif flags & FLAG_REQUEST:
            if flags & FLAG_TWO_WAY:
                self._unanswered += 1
            alone = self._unanswered <= 1
        else:
            self._unanswered = max(self._unanswered - 1, 0)
            alone = self._unanswered == 0
        gathered = self._gathered
        if alone:
            if gathered:
                gathered += (header, body)
                self._gathered = []
                self._transport.writelines(gathered)
            else:
                self._transport.write(header + body)
            return

        # 2. Otherwise frames gather until the end of the iteration, but for its first request.
        if gathered is None:
            gathered = self._gathered = []
            self._loop.call_soon(self._flush)
            if flags & FLAG_REQUEST:
                self._transport.write(header + body)
                return
        gathered += (header, body)

    def announce_shutdown(self) -> None:
        """Tell the consumer that this provider stops taking calls."""
        self.write_frame(FLAG_REQUEST | _FLAG_EVENT, 0, next_request_id(), self._events.readonly)

    async def wait_writable(self) -> None:
        """Wait while the transport buffers more than its high-water mark.

        Of the tasks waiting, each finds room for itself: one that wakes
        after another filled the buffer again waits on.
        """
        while not self._writable.is_set():
            await self._writable.wait()

    def close(self) -> None:
        self._flush()
        self._transport.close()

    def abort(self) -> None:
        """Close at once, dropping the frames not yet sent."""
        self._transport.abort()

    async def aclose(self) -> None:
        """Close once the peer has read the frames already written, waiting up to a grace period; abort after it or when cancelled."""
        self.close()
        await close_then_abort(self._closed.wait, lambda: self.closed, self.abort)

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = cast(asyncio.Transport, transport)
        self._loop = asyncio.get_running_loop()
        self._last_read = self._last_write = self._loop.time()
        peer: Any = transport.get_extra_info("peername")
        if isinstance(peer, tuple):
            self.peer = format_address(*peer[:2])
        self._schedule_tick()
        if self._on_connected is not None:
            self._on_connected(self)

    def get_buffer(self, sizehint: int) -> memoryview:
        # Without unread bytes, the connection reads into the thread's buffer and keeps none of its own.
        if self._buffer is None:
            self._view = read_buffer()[:READ_BUFFER_SIZE]
            self._start = self._end = 0
            return self._view

        header_end = self._start + _HEADER.size
        if not self._frame_size and self._end < header_end <= len(self._buffer):
            # A header partly received is read to its end alone, so that it needs no room for a body yet.
            return self._view[self._end : min(header_end, self._end + READ_BUFFER_SIZE)]

        if len(self._buffer) - self._end < READ_BUFFER_SIZE:
            self._make_room(self._buffer)
        return self._view[self._end : self._end + READ_BUFFER_SIZE]

    def buffer_updated(self, nbytes: int) -> None:
        self._end += nbytes
        self._last_read = self._loop.time()
        view, header_size = self._view, _HEADER.size
        # Whether a frame ended in these bytes, so that one left partly received is another.
        ended = False
        while True:
            if self._skipping:
                dropped = min(self._skipping, self._end - self._start)
                self._start += dropped
                self._skipping -= dropped
                if self._skipping:
                    break
                ended = True
            if self._end - self._start < header_size:
                break
            magic, flags, status, request_id, length = _HEADER.unpack_from(view, self._start)
            if magic != DUBBO_MAGIC:
                _logger.debug("Received bytes from %s that are not Dubbo; the connection closes", self.peer)
                self.close()
                return
            if length > self.max_body:
                # A response too large fails its call alone: its body is dropped as it comes, and the connection
                # carries the others on. A request too large closes the connection.
                if flags & FLAG_REQUEST:
                    _logger.warning(
                        "Received a request of %d bytes from %s, more than %d; the connection closes",
                        length,
                        self.peer,
                        self.max_body,
                    )
                    self.close()
                    return
                _logger.warning(
                    "Received a response of %d bytes from %s, more than %d; it is dropped",
                    length,
                    self.peer,
                    self.max_body,
                )
                self._start += header_size
                self._skipping = length
                if not flags & _FLAG_EVENT:
                    self._deliver(flags, status, request_id, None)
                continue

            frame_end = self._start + header_size + length
            if frame_end > self._end:
                self._frame_size = header_size + length
                break

            body = bytes(view[self._start + header_size : frame_end])
            self._start, self._frame_size = frame_end, 0
            ended = True
            self._receive(flags, status, request_id, body)

        if self._start == self._end:
            # Nothing unread: the connection's own buffer goes.
            self._buffer, self._view = None, memoryview(b"")
        elif self._buffer is None:
            # A frame partly received into the thread's buffer moves to one of the connection's own before others
            # read into it: one that holds its header alone until the header is whole, so that a peer that sends
            # no more of it takes no room for a body.
            unread = self._end - self._start
            buffer = bytearray(header_size if unread < header_size else unread + READ_BUFFER_SIZE)
            buffer[:unread] = view[self._start : self._end]
            self._buffer, self._view = buffer, memoryview(buffer)
            self._start, self._end = 0, unread

        # A header partly received has until its deadline, from its first byte, to arrive whole.
        if not 0 < self._end - self._start < header_size:
            if self._header_timer is not None:
                self._header_timer.cancel()
                self._header_timer = None
        elif self._header_timeout != math.inf and (ended or self._header_timer is None):
            if self._header_timer is not None:
                self._header_timer.cancel()
            self._header_timer = self._loop.call_later(self._header_timeout, self._header_late)

    def pause_writing(self) -> None:
        self._writable = anyio.Event()
        if self._pause_reading:
            self._transport.pause_reading()

    def resume_writing(self) -> None:
        self._writable.set()
        if self._pause_reading:
            self._transport.resume_reading()

    def connection_lost(self, exc: Exception | None) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if self._header_timer is not None:
            self._header_timer.cancel()
        self._writable.set()
        self._closed.set()
        self._on_closed(self)

    def _receive(self, flags: int, status: int, request_id: int, body: bytes) -> None:
        if flags & _FLAG_EVENT:
            if flags & FLAG_REQUEST:
                self._receive_event(flags, request_id, body)
            return

        self._deliver(flags, status, request_id, body)

    def _deliver(self, flags: int, status: int, request_id: int, body: bytes | None) -> None:
        if not flags & FLAG_REQUEST:
            self._unanswered = max(self._unanswered - 1, 0)
        elif flags & FLAG_TWO_WAY:
            self._unanswered += 1
        try:
            self._on_frame(self, flags, status, request_id, body)
        except Exception:
            _logger.exception("Cannot handle a frame from %s; the connection closes", self.peer)
            self.close()

    def _receive_event(self, flags: int, request_id: int, body: bytes) -> None:
        # An event in another serialization cannot be read. One that wants an answer is a heartbeat, whose body, a
        # null, is also that of its answer.
        serialization_id = flags & SERIALIZATION_MASK
        if serialization_id != self._serialization_id:
            if flags & FLAG_TWO_WAY:
                self.write_frame(_FLAG_EVENT, _OK, request_id, body, serialization_id)
            return

        try:
            event = self._events.read(body)
        except ValueError:
            _logger.debug("Cannot read an event from %s; it is ignored", self.peer)
            return

        if event is None and flags & FLAG_TWO_WAY:
            self.write_frame(_FLAG_EVENT, _OK, request_id, self._events.heartbeat)
        elif event == _READONLY:
            _logger.info("The provider at %s stops taking calls on this connection", self.peer)
            self.readonly = True
        elif event == _WRITABLE:
            _logger.info("The provider at %s takes calls again on this connection", self.peer)
            self.readonly = False

    def _flush(self) -> None:
        gathered, self._gathered = self._gathered, None
        if gathered and not self._transport.is_closing():
            self._transport.writelines(gathered)

    def _make_room(self, current: bytearray) -> None:
        """Move the received bytes to the front of ``current``, the connection's buffer, growing it as they come.

        It at most doubles at a time, up to the frame being received, so that
        a peer that only announces a large frame takes no memory for it.
        """
        unread = self._end - self._start
        size = len(current)
        if unread + READ_BUFFER_SIZE > size:
            size = max(unread + READ_BUFFER_SIZE, min(2 * size, self._frame_size + READ_BUFFER_SIZE))
        if size > len(current):
            buffer = bytearray(size)
            buffer[:unread] = self._view[self._start : self._end]
            self._view.release()
            self._buffer, self._view = buffer, memoryview(buffer)
        elif self._start:
            current[:unread] = current[self._start : self._end]
        self._start, self._end = 0, unread

    def _header_late(self) -> None:
        _logger.info(
            "A frame header from %s did not arrive within %s seconds of its first byte; the connection closes",
            self.peer,
            self._header_timeout,
        )
        # A peer that sends this slowly may never take what is still buffered, which close() waits for.
        self.abort()

    def _schedule_tick(self) -> None:
        interval = self._idle_timeout if self._heartbeat is None else min(self._heartbeat, self._idle_timeout)
        due = self._loop.time() + interval
        self._timer = self._loop.call_at(due, self._tick, due)

    def _tick(self, due: float) -> None:
        # The loop may run a timer up to its clock's resolution early; the tick happens at its due time.
        now = max(self._loop.time(), due)
        if now >= self._last_read + self._idle_timeout:
            _logger.info("Read nothing from %s for %s seconds; the connection closes", self.peer, self._idle_timeout)
            # A peer that reads nothing may never take what is still buffered, which close() waits for.
            self.abort()
            return

        heartbeat = self._heartbeat
        if heartbeat is not None and (now >= self._last_read + heartbeat or now >= self._last_write + heartbeat):
            self.write_frame(FLAG_REQUEST | FLAG_TWO_WAY | _FLAG_EVENT, 0, next_request_id(), self._events.heartbeat)
        self._schedule_tick()
