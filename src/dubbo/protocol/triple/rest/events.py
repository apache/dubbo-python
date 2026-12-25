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

"""Server-sent events, as the HTML standard defines them: how a server-streaming method answers over plain HTTP."""

import logging
from collections.abc import Callable
from http import HTTPStatus
from typing import Any

from dubbo.exceptions import HTTPError, RpcError, Status
from dubbo.rpc.context import incoming
from dubbo.rpc.stream import SendStream
from dubbo.transport.http.h1 import H1Error, H1ExchangeError
from dubbo.transport.http.h2 import H2UsageError
from dubbo.transport.http.h3 import H3UsageError
from dubbo.transport.http.headers import HttpHeader
from dubbo.utils.json import dump_json

from ..attachments import attachment_headers
from ..grpc.status import transport_error
from ..streams import TRANSPORT_ERRORS, Headers
from .exchange import Exchange

__all__ = ["EVENT_STREAM", "NO_CACHE", "EventStream", "event"]

_logger = logging.getLogger(__name__)

EVENT_STREAM = (HttpHeader.CONTENT_TYPE, b"text/event-stream")
# Keeps caches and proxies from holding the events back.
NO_CACHE = (b"cache-control", b"no-cache")
_ERROR = b"error"
# Invalid uses of a stream, such as overlapping sends, after which it still takes data.
_MISUSES = (H2UsageError, H3UsageError)


def event(data: bytes, name: bytes | None = None) -> bytes:
    """Return the event whose data is ``data``, UTF-8 text, and whose type is ``name``, ``message`` when absent."""
    # Each line of the data is a field of its own, which the client joins again.
    if b"\n" in data or b"\r" in data:
        data = b"\ndata: ".join(data.splitlines())
    if name is None:
        return b"data: %b\n\n" % data
    return b"event: %b\ndata: %b\n\n" % (name, data)


class EventStream(SendStream[Any]):
    """The messages a server-streaming method sends, each as one event of a ``text/event-stream`` response.

    The first message begins the response: 200 with ``headers`` and the
    response attachments set so far. Each message is the ``data`` of one
    event, as ``dump`` writes it, sent before `send` returns. A message
    ``dump`` cannot write raises what ``dump`` raises, and one larger than
    ``max_size`` bytes a 500 `HTTPError`; neither is sent.

    Attributes:
        started: Whether the response has begun.
        lost: The failure of the exchange that kept a message from the
            client, after which the response takes nothing more.
    """

    def __init__(
        self, exchange: Exchange, dump: Callable[[Any], bytes], headers: Headers, max_size: int | None
    ) -> None:
        self._exchange = exchange
        self._dump = dump
        self._headers = headers
        self._max_size = max_size
        self.started = False
        self.lost: Exception | None = None

    async def send(self, message: Any) -> None:
        data = self._dump(message)
        if self._max_size is not None and len(data) > self._max_size:
            _logger.error(
                "A message of %d bytes is larger than the %d a response may hold; its stream fails",
                len(data),
                self._max_size,
            )
            raise HTTPError(HTTPStatus.INTERNAL_SERVER_ERROR)

        try:
            if not self.started:
                head = (EVENT_STREAM, NO_CACHE, *self._headers, *_attachments())
                self.started = True
                await self._exchange.begin(HTTPStatus.OK, head)
            await self._exchange.send(event(data))
        except TRANSPORT_ERRORS as error:
            if not isinstance(error, _MISUSES):
                self.lost = error
            raise transport_error(error) from None
        except H1Error as error:
            if isinstance(error, H1ExchangeError):
                raise RpcError(Status.INTERNAL, str(error)) from None
            self.lost = error
            raise RpcError(Status.UNAVAILABLE, str(error)) from None

    async def fail(self, status: int, detail: Any) -> None:
        """Send the event that tells a begun response failed: ``error``, with the HTTP ``status`` and the ``detail`` of the failure."""
        try:
            data = dump_json({"status": status, "detail": detail})
        except (TypeError, ValueError):
            # A detail JSON cannot carry.
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            data = dump_json({"status": status, "detail": status.phrase})
        await self._exchange.send(event(data.encode(), _ERROR))


def _attachments() -> Headers:
    """Return the response attachments the running handler has set, as header fields; none outside a handler."""
    try:
        attachments = incoming().response_attachments
    except LookupError:
        return ()
    return tuple(attachment_headers(attachments)) if attachments else ()
