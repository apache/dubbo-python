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

"""One plain HTTP request and its response, as the REST handler uses them over any HTTP version."""

import re
from collections.abc import Mapping

from multidict import MultiDict

from dubbo.transport.http.h1 import H1ServerExchange
from dubbo.transport.http.headers import HttpHeader

from ..attachments import split_headers
from ..streams import Headers, HttpServerStream

__all__ = ["JSON", "Exchange", "H1Exchange", "StreamExchange"]

JSON = (HttpHeader.CONTENT_TYPE, b"application/json")
# The scheme and authority of an absolute-form request target.
_ABSOLUTE_FORM = re.compile(rb"https?://[^/?]*", re.IGNORECASE)


class Exchange:
    """One request and its response, over any HTTP version.

    The response is sent whole by `respond`, or in parts by `begin`, any
    number of `send` and `end`.

    Attributes:
        method: The request method.
        target: The request target, in origin form.
        headers: The request header fields, names in lower case.
        fields: The header fields of HTTP and Triple, by name.
        attachments: The other header fields, the attachments of the call.
        peer: The address of the client.
        responded: Whether the response has begun.
        response_type: The ``content-type`` field of a response that
            returns a value.
    """

    method: bytes
    target: bytes
    headers: Headers
    fields: Mapping[bytes, bytes]
    attachments: MultiDict[str | bytes]
    peer: str | None
    responded = False
    response_type = JSON

    async def read(self, nbytes: int) -> bytes:
        """Return the request body, or its first ``nbytes`` bytes when it is longer."""
        raise NotImplementedError

    async def respond(self, status: int, headers: Headers, body: bytes | None) -> None:
        """Send the response; ``None`` sends none of a body, as to ``HEAD``, keeping its headers."""
        raise NotImplementedError

    async def begin(self, status: int, headers: Headers) -> None:
        """Send the status and header fields of a response whose body follows in parts, of no known length."""
        raise NotImplementedError

    async def send(self, data: bytes) -> None:
        """Send ``data`` as the next part of the body, waiting while the client takes no more."""
        raise NotImplementedError

    async def end(self) -> None:
        """End the body of a response sent in parts."""
        raise NotImplementedError


class H1Exchange(Exchange):
    """The request of an HTTP/1.1 exchange and its response."""

    def __init__(self, exchange: H1ServerExchange) -> None:
        request = exchange.request
        self._exchange = exchange
        self.method = request.method
        self.target = _origin_form(request.target)
        self.headers = tuple((name.lower(), value) for name, value in request.headers)
        self.fields, self.attachments = split_headers(self.headers)
        self.peer = exchange.peer

    async def read(self, nbytes: int) -> bytes:
        return await self._exchange.receive_data_exactly(nbytes)

    async def respond(self, status: int, headers: Headers, body: bytes | None) -> None:
        self.responded = True
        await self._exchange.send_response(status, headers, end_stream=not body)
        if body:
            await self._exchange.send_data(body, end_stream=True)

    async def begin(self, status: int, headers: Headers) -> None:
        self.responded = True
        await self._exchange.send_response(status, headers)

    async def send(self, data: bytes) -> None:
        await self._exchange.send_data(data)

    async def end(self) -> None:
        await self._exchange.end()


class StreamExchange(Exchange):
    """The request on an HTTP/2 or HTTP/3 stream and its response."""

    def __init__(
        self, stream: HttpServerStream, fields: Mapping[bytes, bytes], attachments: MultiDict[str | bytes]
    ) -> None:
        self._stream = stream
        self.method = fields.get(HttpHeader.METHOD, b"")
        self.target = fields.get(HttpHeader.PATH, b"")
        self.headers = stream.request_headers
        self.fields, self.attachments = fields, attachments
        self.peer = stream.peer

    async def read(self, nbytes: int) -> bytes:
        return await self._stream.receive_data_exactly(nbytes)

    async def respond(self, status: int, headers: Headers, body: bytes | None) -> None:
        self.responded = True
        await self._stream.send_response(((HttpHeader.STATUS, b"%d" % status), *headers), end_stream=not body)
        if body:
            await self._stream.send_data(body, end_stream=True)

    async def begin(self, status: int, headers: Headers) -> None:
        self.responded = True
        await self._stream.send_response(((HttpHeader.STATUS, b"%d" % status), *headers))

    async def send(self, data: bytes) -> None:
        await self._stream.send_data(data)

    async def end(self) -> None:
        await self._stream.end()


def _origin_form(target: bytes) -> bytes:
    """Return the path and query of an absolute-form request target, such as a proxy sends, RFC 9112 section 3.2.2."""
    match = _ABSOLUTE_FORM.match(target)
    if match is None:
        return target
    path = target[match.end() :]
    # The empty path is "/".
    return path if path.startswith(b"/") else b"/" + path
