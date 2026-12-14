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

import hashlib
import logging
import random
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Self

import anyio

from dubbo.url import URL
from dubbo.utils import Latest, require_optional_dependency

from ..base import NacosConfigClient
from ..exceptions import NacosError
from .connection import call, client_config, connect, release

with require_optional_dependency("v2.nacos", extra="nacos"):
    from v2.nacos import ConfigParam, NacosConfigService, NacosException
    from v2.nacos.common.nacos_exception import SERVER_ERROR

__all__ = ["SdkNacosConfigClient"]

_logger = logging.getLogger(__name__)


# A compare-and-set that conflicts is tried again for up to 10 s, after a wait that doubles from 0.2 s to 1 s, of
# which a random half is spent, so that the next read comes after Nacos serves the write that won, 30 to 500 ms later.
_CAS_TIMEOUT = 10.0  # Seconds.
_CAS_FIRST_WAIT = 0.2  # Seconds.
_CAS_LAST_WAIT = 1.0  # Seconds.
# What the error message of Nacos starts with when the compare-and-set of a write fails.
_CAS_CONFLICT = "Cas publish fail"
# The compare-and-set MD5 that stands for a configuration that does not exist.
_MISSING_MD5 = "0"
# The characters, besides letters and digits, that Nacos accepts in a data ID or a group.
_NAME_PUNCTUATION = frozenset("_-.:")


class SdkNacosConfigClient(NacosConfigClient):
    """A ``NacosConfigClient`` backed by the configuration service of nacos-sdk-python, the official client.

    The SDK reconnects by itself, and then watches again. A data ID or group
    that Nacos refuses, such as one with ``*``, holds no configuration: it is
    read as ``None`` and watched as ``None`` that never changes, with one
    warning, since Nacos would fail the other watches sent with it. An
    update whose reads or writes keep conflicting with the writes of others
    fails after ten seconds.
    """

    def __init__(self, url: URL) -> None:
        super().__init__(url)
        self._settings = client_config(url)
        self._config: NacosConfigService | None = None
        self._refused: set[tuple[str, str]] = set()

    async def get(self, data_id: str, group: str) -> str | None:
        config = self._connected()
        data_id, group = _name(data_id), _name(group)
        if not self._accepted(data_id, group):
            return None

        return await self._read(config, data_id, group)

    async def update(self, data_id: str, group: str, change: Callable[[str | None], str]) -> None:
        config = self._connected()
        data_id, group = _name(data_id), _name(group)

        deadline = anyio.current_time() + _CAS_TIMEOUT
        wait = _CAS_FIRST_WAIT
        while True:
            try:
                current = await self._read(config, data_id, group)
            except _Declined:
                # Nacos declines a read while another client writes the configuration.
                pass
            else:
                content = change(current)
                if content == current:
                    return

                expected = hashlib.md5(current.encode()).hexdigest() if current else _MISSING_MD5
                param = ConfigParam(data_id=data_id, group=group, content=content, cas_md5=expected)
                # The write applies only to the content read; a write that another made in between is a conflict.
                try:
                    if await call(config.publish_config(param), f"write {data_id}"):
                        return
                except NacosError as error:
                    if not _conflicts(error.__cause__):
                        raise

            # A conflict or a declined read reads again after a pause, unless the pause would end past the deadline.
            pause = random.uniform(wait / 2, wait)
            if anyio.current_time() + pause > deadline:
                raise NacosError(f"cannot write {data_id}: it kept changing")
            await anyio.sleep(pause)
            wait = min(wait * 2, _CAS_LAST_WAIT)

    @asynccontextmanager
    async def watch(self, data_id: str, group: str) -> AsyncGenerator[AsyncIterator[str | None]]:
        config = self._connected()
        latest: Latest[str | None] = Latest()
        notified = False

        async def changed(_tenant: str, _group: str, _data_id: str, content: str | None) -> None:
            nonlocal notified
            notified = True
            latest.publish(content or None)

        data_id, group = _name(data_id), _name(group)
        if not self._accepted(data_id, group):
            latest.publish(None)
            yield aiter(latest)
            return

        try:
            await call(config.add_listener(data_id, group, changed), f"watch {data_id}")
            # nacos-sdk-python 3.2.0 sends a new listener to the server at the next tick of its listen task, every
            # five seconds, or at once when woken, as this does; until then a change is not pushed.
            config.grpc_client_proxy.execute_config_listen_channel.put_nowait(None)
            # The SDK calls back only on a change; a change told while reading is newer than what was read.
            read = await self._read(config, data_id, group)
            if not notified:
                latest.publish(read)
            yield aiter(latest)
        finally:
            # nacos-sdk-python 3.2.0 keeps listening to the server for a configuration whose listeners are all removed.
            await release(config.remove_listener(data_id, group, changed), f"stop watching {data_id} in Nacos")

    async def aclose(self) -> None:
        config, self._config = self._config, None
        if config is not None:
            await release(_shut_down(config), f"disconnect from Nacos at {self.url.address} cleanly")

    async def __aenter__(self) -> Self:
        # The service, whose tasks run from the start, is kept before connecting, so that a start that fails or
        # is cancelled shuts them down.
        config = NacosConfigService(self._settings)
        try:
            await connect(config, self.url.address)
        except BaseException:
            await release(_shut_down(config), f"disconnect from Nacos at {self.url.address} cleanly")
            raise

        self._config = config
        return self

    def _accepted(self, data_id: str, group: str) -> bool:
        """Return whether Nacos accepts ``data_id`` and ``group``, warning once of each pair it refuses."""
        # An empty group is the SDK's default group.
        if _valid(data_id) and (not group or _valid(group)):
            return True

        if (data_id, group) not in self._refused:
            self._refused.add((data_id, group))
            _logger.warning(
                "Nacos accepts only letters, digits and %s in a data ID or group, so %s in %s holds no configuration",
                "".join(sorted(_NAME_PUNCTUATION)),
                data_id,
                group,
            )
        return False

    def _connected(self) -> NacosConfigService:
        if self._config is None:
            raise RuntimeError("the Nacos configuration client is not connected")
        return self._config

    @staticmethod
    async def _read(config: NacosConfigService, data_id: str, group: str) -> str | None:
        content = await call(config.get_config(ConfigParam(data_id=data_id, group=group)), f"read {data_id}")
        # nacos-sdk-python 3.2.0 answers a read that Nacos declines, as it does while the configuration is being
        # written, with the (content, key) pair of its local cache.
        if isinstance(content, tuple):
            content = content[0]
            if not content:
                raise _Declined(f"cannot read {data_id}: the server failed and the local cache holds nothing")

        # The SDK returns an empty text for a configuration that does not exist, which Nacos never stores.
        return content or None


class _Declined(NacosError):
    """Nacos declined a read, and the local cache holds no copy of the configuration."""


def _conflicts(error: BaseException | None) -> bool:
    return (
        isinstance(error, NacosException)
        and error.error_code == SERVER_ERROR
        and str(error.message).startswith(_CAS_CONFLICT)
    )


def _name(name: str) -> str:
    return name.replace("$", "___").replace("/", "-")


def _valid(name: str) -> bool:
    # The names Nacos accepts: letters and digits of the Basic Multilingual Plane, its punctuation, and no
    # directory segment.
    return name not in ("", ".", "..") and all(
        ((char.isalpha() or char.isdecimal()) and char <= "\uffff") or char in _NAME_PUNCTUATION for char in name
    )


async def _shut_down(service: NacosConfigService) -> None:
    # In nacos-sdk-python 3.2, shutdown sets the stop flag and awaits the listener before closing the RPC clients.
    # Wake its five-second queue wait. Cancelling it during a request would cancel shutdown and leave the clients open.
    service.grpc_client_proxy.execute_config_listen_channel.put_nowait(None)
    await service.shutdown()
