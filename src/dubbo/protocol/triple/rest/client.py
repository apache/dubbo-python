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

"""Unary Triple POST requests over a pooled HTTP/1.1 or HTTP/2 connection."""

import anyio

from dubbo.exceptions import RpcError, Status, status_of_http
from dubbo.protocol.media import parse_media
from dubbo.rpc.invocation import Invocation, Result
from dubbo.transport.http.h1 import H1ClientExchange, H1Error
from dubbo.transport.http.headers import HttpHeader

from ..attachments import attachment_headers, split_headers
from ..connection import TripleClient
from ..grpc.status import transport_error
from ..headers import TripleHeader
from ..messages import GrpcMessages
from ..settings import TripleSettings
from ..streams import TRANSPORT_ERRORS, Headers, HttpClientStream


class HttpMethod:
    """Send one unframed body. A response never selects a different codec."""

    def __init__(
        self,
        path: bytes,
        pseudo: Headers,
        fields: Headers,
        media: str,
        messages: GrpcMessages,
        settings: TripleSettings,
    ) -> None:
        self._path = path
        self._pseudo = (*pseudo, (HttpHeader.PATH, path))
        self._media = media
        self._headers = (
            (HttpHeader.CONTENT_TYPE, media.encode("ascii")),
            (b"accept", media.encode("ascii")),
            (TripleHeader.PROTOCOL_VERSION, b"1"),
            *fields,
        )
        self._messages = messages
        self._settings = settings

    async def call(self, client: TripleClient, invocation: Invocation, timeout: float) -> Result:
        """Return the decoded message or the failure of a single attempt."""
        try:
            data = self._messages.request.encode(invocation.arguments)
            limit = self._settings.max_send_message_size
            if len(data) > self._settings.max_body_size or (limit is not None and len(data) > limit):
                raise RpcError(Status.RESOURCE_EXHAUSTED, "HTTP request body is too large")
            remaining = min(timeout, anyio.current_effective_deadline() - anyio.current_time())
            if remaining <= 0:
                raise RpcError(Status.DEADLINE_EXCEEDED, "call deadline expired")
            headers = (
                *self._headers,
                (TripleHeader.SERVICE_TIMEOUT, str(max(1, int(remaining * 1000))).encode()),
                (HttpHeader.CONTENT_LENGTH, str(len(data)).encode()),
                *attachment_headers(invocation.attachments),
            )
            if client.http1 is not None:
                request = await client.http1.request(
                    b"POST", self._path, ((b"host", client.url.address.encode()), *headers), end_stream=not data
                )
                async with request:
                    if data:
                        await request.send_data(data, end_stream=True)
                    response = await request.receive_response()
                    while 100 <= response.status < 200 and response.status != 101:
                        response = await request.receive_response()
                    fields = tuple((k.lower(), v) for k, v in response.headers)
                    return await self._response(request, response.status, fields)
            stream = await client.open_stream((*self._pseudo, *headers), end_stream=not data)
            async with stream:
                if data:
                    await stream.send_data(data, end_stream=True)
                fields = await stream.receive_response()
                status = int(dict(fields)[HttpHeader.STATUS])
                while 100 <= status < 200:
                    fields = await stream.receive_response()
                    status = int(dict(fields)[HttpHeader.STATUS])
                return await self._response(stream, status, fields)
        except RpcError as error:
            return Result(error=error)
        except TRANSPORT_ERRORS as error:
            return Result(error=transport_error(error))
        except H1Error as error:
            return Result(error=RpcError(Status.UNAVAILABLE, str(error)))
        except (TypeError, ValueError) as error:
            return Result(error=RpcError(Status.INVALID_ARGUMENT, str(error)))

    async def _response(self, stream: HttpClientStream | H1ClientExchange, status: int, headers: Headers) -> Result:
        fields, attachments = split_headers(headers)
        if not 200 <= status < 300:
            code = {
                400: Status.INVALID_ARGUMENT,
                406: Status.FAILED_PRECONDITION,
                413: Status.RESOURCE_EXHAUSTED,
                415: Status.FAILED_PRECONDITION,
                504: Status.DEADLINE_EXCEEDED,
            }.get(status, status_of_http(status))
            raise RpcError(code, f"Triple HTTP request failed with status {status}")
        media = parse_media(fields.get(HttpHeader.CONTENT_TYPE, b"").decode("latin1"))
        if media != self._media:
            raise RpcError(Status.DATA_LOSS, "unexpected Triple response Content-Type")
        if attachments.get("content-encoding", "identity") != "identity":
            raise RpcError(Status.DATA_LOSS, "unsupported HTTP response encoding")
        limit = self._settings.max_message_size
        if self._settings.max_response_body_size is not None:
            limit = min(limit, self._settings.max_response_body_size)
        body = await stream.receive_data_exactly(limit + 1)
        if len(body) > limit:
            raise RpcError(Status.RESOURCE_EXHAUSTED, "HTTP response body is too large")
        try:
            value = self._messages.response.decode(body)[0]
        except (TypeError, ValueError) as error:
            raise RpcError(Status.DATA_LOSS, f"cannot decode the HTTP response: {error}") from None
        return Result(value=value, attachments=attachments)
