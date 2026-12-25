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

"""The serving side of a call made over plain HTTP, with its arguments in the path, query, headers and body."""

import logging
from collections.abc import Collection, Iterable, Mapping
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qsl

import anyio
from multidict import MultiDict

from dubbo.constants import (
    REST_CASE_SENSITIVE_MATCH_KEY,
    REST_DISALLOWED_CONTENT_TYPES_KEY,
    REST_FORMAT_PARAMETER_NAME_KEY,
    REST_KEY,
    REST_SUFFIX_PATTERN_MATCH_KEY,
    REST_TRAILING_SLASH_MATCH_KEY,
)
from dubbo.exceptions import HTTPError, RpcError, Status
from dubbo.protocol.media import accepts, is_http, parse_media
from dubbo.rpc.definition import RpcType
from dubbo.rpc.invocation import Result
from dubbo.transport.http.h1 import H1Error, H1ServerExchange
from dubbo.transport.http.headers import BODILESS_STATUSES, HttpHeader, media_type
from dubbo.url import URL
from dubbo.utils.converters import boolean, comma_separated
from dubbo.utils.json import dump_json

from ..attachments import attachment_headers
from ..grpc.headers import is_grpc
from ..grpc.status import to_rpc_error
from ..headers import TripleHeader
from ..routes import ServedMethod, invoke
from ..settings import TripleSettings
from ..streams import TRANSPORT_ERRORS, Headers, HttpServerStream
from .cors import ORIGIN, REQUEST_METHOD, Cors
from .events import EVENT_STREAM, NO_CACHE, EventStream
from .exchange import JSON, Exchange, H1Exchange, StreamExchange
from .messages import BodyKind
from .openapi import OpenAPI
from .router import Found, RestRouter, RouteEntry, WrongMethod
from .routes import RoutedMethod, ServedRoute
from .transcoding import RouteMessages

__all__ = ["RestHandler"]

_logger = logging.getLogger(__name__)

# The HTTP status of each gRPC status, as google.rpc.Code documents them.
_HTTP_STATUS_BY_GRPC = {
    Status.OK: HTTPStatus.OK,
    Status.CANCELLED: 499,
    Status.UNKNOWN: HTTPStatus.INTERNAL_SERVER_ERROR,
    Status.INVALID_ARGUMENT: HTTPStatus.BAD_REQUEST,
    Status.DEADLINE_EXCEEDED: HTTPStatus.GATEWAY_TIMEOUT,
    Status.NOT_FOUND: HTTPStatus.NOT_FOUND,
    Status.ALREADY_EXISTS: HTTPStatus.CONFLICT,
    Status.PERMISSION_DENIED: HTTPStatus.FORBIDDEN,
    Status.RESOURCE_EXHAUSTED: HTTPStatus.TOO_MANY_REQUESTS,
    Status.FAILED_PRECONDITION: HTTPStatus.BAD_REQUEST,
    Status.ABORTED: HTTPStatus.CONFLICT,
    Status.OUT_OF_RANGE: HTTPStatus.BAD_REQUEST,
    Status.UNIMPLEMENTED: HTTPStatus.NOT_IMPLEMENTED,
    Status.INTERNAL: HTTPStatus.INTERNAL_SERVER_ERROR,
    Status.UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    Status.DATA_LOSS: HTTPStatus.INTERNAL_SERVER_ERROR,
    Status.UNAUTHENTICATED: HTTPStatus.UNAUTHORIZED,
}
_FORM = b"application/x-www-form-urlencoded"
# The fields of a CORS preflight request.
_PREFLIGHT_FIELDS = frozenset((ORIGIN, REQUEST_METHOD, b"access-control-request-headers"))
# Name the service group and version when Triple's own fields do not.
_REST_SERVICE_GROUP = "rest-service-group"
_REST_SERVICE_VERSION = "rest-service-version"


class RestHandler:
    """Serve ordinary JSON routes, streams of server-sent events and explicit unary Triple media over plain HTTP.

    A request reaches the method on its route, or a method without one on
    ``/{interface}/{method}`` with ``GET`` or ``POST`` while
    ``default_mapping`` is true, of the service whose group and version
    ``tri-service-group`` and ``tri-service-version`` name, or else
    ``rest-service-group`` and ``rest-service-version``; when they name
    none, of the service of the empty ones, else of the only service on
    the path; `RestMessages` tells where its arguments come from. A body is
    JSON, with ``content-type`` absent or a JSON media type, or for a method
    that takes form fields ``application/x-www-form-urlencoded``, and at
    most ``max-receive-message-size`` bytes. Header fields other than those
    of HTTP and Triple are the attachments of the call, as in gRPC, and the
    response attachments are fields of the response.

    The returned value is the JSON body of a response with the status of the
    route, 200 by default; a response of 204, 205 or 304, or to ``HEAD``,
    has no body. A failure is answered with a JSON object whose ``detail``
    tells what went wrong: the ``detail`` of a `dubbo.HTTPError` the call
    fails with, under its status and with its headers; the message of
    another `RpcError`, under the HTTP status google.rpc.Code gives its
    status; ``Internal Server Error`` under 500 for another exception, or
    for a ``detail`` JSON cannot carry; a list of what is wrong
    with the arguments, a body that is no JSON included, under 422; 404 for
    a path no method is on, 405 for a method the path does not take, 501 for
    a method plain HTTP cannot carry, 503 for one of a service no longer
    served here, 413 for a body too large and 415 for one of another media
    type. A gRPC request over HTTP/1.1 is answered 415, as
    gRPC needs HTTP/2 or HTTP/3.

    A server-streaming method is reached on its routes alone, and answers
    200 with server-sent events, ``text/event-stream``, as `EventStream`
    sends them: one for each message, when the method sends it. A failure
    before the first message is answered as that of a unary method. After
    it, an event named ``error`` ends the response, its data a JSON object
    of the ``status`` and the ``detail`` that answer would have had. A
    method that sends nothing answers 200 with an empty body, and ``HEAD``
    is answered so without calling the method. Each message is at most
    ``max-response-body-size`` bytes. The method is cancelled when the
    client goes.

    With ``openapi``, the OpenAPI document and its viewers are served as
    `OpenAPI` describes.

    With ``cors``, responses carry the CORS fields it gives, and a CORS
    preflight request is answered 204 for a method its path takes, 404 for
    a path no method is on, or 403 when ``cors`` or the path refuses it;
    without, every preflight request is answered 403.
    """

    def __init__(
        self,
        settings: TripleSettings,
        *,
        default_mapping: bool = True,
        cors: Cors | None = None,
        url: URL,
    ) -> None:
        self._settings = settings
        self._default_mapping = default_mapping
        self._cors = cors
        self._documents = OpenAPI.documents(url)
        prefix = f"{REST_KEY}."
        self._routing = {
            "case_sensitive": url.get_parameter(prefix + REST_CASE_SENSITIVE_MATCH_KEY, boolean, True),
            "trailing_slash": url.get_parameter(prefix + REST_TRAILING_SLASH_MATCH_KEY, boolean, True),
            "suffix": url.get_parameter(prefix + REST_SUFFIX_PATTERN_MATCH_KEY, boolean, False),
        }
        self._format = url.parameters.get(prefix + REST_FORMAT_PARAMETER_NAME_KEY)
        blocked = url.get_parameter(prefix + REST_DISALLOWED_CONTENT_TYPES_KEY, comma_separated, ())
        self._blocked = {value.lower().encode("ascii") for value in blocked}
        self._router = RestRouter(())
        self._retired = RestRouter(())

    def update(self, served: Collection[RoutedMethod], retired: Iterable[RoutedMethod]) -> None:
        """Route requests to ``served``, and answer those of ``retired``, whose services are no longer served, with 503.

        Each is a method with the routes it is on.

        Raises:
            ValueError: Two methods take the same HTTP method on paths of the
                same shape, for the same group and version.
        """
        router = RestRouter(self._endpoints(served), **self._routing)
        self._retired = RestRouter(self._endpoints(retired), unique=False, **self._routing)
        self._router = router
        for document in self._documents:
            document.update(served, default_mapping=self._default_mapping)

    async def serve_exchange(self, exchange: H1ServerExchange) -> None:
        """Serve the HTTP/1.1 request of ``exchange``."""
        await self._serve(H1Exchange(exchange))

    async def serve_stream(
        self, stream: HttpServerStream, fields: Mapping[bytes, bytes], attachments: MultiDict[str | bytes]
    ) -> None:
        """Serve the plain HTTP request on ``stream``, whose request headers split into ``fields`` and ``attachments``."""
        await self._serve(StreamExchange(stream, fields, attachments))

    def _endpoints(self, served: Iterable[RoutedMethod]) -> list[RouteEntry]:
        endpoints = []
        for method, routes in served:
            for rest in routes:
                # A method without its own route is on /{interface}/{method} while the default mapping is on.
                if rest.default and not self._default_mapping:
                    continue
                endpoints.append(
                    RouteEntry(
                        path=rest.route.path,
                        methods=rest.route.methods,
                        group=method.service.group,
                        version=method.service.version,
                        target=(method, rest),
                    )
                )
        return endpoints

    async def _serve(self, exchange: Exchange) -> None:
        head = exchange.method == b"HEAD"
        # The OpenAPI document and its viewers are answered as they are, before any route.
        for document in self._documents:
            answer = document.respond(exchange.method, exchange.target)
            if answer is None:
                continue
            status, headers, body = answer
            status, headers, body = self._bounded(status, headers, body)
            headers = (*headers, (HttpHeader.CONTENT_LENGTH, b"%d" % len(body)))
            await exchange.respond(status, headers, None if head or not body else body)
            return
        origin = _field(exchange.headers, ORIGIN)
        preflight = exchange.method == b"OPTIONS" and origin is not None and _field(exchange.headers, REQUEST_METHOD)
        # Every response to a cross-origin call, an error too, carries CORS fields, so the page can read it.
        cors = () if self._cors is None or preflight else self._cors.response_headers(origin)
        # A response uses the selected codec on success and JSON for errors.
        try:
            try:
                answer = self._preflight(exchange) if preflight else await self._call(exchange, cors)
            except HTTPError as error:
                answer = error.status_code, _encode_headers(error.headers), _detail(error.detail)
        except (*TRANSPORT_ERRORS, H1Error):
            # The request or its connection failed; nothing more can be sent on it.
            raise
        except Exception:
            _logger.exception("Serving a plain HTTP request to %r failed", exchange.target)
            # A response already begun cannot be replaced by a 500.
            if exchange.responded:
                raise
            answer = HTTPStatus.INTERNAL_SERVER_ERROR, (), _detail("Internal Server Error")

        # A stream of events has answered by itself.
        if answer is None:
            return
        status, headers, body = self._bounded(*answer)
        headers = (*headers, *cors)
        if status in BODILESS_STATUSES:
            await exchange.respond(status, headers, None)
            return
        # A response to HEAD has the headers of the response to GET, without its body.
        headers = (
            exchange.response_type if status < 400 else JSON,
            (HttpHeader.CONTENT_LENGTH, b"%d" % len(body)),
            *headers,
        )
        await exchange.respond(status, headers, None if head else body)

    def _bounded(self, status: int, headers: Headers, body: bytes) -> tuple[int, Headers, bytes]:
        limit = self._settings.max_response_body_size
        if limit is not None and len(body) > limit:
            return status if status >= 400 else HTTPStatus.INTERNAL_SERVER_ERROR, (), b""
        return status, headers, body

    async def _call(self, exchange: Exchange, cors: Headers) -> tuple[int, Headers, bytes] | None:
        """Return the status, headers and body of the response to a call; raise `HTTPError` when the method cannot be called.

        ``None`` means the call answered by itself, with a stream of events
        that began with the ``cors`` fields.
        """
        fields, attachments = exchange.fields, exchange.attachments
        if isinstance(exchange, H1Exchange) and is_grpc(fields.get(HttpHeader.CONTENT_TYPE)):
            raise HTTPError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "gRPC is served over HTTP/2 and HTTP/3")

        # 1. Find the method on the path of the target.
        query, endpoint, variables = self._find(exchange, exchange.method.decode("latin-1"))

        if self._format:
            for key, value in parse_qsl(query.decode("utf-8", "replace")):
                if key == self._format and value.lower() not in ("json", "application/json"):
                    raise HTTPError(HTTPStatus.NOT_ACCEPTABLE, "only JSON responses are available")

        # 2. Check the body against the method before reading it.
        served: ServedMethod
        rest: ServedRoute
        served, rest = endpoint.target
        if served.formats is not None:
            raw = fields.get(HttpHeader.CONTENT_TYPE, b"").decode("latin1")
            media = parse_media(raw) if raw else None
            if rest.default:
                if media is None or not is_http(media) or media not in served.formats:
                    raise HTTPError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported Triple content type")
                return await self._explicit(exchange, served, media)
            if not served.json:
                raise HTTPError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "JSON is disabled for this method")
        messages = rest.messages
        if messages is None:
            raise HTTPError(HTTPStatus.NOT_IMPLEMENTED, f"cannot be called over plain HTTP: {rest.unbound}")
        self._check_body(messages, fields)
        # 3. Read the body, bind the arguments and call the method, counted as running
        # so that a graceful shutdown waits for it.
        with served.service.running():
            body = await self._read(exchange)
            arguments = messages.arguments(variables, query, exchange.headers, body)
            if served.method.rpc_type is RpcType.SERVER_STREAM:
                return await self._stream(exchange, served, messages, arguments, cors)
            try:
                result = await invoke(served, arguments, attachments, exchange.peer)
            except Exception as error:
                raise HTTPError(HTTPStatus.INTERNAL_SERVER_ERROR) from error

            # 4. Answer with the returned value, or the error; both carry the response attachments.
            headers = tuple(attachment_headers(result.attachments)) if result.attachments else ()
            if result.error is not None:
                return _failure(result.error, headers)
            status = rest.route.status_code
            if status in BODILESS_STATUSES:
                return status, headers, b""
            try:
                return status, headers, messages.dump_response(result.value)
            except (TypeError, ValueError):
                _logger.exception(
                    "The value %s.%s returned cannot be written as JSON", served.service.interface, served.method.name
                )
                return HTTPStatus.INTERNAL_SERVER_ERROR, headers, _detail("Internal Server Error")

    async def _stream(
        self,
        exchange: Exchange,
        served: ServedMethod,
        messages: RouteMessages,
        arguments: tuple[Any, ...],
        cors: Headers,
    ) -> tuple[int, Headers, bytes] | None:
        """Call the server-streaming method ``served`` with ``arguments`` and answer with the events it sends.

        Return the response of a call that sent no message, for the caller
        to send; ``None`` once the response has ended.
        """
        # A response to HEAD has the headers of the response to GET, whose length is not known, without its events.
        if exchange.method == b"HEAD":
            await exchange.respond(HTTPStatus.OK, (EVENT_STREAM, NO_CACHE, *cors), None)
            return None

        events = EventStream(exchange, messages.dump_response, cors, self._settings.max_response_body_size)
        try:
            result = await invoke(served, (*arguments, events), exchange.attachments, exchange.peer)
        except Exception as error:
            result = Result(error=error)
        # 1. The client no longer takes the response, which ends as its exchange failed.
        if events.lost is not None:
            raise events.lost
        # 2. No message was sent: the response is that of a unary method, with every response attachment.
        if not events.started:
            headers = tuple(attachment_headers(result.attachments)) if result.attachments else ()
            if result.error is not None:
                return _failure(result.error, headers)
            exchange.response_type = EVENT_STREAM
            return HTTPStatus.OK, (NO_CACHE, *headers), b""
        # 3. The response has begun: an event tells a failure, and the body ends.
        if result.error is not None:
            await events.fail(*_status(result.error))
        await exchange.end()
        return None

    async def _explicit(self, exchange: Exchange, served: ServedMethod, media: str) -> tuple[int, Headers, bytes]:
        """Read one unframed RPC message and answer in the requested media type."""
        assert served.formats is not None
        codec = served.formats[media]
        accept = ",".join(value.decode("latin1") for name, value in exchange.headers if name == b"accept")
        if accept and not accepts(accept, media):
            raise HTTPError(HTTPStatus.NOT_ACCEPTABLE, "the requested response type is excluded")
        if any(value.lower() != b"identity" for name, value in exchange.headers if name == b"content-encoding"):
            raise HTTPError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported content encoding")
        exchange.attachments.popall("accept", None)
        timeout = exchange.fields.get(TripleHeader.SERVICE_TIMEOUT)
        if timeout is not None and (not timeout.isdigit() or len(timeout) > 19 or int(timeout) == 0):
            raise HTTPError(HTTPStatus.BAD_REQUEST, "invalid tri-service-timeout")
        with served.service.running(), anyio.move_on_after(int(timeout) / 1000 if timeout else None) as scope:
            data = await self._read(exchange)
            try:
                arguments = codec.request.decode(data)
            except (TypeError, ValueError):
                raise HTTPError(HTTPStatus.BAD_REQUEST, "invalid Triple request body") from None
            result = await invoke(served, arguments, exchange.attachments, exchange.peer)
            headers = tuple(attachment_headers(result.attachments)) if result.attachments else ()
            if result.error is not None:
                return _failure(result.error, headers)
            exchange.response_type = (HttpHeader.CONTENT_TYPE, media.encode("ascii"))
            return HTTPStatus.OK, headers, codec.response.encode((result.value,))
        assert scope.cancelled_caught
        raise HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "Triple request timed out")

    def _preflight(self, exchange: Exchange) -> tuple[int, Headers, bytes]:
        """Return the 204 response to a CORS preflight request for a method on its path; raise 403 to refuse it."""
        requested = (_field(exchange.headers, REQUEST_METHOD) or b"").decode("latin-1").strip()
        # The request that follows names its group and version, which the preflight request does not carry.
        path = _path(exchange)[0]
        match self._router.find(requested, path, None, None, any_service=True):
            case Found():
                pass
            case WrongMethod():
                # The path is served, but not with the method the page asks for.
                raise HTTPError(HTTPStatus.FORBIDDEN, "the CORS request is not allowed")
            case _:
                if isinstance(self._retired.find(requested, path, None, None, any_service=True), Found):
                    raise HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "the service is no longer served here")
                raise HTTPError(HTTPStatus.NOT_FOUND)
        fields = {name: value for name, value in exchange.headers if name in _PREFLIGHT_FIELDS}
        headers = None if self._cors is None else self._cors.preflight(fields)
        if headers is None:
            raise HTTPError(HTTPStatus.FORBIDDEN, "the CORS request is not allowed")
        return HTTPStatus.NO_CONTENT, headers, b""

    def _find(self, exchange: Exchange, method: str) -> tuple[bytes, RouteEntry, dict[str, str]]:
        """Return the query of the target of ``exchange``, the endpoint of ``method`` on its path, and its variables.

        Raises:
            HTTPError: 400 for a target that is no path or a group or version
                that is no UTF-8, 405 when the path takes other HTTP methods,
                503 when its service was unexported, else 404.
        """
        fields, attachments = exchange.fields, exchange.attachments
        path, query = _path(exchange)
        # The rest-service-* attachments are taken out, so the method does not see them.
        group = _name(fields.get(TripleHeader.SERVICE_GROUP), attachments.popone(_REST_SERVICE_GROUP, None))
        version = _name(fields.get(TripleHeader.SERVICE_VERSION), attachments.popone(_REST_SERVICE_VERSION, None))

        # 1. The service the request names, the empty group and version when it names none, served or retired.
        found = self._router.find(method, path, group, version)
        if found is None:
            if isinstance(self._retired.find(method, path, group, version), Found):
                raise HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "the service is no longer served here")
            # 2. For a request that names neither, the only service on the path, served or retired.
            if group is None and version is None:
                found = self._router.find_alone(method, path)
                if found is None and isinstance(self._retired.find_alone(method, path), Found):
                    raise HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "the service is no longer served here")

        match found:
            case Found(endpoint, variables):
                return query, endpoint, variables
            case WrongMethod(allowed):
                raise HTTPError(HTTPStatus.METHOD_NOT_ALLOWED, headers={"allow": ", ".join(sorted(allowed))})
            case _:
                raise HTTPError(HTTPStatus.NOT_FOUND)

    def _check_body(self, messages: RouteMessages, fields: Mapping[bytes, bytes]) -> None:
        """Refuse a body of the wrong media type, or one its declared length shows too large, before reading it."""
        max_size = self._settings.max_body_size
        length = fields.get(HttpHeader.CONTENT_LENGTH)
        # A content-length that is no number is skipped here; reading the body checks the size.
        if length is not None and length.isdigit() and int(length) > max_size:
            raise HTTPError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"the body is larger than {max_size} bytes")
        if self._blocked and media_type(fields.get(HttpHeader.CONTENT_TYPE)) in self._blocked:
            raise HTTPError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "the request media type is disabled")
        # A method that takes no body, or an empty body, accepts any media type.
        if messages.body is BodyKind.NONE or length == b"0":
            return
        essence = media_type(fields.get(HttpHeader.CONTENT_TYPE))
        if messages.body is BodyKind.FORM:
            if essence != _FORM:
                raise HTTPError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "the body must be application/x-www-form-urlencoded")
        elif not _is_json(essence):
            raise HTTPError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "the body must be JSON")

    async def _read(self, exchange: Exchange) -> bytes:
        max_size = self._settings.max_body_size
        # One byte more than the limit tells a body over it, as one without content-length can be.
        body = await exchange.read(max_size + 1)
        if len(body) > max_size:
            raise HTTPError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"the body is larger than {max_size} bytes")
        return body


def _field(headers: Headers, name: bytes) -> bytes | None:
    """Return the value of the header field ``name``, if the request has it."""
    return next((value for key, value in headers if key == name), None)


def _name(field: bytes | None, attachment: Any) -> str | None:
    """Return the group or version a request names in a Triple field, else in an attachment."""
    if field is None:
        return None if attachment is None else str(attachment)
    try:
        return field.decode()
    except UnicodeDecodeError:
        raise HTTPError(HTTPStatus.BAD_REQUEST, "the service group and version must be UTF-8") from None


def _failure(error: Exception, headers: Headers) -> tuple[int, Headers, bytes]:
    """Return the response to a call that failed with ``error``, telling its message only when the method chose it."""
    status, detail = _status(error)
    if isinstance(error, HTTPError):
        headers = (*headers, *_encode_headers(error.headers))
    return status, headers, _detail(detail)


def _status(error: Exception) -> tuple[int, Any]:
    """Return the HTTP status and the detail that tell a call failed with ``error``."""
    if isinstance(error, HTTPError):
        return error.status_code, error.detail
    if not isinstance(error, RpcError):
        return HTTPStatus.INTERNAL_SERVER_ERROR, "Internal Server Error"
    rpc_error = to_rpc_error(error)
    return _HTTP_STATUS_BY_GRPC.get(rpc_error.status, HTTPStatus.INTERNAL_SERVER_ERROR), rpc_error.message


def _encode_headers(headers: Mapping[str, str]) -> Headers:
    """Return the fields of ``headers``, each name in lower case and each value in Latin-1."""
    return tuple((name.lower().encode("ascii"), value.encode("latin-1")) for name, value in headers.items())


def _is_json(essence: bytes | None) -> bool:
    """Whether the media type ``essence`` is JSON: absent, ``application/json`` or ``application/*+json``."""
    if essence is None:
        return True
    return essence == b"application/json" or (essence.startswith(b"application/") and essence.endswith(b"+json"))


def _detail(detail: Any) -> bytes:
    return dump_json({"detail": detail}).encode()


def _path(exchange: Exchange) -> tuple[str, bytes]:
    """Return the path of the target of ``exchange``, percent-encoded as sent, and its query.

    Raises:
        HTTPError: 400 for a target that is no path.
    """
    raw_path, _, query = exchange.target.partition(b"?")
    if not raw_path.startswith(b"/"):
        raise HTTPError(HTTPStatus.BAD_REQUEST, "the request target must be a path")
    return raw_path.decode("utf-8", "replace"), query
