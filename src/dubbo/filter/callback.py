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

"""Local notifications around one logical reference call."""

import logging
import typing
from collections.abc import Mapping
from typing import cast

from dubbo.extension import extension_point, extensions
from dubbo.rpc.invocation import Invocation, Invoke, Result
from dubbo.url import METHOD_CALLBACKS, URL

__all__ = ["CallbackFilter", "MethodCallback"]

_logger = logging.getLogger(__name__)


@extension_point("apache_dubbo.method_callback")
class MethodCallback(typing.Protocol):
    """Observe a reference call once across retries.

    Each name creates one instance per reference. The callback runs in the
    calling task, potentially concurrently with other calls. Treat its
    inputs as read-only. Failure to notify does not change the RPC outcome.
    """

    async def notify(self, invocation: Invocation, result: Result | None) -> None:
        """Observe a call before submission (no result), on return or on error."""
        ...


class CallbackFilter:
    """Deliver the callbacks configured locally for each method."""

    def __init__(self, url: URL) -> None:
        names = cast(Mapping[str, Mapping[str, str]], url.attributes[METHOD_CALLBACKS])
        callbacks = {
            name: extensions.get(MethodCallback, name)() for name in {n for row in names.values() for n in row.values()}
        }
        self._callbacks = {
            method: {event: callbacks[name] for event, name in row.items()} for method, row in names.items()
        }

    async def invoke(self, call_next: Invoke, invocation: Invocation) -> Result:
        callbacks = self._callbacks.get(invocation.method)
        if not callbacks:
            return await call_next(invocation)
        await _notify(callbacks.get("on_invoke"), invocation, None)
        try:
            result = await call_next(invocation)
        except Exception as error:
            await _notify(callbacks.get("on_throw"), invocation, Result(error=error))
            raise
        await _notify(callbacks.get("on_throw" if result.error is not None else "on_return"), invocation, result)
        return result


async def _notify(callback: MethodCallback | None, invocation: Invocation, result: Result | None) -> None:
    if callback is not None:
        try:
            await callback.notify(invocation, result)
        except Exception as error:
            _logger.warning("Method callback failed (%s)", type(error).__name__)
