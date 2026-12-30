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

import typing
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Self

from dubbo.constants import BACKUP_KEY, CLIENT_KEY, SESSION_KEY, TIMEOUT_KEY
from dubbo.extension import Resource, extension_point, extensions
from dubbo.url import URL
from dubbo.utils.dialer import DialedResource
from dubbo.utils.net import split_address

__all__ = ["ZookeeperClient", "get_zookeeper_client"]

# The port of a host that names none.
_DEFAULT_PORT = 2181


@extension_point("apache_dubbo.transport.zookeeper", default="kazoo")
class ZookeeperClient(Resource, typing.Protocol):
    """Read, write and watch the nodes of one ZooKeeper ensemble.

    The implementation is created with a registry or configuration center
    URL and reads only its connection part: the host and port, 2181 if
    absent, then the ``host[:port]`` entries of ``backup``; ``timeout``, to
    connect and for each operation, and ``session``, for the session to
    survive without a connection, in milliseconds, 30000 and 60000 if
    absent; the user and password, which authenticate with digest and make
    the nodes the client creates open only to that user.

    Entering ``async with`` connects within ``timeout``, and closing
    disconnects. Paths are absolute, as in ``/dubbo/config``.

    Operations fail with ``ZookeeperError`` when the ensemble is unreachable,
    times out or refuses them. Missing and existing nodes are not errors;
    each operation states what it does with them.

    Attributes:
        url: The URL the instance was created with.
    """

    url: URL

    def __init__(self, url: URL) -> None:
        self.url = url

    async def get(self, path: str) -> bytes | None:
        """Return the data of the node at ``path``, or ``None`` if it does not exist."""
        ...

    def keep_ephemeral(self, path: str, data: bytes = b"") -> AbstractAsyncContextManager[None]:
        """Keep the ephemeral node at ``path`` with ``data``, creating missing parents, until the context exits.

        Entering creates the node, replacing one that exists, and exiting
        deletes it. Meanwhile the client creates it again in each new
        session, retrying after a delay while it cannot. A later keeper of
        the same path replaces the node and its data, and the earlier one
        then leaves the node on exiting. Entering is all or nothing: one
        that fails deletes what it may have created. An entry or an exit
        that is cancelled returns at once and stops creating the node again,
        but may leave the node to the session, which deletes it as the
        client closes; one after the client has closed has nothing left to
        delete.
        """
        ...

    def keep_persistent(self, path: str, data: bytes = b"") -> AbstractAsyncContextManager[None]:
        """Keep a persistent node until unregistration, even across session loss.

        A later keeper replaces the node's data. An earlier keeper must
        not delete that replacement on exit.
        """
        ...

    async def update(self, path: str, change: Callable[[bytes | None], bytes]) -> None:
        """Replace the data of the persistent node at ``path`` with ``change`` of its data.

        ``change`` receives ``None`` while the node does not exist, which is
        then created with its parents. When another client writes the node
        in between, ``change`` runs again on the new data. Data that
        ``change`` returns unchanged is not written. ``change`` may run in
        another thread, so it only computes the new data. A cancelled update
        returns at once, and the write it began may still complete.
        """
        ...

    def watch(self, path: str) -> AbstractAsyncContextManager[AsyncIterator[bytes | None]]:
        """Watch the data of the node at ``path`` until the context exits.

        The iterator yields the current data first, then the data after each
        change, with ``None`` while the node does not exist. Changes made
        while the consumer is busy may be skipped, but the latest is always
        yielded. The watch continues in new sessions. Only entering can
        fail, with ``ZookeeperError``: after it the iterator neither raises
        nor ends until the context exits.
        """
        ...

    def watch_children(self, path: str) -> AbstractAsyncContextManager[AsyncIterator[list[str]]]:
        """Watch the children of ``path`` until the context exits.

        The iterator yields the current names first, then the names after
        each change, with none while the node does not exist; the watch
        follows the node as it is deleted and created again, and continues
        in new sessions. Changes made while the consumer is busy may be
        skipped, but the latest is always yielded. Only entering can fail,
        with ``ZookeeperError``: after it the iterator neither raises nor
        ends until the context exits.
        """
        ...

    async def aclose(self) -> None:
        """Disconnect from the ensemble, which deletes the ephemeral nodes of the client."""
        ...

    async def __aenter__(self) -> Self:
        """Connect to the ensemble within ``timeout``."""
        ...


async def get_zookeeper_client(url: URL) -> ZookeeperClient:
    """Return the client of the ensemble a registry or configuration center URL names, the same for the same connection in its application.

    The ``client`` parameter names the implementation, ``kazoo`` if absent,
    installed with ``apache-dubbo[zookeeper]``. URLs that differ only in
    leaving out the default port 2181 or timeout of 30 seconds share it.
    Different timeouts require separate clients.

    The client returns at once and connects in the background; the
    application of ``url.scope`` disconnects it when it stops. An operation
    waits for the connection under way, and fails with ``ZookeeperError``
    when it fails. After a failed connection, operations fail at once with
    its error until the next attempt, 5 seconds later.

    Raises:
        ValueError: The URL has no host, a backup has a port that is no
            number, or a time is not positive whole milliseconds.
        ExtensionError: No implementation has the name in ``client``.
        RuntimeError: ``url`` belongs to no running application.
    """
    if url.host is None:
        raise ValueError(f"a ZooKeeper client needs a host: {url}")

    implementation = extensions.get(ZookeeperClient, url.parameters.get(CLIENT_KEY))
    parameters = url.parameters
    backups = parameters.get(BACKUP_KEY)
    hosts = [(url.host, url.port or _DEFAULT_PORT)]
    for entry in backups.split(",") if backups else ():
        host, port = split_address(entry.strip())
        hosts.append((host, int(port) if port else _DEFAULT_PORT))
    key = (
        implementation,
        tuple(hosts),
        url.username,
        url.password,
        parameters.get(SESSION_KEY),
        parameters.get(TIMEOUT_KEY, "30000"),
    )
    return await url.scope.share(key, lambda: _SharedClient(url, implementation))


class _SharedClient(DialedResource[ZookeeperClient], ZookeeperClient):
    """A client whose operations wait for the client of ``implementation``, which it opens in the background."""

    def __init__(self, url: URL, implementation: Callable[[URL], ZookeeperClient]) -> None:
        ZookeeperClient.__init__(self, url)
        DialedResource.__init__(self, lambda: implementation(url))

    async def get(self, path: str) -> bytes | None:
        return await (await self.opened()).get(path)

    @asynccontextmanager
    async def keep_ephemeral(self, path: str, data: bytes = b"") -> AsyncGenerator[None]:
        async with (await self.opened()).keep_ephemeral(path, data):
            yield

    @asynccontextmanager
    async def keep_persistent(self, path: str, data: bytes = b"") -> AsyncGenerator[None]:
        async with (await self.opened()).keep_persistent(path, data):
            yield

    async def update(self, path: str, change: Callable[[bytes | None], bytes]) -> None:
        await (await self.opened()).update(path, change)

    @asynccontextmanager
    async def watch(self, path: str) -> AsyncGenerator[AsyncIterator[bytes | None]]:
        async with (await self.opened()).watch(path) as values:
            yield values

    @asynccontextmanager
    async def watch_children(self, path: str) -> AsyncGenerator[AsyncIterator[list[str]]]:
        async with (await self.opened()).watch_children(path) as children:
            yield children
