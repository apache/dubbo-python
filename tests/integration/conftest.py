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

"""Fixtures of the tests that run real ZooKeeper or Nacos servers, which their variables name."""

import asyncio
import contextlib
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from anyio import to_thread
from kazoo.exceptions import NodeExistsError, NoNodeError

from dubbo.extension import ApplicationScope
from dubbo.protocol.triple import TripleProtocol
from dubbo.transport.zookeeper import get_zookeeper_client
from dubbo.transport.zookeeper.kazoo import KazooZookeeperClient
from dubbo.url import APPLICATION_SCOPE, URL

# The servers a marker needs, by the variable that holds their host:port.
_SERVERS = {"zookeeper": "DUBBO_TEST_ZOOKEEPER", "nacos": "DUBBO_TEST_NACOS"}


def pytest_runtest_setup(item: pytest.Item) -> None:
    for marker, variable in _SERVERS.items():
        if item.get_closest_marker(marker) and not os.environ.get(variable):
            pytest.skip(f"set {variable} to host:port")


@pytest.fixture
def zookeeper() -> str:
    """The host:port of the ZooKeeper that tests marked ``zookeeper`` use."""
    return os.environ[_SERVERS["zookeeper"]]


@pytest.fixture
def nacos() -> str:
    """The host:port of the Nacos that tests marked ``nacos`` use."""
    return os.environ[_SERVERS["nacos"]]


@pytest.fixture
def exported_urls(monkeypatch) -> list[URL]:
    """The URLs of the services exported over Triple, in export order."""
    urls = []
    export = TripleProtocol.export

    async def record(protocol, *args):
        exporter = await export(protocol, *args)
        urls.append(exporter.url)
        return exporter

    # Dubbo does not expose the port assigned to an exported service.
    monkeypatch.setattr(TripleProtocol, "export", record)
    return urls


class _NodesClient(KazooZookeeperClient):
    """A kazoo client with the node operations that only tests use, which the in-memory client has too."""

    async def children(self, path: str) -> list[str]:
        def children() -> list[str]:
            try:
                return self._kazoo.get_children(path)
            except NoNodeError:
                return []

        return await to_thread.run_sync(children)

    async def create(self, path: str, data: bytes = b"") -> None:
        def create() -> None:
            with contextlib.suppress(NodeExistsError):
                self._kazoo.create(path, data, makepath=True)

        await to_thread.run_sync(create)

    async def set(self, path: str, data: bytes) -> None:
        def set_() -> None:
            try:
                self._kazoo.set(path, data)
            except NoNodeError:
                self._kazoo.create(path, data, makepath=True)

        await to_thread.run_sync(set_)

    async def delete(self, path: str) -> None:
        def delete() -> None:
            with contextlib.suppress(NoNodeError):
                self._kazoo.delete(path)

        await to_thread.run_sync(delete)


@asynccontextmanager
async def _zk(address: str) -> AsyncIterator[Any]:
    """Yield a client of ``address`` with the node operations of `_NodesClient`, which disconnects on exit.

    With ``client=memory`` it is the in-memory client, in an application of its own.
    """
    url = URL.parse(address)
    if url.parameters.get("client") == "memory":
        async with ApplicationScope() as scope:
            yield await get_zookeeper_client(url.replace(attributes={APPLICATION_SCOPE: scope}))
        return

    async with _NodesClient(url) as client:
        yield client


async def _delete_tree(client: Any, path: str) -> None:
    """Delete the node at ``path`` and those under it, through a client that `_zk` yields."""
    for child in await client.children(path):
        await _delete_tree(client, f"{path}/{child}")
    await client.delete(path)


class NacosProxy:
    """A TCP proxy in front of the Nacos at ``target``, which a test cuts and restores.

    A Nacos client takes the port of its gRPC channel 1000 above the port it is given, so the proxy listens on two
    such ports, and forwards them to those of the server.
    """

    def __init__(self, target: str) -> None:
        host, _, port = target.rpartition(":")
        self._host, self._port = host, int(port)
        self._open: set[asyncio.StreamWriter] = set()
        self._servers: list[asyncio.Server] = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._cut = False
        self.address = ""

    async def start(self) -> None:
        while not self._servers:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            if port + 1000 > 65535:
                continue
            try:
                for offset in (0, 1000):
                    self._servers.append(await asyncio.start_server(self._accept(offset), "127.0.0.1", port + offset))
            except OSError:
                for server in self._servers:
                    server.close()
                    await server.wait_closed()
                self._servers.clear()
        self.address = f"127.0.0.1:{port}"

    def drop(self) -> None:
        """Break every connection through the proxy; the clients may connect again."""
        for writer in list(self._open):
            writer.transport.abort()

    def cut(self) -> None:
        """Break every connection, and refuse the next ones, as a server that is away does."""
        self._cut = True
        self.drop()

    def restore(self) -> None:
        self._cut = False

    async def aclose(self) -> None:
        for server in self._servers:
            server.close()
        self.drop()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _accept(self, offset: int):
        async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self._tasks.add(asyncio.current_task())
            try:
                if self._cut:
                    writer.transport.abort()
                    return
                try:
                    upstream_reader, upstream_writer = await asyncio.open_connection(self._host, self._port + offset)
                except OSError:
                    writer.transport.abort()
                    return
                self._open |= {writer, upstream_writer}
                await asyncio.gather(
                    self._pump(reader, upstream_writer), self._pump(upstream_reader, writer), return_exceptions=True
                )
                self._open -= {writer, upstream_writer}
            finally:
                self._tasks.discard(asyncio.current_task())

        return accept

    @staticmethod
    async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.transport.abort()


@pytest.fixture
async def nacos_proxy(nacos):
    """A proxy in front of the Nacos of the tests, for a test to cut and restore."""
    proxy = NacosProxy(nacos)
    await proxy.start()
    yield proxy
    await proxy.aclose()


@pytest.fixture
def zk():
    return _zk


@pytest.fixture
def delete_tree():
    return _delete_tree
