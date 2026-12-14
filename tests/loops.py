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

"""The event loops of the tests: the virtual clock, and the virtual clock over sockets in memory."""

import asyncio
import collections
import contextlib
import errno
import ipaddress
import os
import selectors
import socket
import sys
import threading
import typing
from collections.abc import Callable
from typing import Any, Self

import anyio
import pytest

__all__ = ["MemoryNetworkLoop", "MemorySocket", "VirtualClock", "VirtualClockLoop"]


# Real time a loop waits at once for I/O while a thread or a connect works for it, before it looks again.
_SETTLE = 0.005

_Poller = asyncio.IocpProactor if sys.platform == "win32" else selectors.DefaultSelector  # ty: ignore[unresolved-attribute]
_Loop = asyncio.ProactorEventLoop if sys.platform == "win32" else asyncio.SelectorEventLoop  # ty: ignore[unresolved-attribute]


class _Jumping:
    """Waits for I/O, and moves its clock to the next timer of its loop when no I/O is ready and nothing works for it.

    A unit test carries no bytes between sockets, so once no I/O is ready and no thread or connect works for the
    loop, only a timer can wake it.
    """

    def __init__(self, working: Callable[[], bool]) -> None:
        super().__init__()
        self.now = 0.0
        self._working = working

    def select(self, timeout: float | None = None) -> typing.Any:
        # Without a timeout the loop waits for I/O alone; with a zero one it has callbacks ready.
        if not timeout:
            return super().select(timeout)
        # 1. What works for the loop wakes it when it ends, in real time.
        if self._working():
            return super().select(min(timeout, _SETTLE))
        # 2. Otherwise the clock moves to the timer unless I/O is ready.
        events = super().select(0)
        if not events:
            self.now += timeout
        return events


class _JumpingPoller(_Jumping, _Poller):
    """A `_Jumping` poller over the platform's own."""


class VirtualClock:
    """An event loop on a clock that starts at 0 and moves only while every task waits, as its `_Jumping` poller moves it.

    A deadline then passes exactly when it is due, whatever the speed or clock of the host.
    """

    def __init__(self, poller: typing.Any) -> None:
        self._poller = poller
        super().__init__(poller)
        # Timers this close to due run at once; the resolution of the host's clock, 15.6 ms on Windows, would run them
        # early, while a jump lands on them to within a rounding.
        self._clock_resolution = 1e-9
        # The functions running in an executor, or waiting for a thread to run them in.
        self._executing = 0
        self._executing_lock = threading.Lock()
        # The threads of AnyIO, which the tests give the loop from inside a task.
        self.thread_limiter: anyio.CapacityLimiter | None = None
        # Connects to this host under way, which end in real time.
        self._connecting = 0

    def time(self) -> float:
        return self._poller.now

    def rewind(self, now: float) -> None:
        """Move the clock back to ``now``, which a test does between runs of an operation that each take its time.

        Only the timers of tasks that outlive the operation may be pending, as the deadline of a test, which move with it.
        """
        assert now <= self._poller.now
        self._poller.now = now

    def run_in_executor(self, executor: typing.Any, func: Callable[..., typing.Any], *args: typing.Any) -> typing.Any:
        # A function counts until its result reaches the loop; once its future is cancelled, until it returns in its
        # thread, which then wakes the loop to stop counting it.
        counted, running, done = True, False, False

        def release() -> None:
            nonlocal counted
            with self._executing_lock:
                if counted:
                    counted = False
                    self._executing -= 1

        def run() -> typing.Any:
            nonlocal counted, running
            with self._executing_lock:
                running = True
                # A future cancelled as its thread took it up stopped counting it too soon.
                if not counted:
                    counted = True
                    self._executing += 1
            try:
                return func(*args)
            finally:
                with self._executing_lock:
                    running = False
                    abandoned = done
                if abandoned:
                    self.call_soon_threadsafe(release)

        def finished(_: object) -> None:
            nonlocal done
            with self._executing_lock:
                done = True
                if running:
                    return
            release()

        with self._executing_lock:
            self._executing += 1
        future = super().run_in_executor(executor, run)
        future.add_done_callback(finished)
        return future

    async def shutdown_default_executor(self, *args: typing.Any) -> None:
        # The thread that joins the executor's threads works for the loop until they have ended.
        with self._executing_lock:
            self._executing += 1
        try:
            await super().shutdown_default_executor(*args)
        finally:
            with self._executing_lock:
                self._executing -= 1

    async def sock_connect(self, sock: typing.Any, address: typing.Any) -> None:
        # A connect elsewhere may never finish, as in a test of a connect timeout, so only this host's counts.
        if not _is_loopback(address[0]):
            return await super().sock_connect(sock, address)
        self._connecting += 1
        try:
            return await super().sock_connect(sock, address)
        finally:
            self._connecting -= 1

    def _working(self) -> bool:
        return (
            self._executing > 0
            or self._connecting > 0
            or (self.thread_limiter is not None and self.thread_limiter.borrowed_tokens > 0)
        )


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.partition("%")[0]).is_loopback
    except ValueError:
        return host == "localhost"


class VirtualClockLoop(VirtualClock, _Loop):
    """The default event loop of the platform on the virtual clock."""

    def __init__(self) -> None:
        super().__init__(_JumpingPoller(self._working))


_RealSocket = socket.socket
# The first descriptor of a memory socket, above those the system hands out, so that none reaches the system.
_FIRST_FD = 1 << 24
# Bytes a memory socket holds in each direction: the TCP bytes its peer has not read, the datagrams the network has
# not delivered, or those delivered to it and not read.
_BUFFER = 256 * 1024
_ANY = {socket.AF_INET: "0.0.0.0", socket.AF_INET6: "::"}


def _error(code: int) -> OSError:
    return OSError(code, os.strerror(code))


class _Network:
    """The memory sockets of a loop by descriptor, those bound by kind, host and port, and the datagrams in flight."""

    def __init__(self) -> None:
        self.sockets: dict[int, MemorySocket] = {}
        self.bound: dict[tuple[int, str, int], MemorySocket] = {}
        # The sender, payload and destination of each datagram sent and not delivered yet, in order.
        self.datagrams: collections.deque[tuple[MemorySocket, bytes, tuple[Any, ...]]] = collections.deque()
        self._fd = _FIRST_FD
        self._port = 32767
        self.socket = type("socket", (MemorySocket,), {"network": self})

    def add(self, sock: "MemorySocket") -> int:
        self._fd += 1
        self.sockets[self._fd] = sock
        return self._fd

    def in_use(self, kind: int, host: str, port: int) -> bool:
        any_host = host in _ANY.values()
        return any(
            (bound_kind, bound_port) == (kind, port) and (any_host or bound_host in (host, *_ANY.values()))
            for bound_kind, bound_host, bound_port in self.bound
        )

    def free_port(self, kind: int, host: str) -> int:
        while self.in_use(kind, host, self._port + 1):
            self._port += 1
        self._port += 1
        return self._port

    def find(self, kind: int, address: tuple[Any, ...]) -> "MemorySocket | None":
        host, port = address[0], address[1]
        any_host = _ANY[socket.AF_INET6 if ":" in host else socket.AF_INET]
        return self.bound.get((kind, host, port)) or self.bound.get((kind, any_host, port))

    def deliver(self) -> None:
        """Deliver the datagrams in flight; one to a closed port fails the next call of its sender if connected."""
        while self.datagrams:
            sender, data, address = self.datagrams.popleft()
            sender._unsent -= len(data)
            receiver = self.find(socket.SOCK_DGRAM, address)
            # A sender bound to every address sends from the one it sends to.
            host, port = sender.getsockname()[:2]
            source = sender._address(address[0] if host in _ANY.values() else host, port)
            if receiver is None:
                if sender._remote is not None:
                    sender._error = errno.ECONNREFUSED
            elif receiver._remote in (None, source) and receiver._unread + len(data) <= _BUFFER:
                receiver._datagrams.append((data, source))
                receiver._unread += len(data)


class MemorySocket:
    """A TCP or UDP socket whose bytes travel in memory to the other sockets of its `_Network`.

    It offers the calls of `socket.socket` that asyncio's selector loop, AnyIO and the framework make, with the
    semantics of a loopback socket: a non-blocking call that cannot proceed raises `BlockingIOError`, a peer's close
    ends what remains to read, closing with bytes unread resets the peer, and a connected UDP socket learns of a
    datagram that found no port on its next call. It binds to loopback addresses and to every address, and a connect
    to any address reaches what listens on it or on every address. A blocking socket sends at once whatever the
    buffer holds, and its other calls that would block raise `BlockingIOError` too.
    """

    network: _Network

    def __new__(cls, family: int = -1, type: int = -1, proto: int = -1, fileno: int | None = None) -> typing.Any:
        # A socket of another family, or made from a descriptor such as a real socket accepts, stays real.
        if fileno is not None or family not in (-1, socket.AF_INET, socket.AF_INET6):
            return _RealSocket(family, type, proto, fileno)
        return super().__new__(cls)

    def __init__(self, family: int = -1, type: int = -1, proto: int = -1, fileno: int | None = None) -> None:
        self.family = socket.AddressFamily(socket.AF_INET if family == -1 else family)
        self.type = socket.SocketKind(socket.SOCK_STREAM if type == -1 else type)
        self.proto = max(proto, 0)
        self._fd = self.network.add(self)
        self._timeout: float | None = None
        self._options: dict[tuple[int, int], Any] = {}
        self._local: tuple[Any, ...] | None = None
        self._remote: tuple[Any, ...] | None = None
        # The error the next call reports, as SO_ERROR holds it.
        self._error = 0
        # TCP: the connected socket, the bytes from it not read yet, whether it sends no more, and whether this one does not.
        self._peer: MemorySocket | None = None
        self._inbox = bytearray()
        self._eof = False
        self._shut = False
        # The connections a listening TCP socket has not accepted yet, up to its backlog.
        self._backlog: collections.deque[MemorySocket] | None = None
        self._backlog_size = 0
        # UDP: the datagrams delivered and not read with their source, their bytes, and the bytes sent not delivered yet.
        self._datagrams: collections.deque[tuple[bytes, tuple[Any, ...]]] = collections.deque()
        self._unread = 0
        self._unsent = 0

    def __repr__(self) -> str:
        return f"<MemorySocket fd={self._fd}, type={self.type.name}, laddr={self._local}, raddr={self._remote}>"

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def fileno(self) -> int:
        return self._fd

    def setblocking(self, flag: bool) -> None:
        self._timeout = None if flag else 0.0

    def getblocking(self) -> bool:
        return self._timeout != 0.0

    def settimeout(self, value: float | None) -> None:
        self._timeout = value

    def gettimeout(self) -> float | None:
        return self._timeout

    def setsockopt(self, level: int, option: int, value: Any, optlen: int | None = None) -> None:
        self._options[level, option] = value

    def getsockopt(self, level: int, option: int, buflen: int | None = None) -> Any:
        if (level, option) == (socket.SOL_SOCKET, socket.SO_ERROR):
            error, self._error = self._error, 0
            return error
        return self._options.get((level, option), 0)

    def getsockname(self) -> tuple[Any, ...]:
        return self._local or self._address(_ANY[self.family], 0)

    def getpeername(self) -> tuple[Any, ...]:
        if self._remote is None:
            raise _error(errno.ENOTCONN)
        return self._remote

    def bind(self, address: tuple[Any, ...]) -> None:
        self._check()
        if self._local is not None:
            raise _error(errno.EINVAL)
        self._local = self._address(address[0] or _ANY[self.family], address[1])
        host = self._local[0]
        if host not in _ANY.values() and not _is_loopback(host):
            raise _error(errno.EADDRNOTAVAIL)
        port = address[1] or self.network.free_port(self.type, host)
        if self.network.in_use(self.type, host, port):
            self._local = None
            raise _error(errno.EADDRINUSE)
        self._local = self._address(host, port)
        self.network.bound[self.type, host, port] = self

    def listen(self, backlog: int = 128) -> None:
        if self._local is None:
            self.bind(("", 0))
        self._backlog = self._backlog or collections.deque()
        self._backlog_size = max(backlog, 1)

    def accept(self) -> tuple["MemorySocket", tuple[Any, ...]]:
        self._check()
        if not self._backlog:
            raise _error(errno.EAGAIN if self._backlog is not None else errno.EINVAL)
        connection = self._backlog.popleft()
        return connection, connection.getpeername()

    def connect(self, address: tuple[Any, ...]) -> None:
        if error := self.connect_ex(address):
            raise _error(error)

    def connect_ex(self, address: tuple[Any, ...]) -> int:
        """Connect to ``address`` at once; a non-blocking TCP socket reports the result through SO_ERROR.

        A listener whose backlog is full refuses, as on macOS.
        """
        self._check()
        remote = self._address(address[0], address[1])
        if self.type == socket.SOCK_DGRAM:
            if self._local is None:
                self._bind_to(address[0])
            self._remote = remote
            return 0
        if self._remote is not None:
            return errno.EISCONN
        listener = self.network.find(socket.SOCK_STREAM, remote)
        if listener is None or listener._backlog is None or len(listener._backlog) >= listener._backlog_size:
            self._error = errno.ECONNREFUSED
        else:
            if self._local is None:
                self._bind_to(address[0])
            self._remote = remote
            accepted = type(self)(self.family, self.type, self.proto)
            accepted._local, accepted._remote = remote, self._local
            accepted._options = dict(listener._options)
            accepted._peer, self._peer = self, accepted
            listener._backlog.append(accepted)
        if self._timeout == 0.0:
            return errno.EINPROGRESS
        error, self._error = self._error, 0
        return error

    def send(self, data: Any, flags: int = 0) -> int:
        if self.type == socket.SOCK_DGRAM:
            if self._remote is None:
                raise _error(errno.EDESTADDRREQ)
            return self.sendto(data, self._remote)
        self._check()
        if self._shut:
            raise _error(errno.EPIPE)
        peer = self._peer
        if peer is None:
            raise _error(errno.ENOTCONN)
        if peer._fd == -1:
            # The closed peer answers with a reset, which fails the next call as the peer's close was read.
            self._error = errno.EPIPE
            return len(data)
        room = len(data) if self._timeout != 0.0 else _BUFFER - len(peer._inbox)
        if room <= 0:
            raise _error(errno.EAGAIN)
        peer._inbox += memoryview(data)[:room]
        return min(room, len(data))

    def sendall(self, data: Any, flags: int = 0) -> None:
        view = memoryview(data)
        while view:
            view = view[self.send(view) :]

    def sendmsg(self, buffers: typing.Iterable[Any], *args: Any) -> int:
        return self.send(b"".join(buffers))

    def sendto(self, data: Any, flags_or_address: Any, address: Any = None) -> int:
        address = flags_or_address if address is None else address
        self._check()
        if self._local is None:
            self._bind_to(address[0])
        if self._unsent + len(data) > _BUFFER:
            raise _error(errno.EAGAIN)
        self._unsent += len(data)
        self.network.datagrams.append((self, bytes(data), self._address(address[0], address[1])))
        return len(data)

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        if self.type == socket.SOCK_DGRAM:
            return self.recvfrom(bufsize)[0]
        if self._inbox:
            data = bytes(self._inbox[:bufsize])
            del self._inbox[:bufsize]
            return data
        self._check()
        if self._eof:
            return b""
        raise _error(errno.EAGAIN if self._peer is not None else errno.ENOTCONN)

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        data = self.recv(nbytes or len(buffer))
        memoryview(buffer)[: len(data)] = data
        return len(data)

    def recvfrom(self, bufsize: int, flags: int = 0) -> tuple[bytes, tuple[Any, ...] | None]:
        if self.type == socket.SOCK_STREAM:
            return self.recv(bufsize), None
        self._check()
        if not self._datagrams:
            raise _error(errno.EAGAIN)
        data, source = self._datagrams.popleft()
        self._unread -= len(data)
        return data[:bufsize], source

    def shutdown(self, how: int) -> None:
        self._check()
        if self._peer is None:
            raise _error(errno.ENOTCONN)
        if how != socket.SHUT_RD:
            self._shut = self._peer._eof = True
        if how != socket.SHUT_WR:
            self._eof = True

    def close(self) -> None:
        self._close(reset=bool(self._inbox))

    def _close(self, *, reset: bool) -> None:
        """Close the socket: free its port, reset the connections it has not accepted, and end its peer's reads,
        resetting it if ``reset``."""
        if self._fd == -1:
            return
        del self.network.sockets[self._fd]
        self._fd = -1
        if self._local is not None and self.network.bound.get(key := (self.type, *self._local[:2])) is self:
            del self.network.bound[key]
        for connection in self._backlog or ():
            connection._close(reset=True)
        peer = self._peer
        if peer is not None and peer._fd != -1:
            if reset:
                peer._error = errno.ECONNRESET
            peer._eof = True

    def ready(self, events: int) -> int:
        """Return the events of ``events`` that the socket is ready for."""
        readable = self._inbox or self._datagrams or self._eof or self._error or self._backlog
        if self.type == socket.SOCK_DGRAM:
            writable = self._unsent < _BUFFER
        else:
            peer = self._peer
            writable = (
                self._error or self._shut or (peer is not None and (peer._fd == -1 or len(peer._inbox) < _BUFFER))
            )
        return (events & selectors.EVENT_READ if readable else 0) | (events & selectors.EVENT_WRITE if writable else 0)

    def _check(self) -> None:
        if self._fd == -1:
            raise _error(errno.EBADF)
        if self._error:
            error, self._error = self._error, 0
            raise _error(error)

    def _bind_to(self, host: str) -> None:
        """Bind to a free port of the loopback address ``host``, or of every address for another destination."""
        self.bind((host if _is_loopback(host) else "", 0))

    def _address(self, host: str, port: int) -> tuple[Any, ...]:
        """Return the address of ``host`` and ``port`` in the form of the family; ``host`` is an IP address of it."""
        version = 4 if self.family == socket.AF_INET else 6
        try:
            valid = ipaddress.ip_address(host.partition("%")[0]).version == version
        except ValueError:
            valid = False
        if not valid:
            raise socket.gaierror(socket.EAI_NONAME, f"{host} is no IPv{version} address")
        return (host, port) if version == 4 else (host, port, 0, 0)


class _MemoryPoller(_Jumping, selectors.DefaultSelector):
    """A `_Jumping` poller that reports the readiness of memory sockets itself and hands only real ones to the system.

    Bytes between memory sockets never wait outside the loop, so once none is ready, nothing but a timer, a thread or
    a real socket can wake it.
    """

    def __init__(self, working: Callable[[], bool], network: _Network) -> None:
        super().__init__(working)
        self._network = network

    def register(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        if self._fileobj_lookup(fileobj) < _FIRST_FD:
            return super().register(fileobj, events, data)
        return selectors._BaseSelectorImpl.register(self, fileobj, events, data)

    def unregister(self, fileobj: Any) -> selectors.SelectorKey:
        if self._fileobj_lookup(fileobj) < _FIRST_FD:
            return super().unregister(fileobj)
        return selectors._BaseSelectorImpl.unregister(self, fileobj)

    def modify(self, fileobj: Any, events: int, data: Any = None) -> selectors.SelectorKey:
        if self._fileobj_lookup(fileobj) < _FIRST_FD:
            return super().modify(fileobj, events, data)
        return selectors._BaseSelectorImpl.modify(self, fileobj, events, data)

    def select(self, timeout: float | None = None) -> typing.Any:
        self._network.deliver()
        sockets = self._network.sockets
        ready = [
            (key, events)
            for key in self._fd_to_key.values()
            if key.fd in sockets and (events := sockets[key.fd].ready(key.events))
        ]
        if ready:
            return selectors.DefaultSelector.select(self, 0) + ready
        return super().select(timeout)


class _MemoryUDPSocket:
    """ngquic's `UDPSocket` on a `MemorySocket`, as ``ngquic/udp.pyi`` states its contract, without segmentation offload."""

    gso = False

    def __init__(self, sock: MemorySocket) -> None:
        if not isinstance(sock, MemorySocket) or sock.type != socket.SOCK_DGRAM:
            raise TypeError("expected a datagram memory socket")
        sock.setblocking(False)
        self._sock = sock

    def fileno(self) -> int:
        return self._sock.fileno()

    def send(self, transmit: Any) -> None:
        data = memoryview(transmit.data)
        size = transmit.segment_size or len(data)
        peer = self._sock._remote
        if peer is not None and tuple(transmit.remote_addr)[:2] != peer[:2]:
            raise ValueError("remote_addr is not the connected peer")
        for offset in range(0, len(data), size):
            try:
                self._sock.sendto(data[offset : offset + size], transmit.remote_addr)
            except OSError:
                # A failure on the first datagram is the caller's; one after it drops the rest.
                if offset == 0:
                    raise
                return

    def receive_into(self, endpoint: Any, now: float) -> list[Any]:
        reached: dict[Any, None] = {}
        for read in range(8):
            try:
                data, source = self._sock.recvfrom(65535)
            except BlockingIOError:
                break
            except OSError:
                if read == 0:
                    raise
                break
            result = endpoint.receive_datagram(data, source, now)
            if result is not None:
                reached[result] = None
        return list(reached)


class MemoryNetworkLoop(VirtualClock, asyncio.SelectorEventLoop):
    """A selector event loop on the virtual clock whose TCP and UDP sockets are `MemorySocket` objects.

    While the loop is open, `socket.socket` makes memory sockets, and ngquic's batched UDP calls run on them; its
    self-pipe, made before, is real. No byte waits outside the loop, so the clock moves only when no I/O is ready
    and nothing works for the loop, and between our own clients and servers every deadline passes exactly when due.
    """

    def __init__(self) -> None:
        network = _Network()
        super().__init__(_MemoryPoller(self._working, network))
        self._patches = pytest.MonkeyPatch()
        self._patches.setattr(socket, "socket", network.socket)
        with contextlib.suppress(ImportError):
            from dubbo.transport.http.h3.aio import datagram

            self._patches.setattr(datagram, "UDPSocket", _MemoryUDPSocket)

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._patches.undo()

    async def getaddrinfo(self, host: Any, port: Any, **kwargs: Any) -> typing.Any:
        # The addresses of this host resolve at once, without a thread.
        if isinstance(host, str) and _is_loopback(host):
            return socket.getaddrinfo(host, port, **kwargs)
        return await super().getaddrinfo(host, port, **kwargs)
