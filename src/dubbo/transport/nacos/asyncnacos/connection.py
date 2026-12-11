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

"""What the naming and configuration clients of asyncnacos share: their arguments, errors and watches."""

from collections.abc import AsyncIterator, Callable, Generator
from contextlib import contextmanager
from typing import TypeVar

import anyio

from dubbo.constants import ACCESS_KEY_KEY, BACKUP_KEY, NAMESPACE_KEY, SECRET_KEY_KEY, TIMEOUT_KEY
from dubbo.url import URL
from dubbo.utils import require_optional_dependency
from dubbo.utils.converters import comma_separated, milliseconds
from dubbo.utils.net import format_address

from ..exceptions import NacosError

with require_optional_dependency("asyncnacos", extra="nacos"):
    import asyncnacos
    from asyncnacos import AccessKeyAuth, AuthProvider, ClientArgs, PasswordAuth

__all__ = ["WatchedValues", "client_args", "translate_errors"]

T = TypeVar("T")
R = TypeVar("R")


def client_args(url: URL) -> ClientArgs:
    """Return the arguments of an asyncnacos client of the connection ``url`` names.

    With a user, the client logs in with the user and password; else, with
    ``accessKey``, it signs its requests with ``accessKey`` and
    ``secretKey``. asyncnacos gives a server without a port the port 8848.

    Raises:
        ValueError: ``timeout`` is not whole milliseconds, or ``accessKey``
            or ``secretKey`` is blank.
    """
    parameters = url.parameters
    auth: AuthProvider | None = None
    if url.username is not None:
        auth = PasswordAuth(url.username, url.password or "")
    elif ACCESS_KEY_KEY in parameters:
        auth = AccessKeyAuth(parameters[ACCESS_KEY_KEY], parameters.get(SECRET_KEY_KEY, ""))

    args = ClientArgs(
        servers=[format_address(url.host or "", url.port), *comma_separated(parameters.get(BACKUP_KEY, ""))],
        namespace=parameters.get(NAMESPACE_KEY, ""),
        auth=auth,
    )
    timeout = url.get_parameter(TIMEOUT_KEY, milliseconds, None)
    if timeout is not None:
        args["timeout"] = timeout
    return args


@contextmanager
def translate_errors(action: str) -> Generator[None]:
    """Raise what asyncnacos fails or refuses in the block as a `NacosError` that names ``action``.

    asyncnacos refuses with ``ValueError``, before sending it, what the
    server would refuse, such as a name with a character Nacos does not
    accept.
    """
    try:
        yield
    except (asyncnacos.NacosError, ValueError) as error:
        raise NacosError(f"cannot {action}: {error}") from error


class WatchedValues(AsyncIterator[R]):
    """What ``convert`` makes of each value that the iterator of an asyncnacos watch yields, the current one first.

    It neither raises nor ends: once the iterator of asyncnacos ends, as it
    does when its client closes, the next value never comes.
    """

    def __init__(self, values: AsyncIterator[T], convert: Callable[[T], R]) -> None:
        self._values = values
        self._convert = convert

    async def __anext__(self) -> R:
        try:
            value = await anext(self._values)
        except StopAsyncIteration:
            await anyio.sleep_forever()
            raise

        return self._convert(value)
