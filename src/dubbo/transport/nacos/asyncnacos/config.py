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

import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Self

from dubbo.url import URL
from dubbo.utils import Latest, require_optional_dependency

from ..base import NacosConfigClient
from ..exceptions import NacosError
from ..storage import MISSING_MD5, config_name, update_config
from .connection import WatchedValues, client_args, translate_errors

with require_optional_dependency("asyncnacos", extra="nacos"):
    from asyncnacos import ConflictError, UnansweredError
    from asyncnacos.config import ConfigClient, ConfigItem

__all__ = ["AsyncnacosConfigClient"]

_logger = logging.getLogger(__name__)


class AsyncnacosConfigClient(NacosConfigClient):
    """A ``NacosConfigClient`` backed by the configuration client of asyncnacos.

    asyncnacos reconnects by itself, and then watches again. A data ID or
    group that it refuses, as Nacos would, such as one with ``*``, holds no
    configuration: it is read as ``None`` and watched as ``None`` that never
    changes, with one warning, and an update of it fails. A write of an
    update that gets no answer reads again, as one that conflicts does, and
    an update whose writes keep failing so fails after ten seconds. A watch
    that exits waits for the server up to the timeout, then leaves the rest
    to asyncnacos. It keeps no data on disk.
    """

    def __init__(self, url: URL) -> None:
        super().__init__(url)
        self._client = ConfigClient(**client_args(url))
        self._config: ConfigClient | None = None
        self._refused: set[tuple[str, str]] = set()

    async def get(self, data_id: str, group: str) -> str | None:
        config = self._connected()
        data_id, group = config_name(data_id), config_name(group)

        with translate_errors(f"read {data_id}"):
            try:
                return _content(await config.get(data_id, group=group))
            except ValueError:
                self._warn_refused(data_id, group)
                return None

    async def update(self, data_id: str, group: str, change: Callable[[str | None], str]) -> None:
        config = self._connected()
        data_id, group = config_name(data_id), config_name(group)

        async def read() -> tuple[str | None, str]:
            with translate_errors(f"read {data_id}"):
                item = await config.get(data_id, group=group)
            return (None, MISSING_MD5) if item is None else (item.content, item.md5)

        async def write(content: str, md5: str) -> bool:
            # The write applies only to the content read; a write that another made in between is a conflict, and
            # one that got no answer may have landed, which the next read shows.
            try:
                with translate_errors(f"write {data_id}"):
                    await config.publish(data_id, content, group=group, cas_md5=md5)
            except NacosError as error:
                if not isinstance(error.__cause__, ConflictError | UnansweredError):
                    raise
                return False
            return True

        await update_config(data_id, read, write, change)

    @asynccontextmanager
    async def watch(self, data_id: str, group: str) -> AsyncGenerator[AsyncIterator[str | None]]:
        config = self._connected()
        data_id, group = config_name(data_id), config_name(group)

        # asyncnacos refuses a name as the watch is made, before it sends anything.
        try:
            watching = config.watch(data_id, group=group)
        except ValueError:
            self._warn_refused(data_id, group)
            missing: Latest[str | None] = Latest()
            missing.publish(None)
            yield aiter(missing)
            return

        async with AsyncExitStack() as stack:
            with translate_errors(f"watch {data_id}"):
                items = await stack.enter_async_context(watching)
            yield WatchedValues(items, _content)

    async def aclose(self) -> None:
        config, self._config = self._config, None
        if config is not None:
            await config.__aexit__(None, None, None)

    async def __aenter__(self) -> Self:
        with translate_errors(f"connect to Nacos at {self.url.address}"):
            self._config = await self._client.__aenter__()
        return self

    def _connected(self) -> ConfigClient:
        if self._config is None:
            raise RuntimeError("the Nacos configuration client is not connected")
        return self._config

    def _warn_refused(self, data_id: str, group: str) -> None:
        """Warn, once for each pair, that ``data_id`` in ``group`` holds no configuration."""
        if (data_id, group) not in self._refused:
            self._refused.add((data_id, group))
            _logger.warning(
                "Nacos accepts only ASCII letters, digits and _-.: in a data ID or group, so %s in %s holds no "
                "configuration",
                data_id,
                group,
            )


def _content(item: ConfigItem | None) -> str | None:
    return None if item is None else item.content
