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

"""Fixtures shared by the tests."""

import asyncio
import gc
import inspect
import ipaddress
import math
import selectors
import socket
import sys
import threading
import traceback
import typing
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Generator, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress
from typing import Any, Self

import anyio
import attrs
import pytest

from dubbo.config_center import ConfigCenter
from dubbo.extension import extensions
from dubbo.serialization.models import Mode, ModelField, ModelSupport
from dubbo.transport.nacos import NacosConfigClient
from dubbo.transport.zookeeper import ZookeeperClient
from dubbo.url import URL
from dubbo.utils import Latest

_H2_REQUEST_HEADERS = (
    (b":method", b"POST"),
    (b":scheme", b"http"),
    (b":authority", b"127.0.0.1"),
    (b":path", b"/test"),
    (b"content-type", b"application/grpc"),
)


_H2_RESPONSE_HEADERS = (
    (b":status", b"200"),
    (b"content-type", b"application/grpc"),
)


def _h2_url(host: str, port: int, **parameters: str) -> URL:
    """Return an H2 URL; underscores in parameter names stand for hyphens."""
    return URL(
        protocol="tri",
        host=host,
        port=port,
        parameters={name.replace("_", "-"): value for name, value in parameters.items()},
    )


class Ensemble:
    """The nodes of a ZooKeeper ensemble held in memory, shared by the clients created with ``client=memory``."""

    def __init__(self) -> None:
        self.nodes: dict[str, bytes] = {"/": b""}
        self.owners: dict[str, object] = {}
        self.urls: list[URL] = []
        self.changed = anyio.Event()

    def touch(self) -> None:
        self.changed.set()
        self.changed = anyio.Event()

    def put(self, path: str, data: bytes, owner: object | None = None) -> None:
        parts = path.strip("/").split("/")
        for depth in range(1, len(parts)):
            self.nodes.setdefault("/" + "/".join(parts[:depth]), b"")
        self.nodes[path] = data
        if owner is None:
            self.owners.pop(path, None)
        else:
            self.owners[path] = owner
        self.touch()

    def remove(self, path: str) -> None:
        if self.nodes.pop(path, None) is not None:
            self.owners.pop(path, None)
            self.touch()

    def children(self, path: str) -> list[str] | None:
        if path not in self.nodes:
            return None
        prefix = path.rstrip("/") + "/"
        return sorted(
            node[len(prefix) :] for node in self.nodes if node.startswith(prefix) and "/" not in node[len(prefix) :]
        )

    def close(self, owner: object) -> None:
        for path in [path for path, holder in self.owners.items() if holder is owner]:
            self.remove(path)


def memory_client(ensemble: Ensemble) -> Callable[[URL], ZookeeperClient]:
    class MemoryClient(ZookeeperClient):
        def __init__(self, url: URL) -> None:
            super().__init__(url)
            ensemble.urls.append(url)
            # The keeper of each ephemeral node this client keeps.
            self._keepers: dict[str, object] = {}

        async def __aenter__(self) -> Self:
            return self

        async def aclose(self) -> None:
            ensemble.close(self)

        async def get(self, path: str) -> bytes | None:
            return ensemble.nodes.get(path)

        @asynccontextmanager
        async def keep_ephemeral(self, path: str, data: bytes = b"") -> AsyncIterator[None]:
            keeper = self._keepers[path] = object()
            ensemble.put(path, data, self)
            try:
                yield
            finally:
                if self._keepers.get(path) is keeper:
                    del self._keepers[path]
                    ensemble.remove(path)

        @asynccontextmanager
        async def keep_persistent(self, path: str, data: bytes = b"") -> AsyncIterator[None]:
            keeper = self._keepers[path] = object()
            ensemble.put(path, data)
            try:
                yield
            finally:
                if self._keepers.get(path) is keeper:
                    del self._keepers[path]
                    ensemble.remove(path)

        async def update(self, path: str, change: Callable[[bytes | None], bytes]) -> None:
            current = ensemble.nodes.get(path)
            changed = change(current)
            if changed != current:
                ensemble.put(path, changed)

        @asynccontextmanager
        async def watch(self, path: str) -> AsyncIterator[AsyncIterator[bytes | None]]:
            yield self._follow(lambda: ensemble.nodes.get(path))

        @asynccontextmanager
        async def watch_children(self, path: str) -> AsyncIterator[AsyncIterator[list[str]]]:
            yield self._follow(lambda: ensemble.children(path) or [])

        # The node operations that only tests use, which the integration NodesClient has too.

        async def children(self, path: str) -> list[str]:
            return ensemble.children(path) or []

        async def create(self, path: str, data: bytes = b"") -> None:
            if path not in ensemble.nodes:
                ensemble.put(path, data)

        async def set(self, path: str, data: bytes) -> None:
            ensemble.put(path, data)

        async def delete(self, path: str) -> None:
            ensemble.remove(path)

        async def _follow(self, read: Callable[[], object]) -> AsyncIterator[typing.Any]:
            last: object = object()
            while True:
                changed = ensemble.changed
                value = read()
                if value != last:
                    last = value
                    yield value
                await changed.wait()

    return MemoryClient


@attrs.define
class ConfigStore:
    """The entries by group and key of the configuration center ``memory``, the centers created for it and the reads they served.

    A watch sees each entry that `put` changes; ``error``, when set, fails every read.
    """

    entries: dict[tuple[str, str], str] = attrs.field(factory=dict)
    centers: list["MemoryConfigCenter"] = attrs.field(factory=list)
    reads: list[tuple[str, str]] = attrs.field(factory=list)
    errors: dict[tuple[str, str], Exception] = attrs.field(factory=dict)
    error: Exception | None = None
    _latest: dict[tuple[str, str], Latest[str | None]] = attrs.field(factory=dict)

    def put(self, key: str, text: str | None, *, group: str = "dubbo") -> None:
        if text is None:
            self.entries.pop((group, key), None)
        else:
            self.entries[group, key] = text
        self.watched(group, key).publish(text)

    def watched(self, group: str, key: str) -> Latest[str | None]:
        latest = self._latest.get((group, key))
        if latest is None:
            latest = self._latest[group, key] = Latest()
            latest.publish(self.entries.get((group, key)))
        return latest

    def create(self, url: URL) -> "MemoryConfigCenter":
        center = MemoryConfigCenter(self, url)
        self.centers.append(center)
        return center


@attrs.define
class MemoryConfigCenter(ConfigCenter):
    store: ConfigStore
    url: URL
    connected: bool = False
    closed: bool = False

    async def __aenter__(self) -> Self:
        self.connected = True
        return self

    async def aclose(self) -> None:
        self.closed = True

    async def get(self, key: str, *, group: str) -> str | None:
        if self.store.error is not None:
            raise self.store.error
        self.store.reads.append((group, key))
        if (group, key) in self.store.errors:
            raise self.store.errors[group, key]
        return self.store.entries.get((group, key))

    @asynccontextmanager
    async def watch(self, key: str, *, group: str) -> AsyncIterator[AsyncIterator[str | None]]:
        yield aiter(self.store.watched(group, key))


@attrs.define
class NacosConfigs:
    """The configurations by data ID and group of the Nacos config client ``memory``, the clients created for it and what they wrote.

    A watch sees each configuration that `put` changes.
    """

    contents: dict[tuple[str, str], str] = attrs.field(factory=dict)
    clients: list["MemoryNacosConfigClient"] = attrs.field(factory=list)
    # The data ID and group of each write, in order.
    writes: list[tuple[str, str]] = attrs.field(factory=list)
    # What another writer puts over each next write as it lands, as Nacos may keep one of several writes that create
    # a configuration at once.
    replacing: list[str] = attrs.field(factory=list)
    _latest: dict[tuple[str, str], Latest[str | None]] = attrs.field(factory=dict)

    def put(self, data_id: str, group: str, content: str | None) -> None:
        if content is None:
            self.contents.pop((data_id, group), None)
        else:
            self.contents[data_id, group] = content
        self.watched(data_id, group).publish(content)

    def watched(self, data_id: str, group: str) -> Latest[str | None]:
        latest = self._latest.get((data_id, group))
        if latest is None:
            latest = self._latest[data_id, group] = Latest()
            latest.publish(self.contents.get((data_id, group)))
        return latest


class MemoryNacosConfigClient(NacosConfigClient):
    _configs: typing.ClassVar[NacosConfigs]

    def __init__(self, url: URL) -> None:
        super().__init__(url)
        self.closed = False
        self._configs.clients.append(self)

    async def get(self, data_id: str, group: str) -> str | None:
        return self._configs.contents.get((data_id, group))

    async def update(self, data_id: str, group: str, change: Callable[[str | None], str]) -> None:
        current = self._configs.contents.get((data_id, group))
        content = change(current)
        if content != current:
            self._configs.writes.append((data_id, group))
            self._configs.put(data_id, group, content)
            if self._configs.replacing:
                self._configs.put(data_id, group, self._configs.replacing.pop(0))

    @asynccontextmanager
    async def watch(self, data_id: str, group: str) -> AsyncGenerator[AsyncIterator[str | None]]:
        yield aiter(self._configs.watched(data_id, group))

    async def aclose(self) -> None:
        self.closed = True

    async def __aenter__(self) -> Self:
        return self


# Real time an idle event loop waits for I/O before its clock jumps, so that bytes between its sockets arrive first.
_SETTLE = 0.005
# Bytes read at once of those the poller sent itself; it sends one for each wait.
_PROBE_READ = 4096

_Poller = asyncio.IocpProactor if sys.platform == "win32" else selectors.DefaultSelector  # ty: ignore[unresolved-attribute]
_Loop = asyncio.ProactorEventLoop if sys.platform == "win32" else asyncio.SelectorEventLoop  # ty: ignore[unresolved-attribute]


class _JumpingPoller(_Poller):
    """Waits for I/O, and moves its clock to the next timer of its loop when none comes and no thread works for it.

    Before each wait it sends a byte over a loopback connection of its own. The clock moves only once that byte
    has arrived, as do then the bytes the loop wrote to its loopback sockets before: a host that is slow to carry
    them so delays the jump, and no deadline passes while what would have met it is on its way.
    """

    def __init__(self, working: Callable[[], bool]) -> None:
        super().__init__()
        self.now = 0.0
        self._working = working
        # The loopback connection, made for the first wait, and the bytes sent over it that have not arrived.
        self._probe: tuple[socket.socket, socket.socket] | None = None
        self._probing = 0

    def select(self, timeout: float | None = None) -> typing.Any:
        # Without a timeout the loop waits for I/O alone; with a zero one it has callbacks ready.
        if not timeout:
            return super().select(timeout)
        if self._probe is None:
            self._probe = _loopback_pair()
        sending, receiving = self._probe
        self._probing += sending.send(b"\0")
        events = super().select(min(timeout, _SETTLE))
        with suppress(BlockingIOError):
            self._probing -= len(receiving.recv(_PROBE_READ))
        if not events and not self._probing and not self._working():
            self.now += timeout
        return events

    def close(self) -> None:
        if self._probe is not None:
            for end in self._probe:
                end.close()
            self._probe = None
        super().close()


def _loopback_pair() -> tuple[socket.socket, socket.socket]:
    """Return the two ends of a TCP connection over the loopback interface, neither of which blocks."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        sending = socket.create_connection(listener.getsockname()[:2])
        receiving, _ = listener.accept()
    sending.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sending.setblocking(False)
    receiving.setblocking(False)
    return sending, receiving


class VirtualClockLoop(_Loop):
    """The default event loop of the platform, on a clock that starts at 0 and moves only while every task waits.

    A deadline then passes exactly when it is due, whatever the speed or clock of the host.
    """

    def __init__(self) -> None:
        self._poller = _JumpingPoller(self._working)
        super().__init__(self._poller)
        # Timers this close to due run at once; the resolution of the host's clock, 15.6 ms on Windows, would run them
        # early, while a jump lands on them to within a rounding.
        self._clock_resolution = 1e-9
        # The functions running in an executor, or waiting for a thread to run them in.
        self._executing = 0
        self._executing_lock = threading.Lock()
        # The threads of AnyIO, which the tests give the loop from inside a task.
        self.thread_limiter: anyio.CapacityLimiter | None = None
        # Connects to this host under way, which a busy host may take longer than the settle time to finish.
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
        # A function counts until it returns in its thread, even after its future was cancelled; one cancelled before
        # it started counts until then.
        started = False

        def run() -> typing.Any:
            nonlocal started
            with self._executing_lock:
                started = True
            try:
                return func(*args)
            finally:
                with self._executing_lock:
                    self._executing -= 1

        def never_started(_: object) -> None:
            nonlocal started
            with self._executing_lock:
                if not started:
                    started = True
                    self._executing -= 1

        with self._executing_lock:
            self._executing += 1
        future = super().run_in_executor(executor, run)
        future.add_done_callback(never_started)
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


_AGAINST_SERVERS = ("zookeeper", "nacos")
# Seconds of virtual time, and of real time, that an asynchronous test runs at most.
_TEST_TIMEOUT = 10


@pytest.fixture
def anyio_backend(request: pytest.FixtureRequest) -> tuple[str, dict[str, typing.Any]]:
    """The virtual clock, except in a test that waits for a server, a thread or a process, which run in real time."""
    if any(request.node.get_closest_marker(marker) for marker in (*_AGAINST_SERVERS, "real_clock")):
        return "asyncio", {}
    return "asyncio", {"loop_factory": VirtualClockLoop}


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> Generator[None, object, object]:
    """Fail an asynchronous test instead of hanging when an asynchronous invariant breaks.

    The bound holds while the test function runs, inside the task that runs it, so that it fails the test and
    leaves the fixtures of the test to close. A test against a real ZooKeeper or Nacos runs at the server's pace and
    bounds its own waits.
    """
    test = pyfuncitem.obj
    if inspect.iscoroutinefunction(test) and not any(
        pyfuncitem.get_closest_marker(marker) for marker in _AGAINST_SERVERS
    ):
        pyfuncitem.obj = _bounded(test)
    try:
        return (yield)
    finally:
        pyfuncitem.obj = test


def _bounded(test: Callable[..., typing.Awaitable[object]]) -> Callable[..., typing.Awaitable[None]]:
    async def bounded(**kwargs: object) -> None:
        with anyio.fail_after(_TEST_TIMEOUT) as scope:
            # A test that keeps its event loop busy never moves the clock, so it fails after as long in real time.
            loop = asyncio.get_running_loop()
            watchdog = threading.Timer(
                _TEST_TIMEOUT, loop.call_soon_threadsafe, (setattr, scope, "deadline", -math.inf)
            )
            watchdog.start()
            try:
                await test(**kwargs)
            finally:
                watchdog.cancel()

    return bounded


@pytest.fixture(autouse=True)
async def _event_loop_of_test(anyio_backend: object, request: pytest.FixtureRequest) -> AsyncIterator[None]:
    """Prepare the event loop of a test, and release what a test against Nacos leaves before the loop closes.

    The virtual clock holds still while a thread of AnyIO works for the test.

    After a test against Nacos, the channels of grpcio that it leaves are released before its event loop closes.
    The Nacos SDK calls through grpcio, which keeps one completion queue for the process while any of its channels
    lives, and a channel lives in a reference cycle until a collection. A queue that outlives the event loop of a
    test delivers to it the events of its calls once it is closed, in the event loop of a later test.
    """
    loop = asyncio.get_running_loop()
    if isinstance(loop, VirtualClockLoop):
        loop.thread_limiter = anyio.to_thread.current_default_thread_limiter()

    yield

    if request.node.get_closest_marker("nacos"):
        gc.collect()


@pytest.fixture
def request_headers():
    return _H2_REQUEST_HEADERS


@pytest.fixture
def response_headers():
    return _H2_RESPONSE_HEADERS


@pytest.fixture
def h2_url():
    return _h2_url


@pytest.fixture
def isolated_extensions(monkeypatch) -> None:
    """Start from a fresh view of the shared extensions so the test's registrations are undone."""
    monkeypatch.setattr(extensions, "_points", {})


@pytest.fixture
def memory_zookeeper(isolated_extensions) -> Ensemble:
    """An in-memory ensemble that URLs with ``client=memory`` connect to."""
    ensemble = Ensemble()
    extensions.register(ZookeeperClient, "memory", memory_client(ensemble))
    return ensemble


@pytest.fixture
def config_store(isolated_extensions) -> ConfigStore:
    """The configuration center ``memory``, registered on the shared extensions."""
    store = ConfigStore()
    extensions.register(ConfigCenter, "memory", store.create)
    return store


@pytest.fixture
def memory_nacos_config(isolated_extensions) -> NacosConfigs:
    """The Nacos config client ``memory``, registered on the shared extensions, and the configurations it holds."""
    configs = NacosConfigs()

    class Client(MemoryNacosConfigClient):
        _configs = configs

    extensions.register(NacosConfigClient, "memory", Client)
    return configs


class Point:
    """A class of a model library msgspec does not know, carried as "x,y" by the model `points`."""

    def __init__(self, x: int, y: int) -> None:
        self.x, self.y = x, y

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Point) and (self.x, self.y) == (other.x, other.y)


class PointSupport:
    def __init__(self, url: URL) -> None:
        pass

    def supports(self, cls: type) -> bool:
        return issubclass(cls, Point)

    def to_builtins(self, value: Any) -> Any:
        return f"{value.x},{value.y}"

    def from_builtins(self, cls: type, data: Any) -> Any:
        try:
            x, y = map(int, data.split(","))
        except (AttributeError, ValueError):
            raise ValueError("expected two integers apart by a comma") from None
        return cls(x, y)

    def schemas(
        self, entries: Sequence[tuple[type, Mode]], ref_template: str
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return [{"$ref": ref_template.format(name="Point")} for _ in entries], {"Point": {"type": "string"}}

    def fields(self, cls: type) -> tuple[ModelField, ...] | None:
        return (ModelField(key="x", type=int, required=True), ModelField(key="y", type=int, required=True))


@pytest.fixture
def points(isolated_extensions) -> type[Point]:
    """The model ``points``, registered on the shared extensions, and its class."""
    extensions.register(ModelSupport, "points", PointSupport)
    return Point


class _Steps:
    """Calls ``callback`` as an event loop begins its ``step``-th iteration from the moment it is armed."""

    def __init__(self, loop: asyncio.AbstractEventLoop, step: int, callback: Callable[[], None]) -> None:
        # A selector loop waits in its selector once per iteration, the proactor loop of Windows in its proactor.
        self._poller = getattr(loop, "_selector", None) or loop._proactor  # ty: ignore[unresolved-attribute]
        self._select = self._poller.select
        self._remaining = step
        self._callback = callback
        self.fired = False

    def arm(self) -> None:
        self._poller.select = self._step

    def disarm(self) -> None:
        self._poller.__dict__.pop("select", None)

    def _step(self, *args: Any, **kwargs: Any) -> Any:
        self._remaining -= 1
        if self._remaining == 0:
            self.fired = True
            self._callback()
            # The callback made work ready, which the loop runs once this wait returns, without waiting for I/O.
            return self._select(0)
        return self._select(*args, **kwargs)


@contextmanager
def no_leaks(
    *, sockets: bool = True, owned: Callable[[asyncio.Task[Any]], bool] = lambda task: False
) -> typing.Iterator[None]:
    """Fail when a task or a socket made inside the block is still open after it, once every task has settled.

    A task for which ``owned`` is true belongs to something that outlives the block, such as a client the block
    only uses, and is not counted.
    """
    tasks = asyncio.all_tasks()
    # Each socket made, with the stack that made it.
    opened: list[tuple[socket.socket, str]] = []
    init = socket.socket.__init__

    def recording(self: socket.socket, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        opened.append((self, "".join(traceback.format_stack(limit=8)[:-1])))

    if sockets:
        socket.socket.__init__ = recording  # ty: ignore[invalid-assignment]
    try:
        yield
    finally:
        if sockets:
            socket.socket.__init__ = init  # ty: ignore[invalid-assignment]
    leaked = [task.get_coro() for task in asyncio.all_tasks() - tasks if not owned(task)]
    assert not leaked, f"tasks left running: {leaked}"
    open_sockets = [f"{sock}\n{stack}" for sock, stack in opened if sock.fileno() != -1]
    assert not open_sockets, "sockets left open:\n" + "\n".join(open_sockets)


async def _cancel_at_every_step(
    run: Callable[[], typing.Awaitable[object]],
    check: Callable[[bool], typing.Awaitable[None]],
    *,
    limit: int = 400,
    sockets: bool = True,
    owned: Callable[[asyncio.Task[Any]], bool] = lambda task: False,
) -> int:
    """Run ``run`` once for each step ``k`` of the event loop, cancelling it as the loop begins its ``k``-th iteration.

    After each run, which ends either by cancellation or by completing, ``check`` receives whether the run
    completed and asserts what must hold of what it left; a task or, with ``sockets``, a socket that the run made
    and left open fails the sweep too, except a task for which ``owned`` is true. The sweep ends with the first ``k`` that no longer reaches the run, and
    returns the steps the run takes; more than ``limit`` of them fail it.
    """
    loop = asyncio.get_running_loop()
    # The first waits of a loop make sockets of its own.
    await anyio.sleep(0.001)

    for step in range(1, limit + 1):
        began = loop.time()
        try:
            with no_leaks(sockets=sockets, owned=owned):
                with anyio.CancelScope() as scope:
                    steps = _Steps(loop, step, scope.cancel)
                    steps.arm()
                    try:
                        await run()
                    finally:
                        steps.disarm()
                await anyio.wait_all_tasks_blocked()
            await check(not scope.cancelled_caught)
        except AssertionError as error:
            error.add_note(f"the run was cancelled as the loop began its step {step}")
            raise
        # The time of each run, which the deadline of the test would add up, starts over.
        if isinstance(loop, VirtualClockLoop):
            loop.rewind(began)
        if not steps.fired:
            assert step > 1, "the run ends before the loop takes a step"
            return step

    raise AssertionError(f"the run still takes steps after {limit}")


@pytest.fixture
def cancel_at_every_step():
    """Return `_cancel_at_every_step`, which cancels an operation after each of its event loop steps in turn."""
    return _cancel_at_every_step
