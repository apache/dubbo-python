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

"""How the implementations of the Nacos clients name what they store and write a configuration by compare-and-set."""

import random
from collections.abc import Awaitable, Callable

import anyio

from .exceptions import NacosError

__all__ = ["MISSING_MD5", "config_name", "service_name", "update_config"]

# The compare-and-set MD5 that stands for a configuration that does not exist. Nacos 2.3 to 3.0 do not guard the
# creation with it: of two writes that create a configuration at once, both may succeed, the last one winning.
MISSING_MD5 = "0"

# A compare-and-set that conflicts is tried again for up to 10 s, after a wait that doubles from 0.2 s to 1 s, of
# which a random half is spent, so that the next read comes after Nacos serves the write that won, 30 to 500 ms later.
_CAS_TIMEOUT = 10.0  # Seconds.
_CAS_FIRST_WAIT = 0.2  # Seconds.
_CAS_LAST_WAIT = 1.0  # Seconds.


def service_name(name: str) -> str:
    """Return the name under which Nacos stores the service or group ``name``."""
    return name.replace("$", "___")


def config_name(name: str) -> str:
    """Return the name under which Nacos stores the data ID or group ``name``."""
    return name.replace("$", "___").replace("/", "-")


async def update_config(
    data_id: str,
    read: Callable[[], Awaitable[tuple[str | None, str] | None]],
    write: Callable[[str, str], Awaitable[bool]],
    change: Callable[[str | None], str],
) -> None:
    """Replace the content of ``data_id`` with ``change`` of it, as `NacosConfigClient.update` does.

    ``read`` returns the content, ``None`` if it does not exist, and the MD5
    that a write of it expects. A declined read returns no pair and is retried.
    ``write`` writes the content if the stored
    one still has the MD5, and returns whether it did; one that did not, or
    whose outcome is unknown, reads again.

    Raises:
        NacosError: Reads or writes kept conflicting for ten seconds.
    """
    deadline = anyio.current_time() + _CAS_TIMEOUT
    wait = _CAS_FIRST_WAIT
    while True:
        result = await read()
        if result is not None:
            current, md5 = result
            content = change(current)
            if content == current or await write(content, md5):
                return

        # A conflict or a declined read reads again after a pause, unless the pause would end past the deadline.
        pause = random.uniform(wait / 2, wait)
        if anyio.current_time() + pause > deadline:
            raise NacosError(f"cannot write {data_id}: it kept changing")
        await anyio.sleep(pause)
        wait = min(wait * 2, _CAS_LAST_WAIT)
