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

import enum
import re
from collections.abc import Iterable, Mapping
from functools import partial
from http import HTTPStatus
from http.client import responses
from types import MappingProxyType
from typing import Any

import anyio
from multidict import CIMultiDict

__all__ = ["DubboError", "EndOfStream", "HTTPError", "RemoteError", "RpcError", "Status"]

# A field name of RFC 9110, and a field value of its characters as Latin-1 writes them: no control but tab.
_FIELD_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_FIELD_VALUE = re.compile(r"[\t\x20-\x7e\x80-\xff]*")


class DubboError(Exception):
    """Base class for framework-defined exceptions."""


class EndOfStream(DubboError, anyio.EndOfStream):
    """Raised by `ReceiveStream.receive` once the other side has ended its messages; ``async for`` stops on it."""

    def __init__(self) -> None:
        super().__init__("the other side ended what it sends")

    def __reduce__(self) -> tuple[Any, ...]:
        return type(self), ()


class Status(enum.IntEnum):
    """Why a call ended: the gRPC status codes, which every protocol maps to its wire format.

    The framework itself ends a call with:

    - ``UNAVAILABLE``: no provider could take it: none was found, the
      connection failed or closed, a limit such as ``executes``, ``tps``
      or ``actives`` was reached, the provider stopped serving the service
      or, over the Dubbo protocol, serves no such service or method. The
      default ``failover`` cluster retries only this status, on another
      provider.
    - ``DEADLINE_EXCEEDED``: the ``timeout`` of a unary call passed.
    - ``PERMISSION_DENIED``: the call lacks the provider's ``token``.
    - ``UNIMPLEMENTED``: the contract of the reference has no such method
      or, over Triple, the provider never served such a service or method.
    - ``UNKNOWN``: the handler raised an exception that names no status.
    """

    OK = 0
    CANCELLED = 1
    UNKNOWN = 2
    INVALID_ARGUMENT = 3
    DEADLINE_EXCEEDED = 4
    NOT_FOUND = 5
    ALREADY_EXISTS = 6
    PERMISSION_DENIED = 7
    RESOURCE_EXHAUSTED = 8
    FAILED_PRECONDITION = 9
    ABORTED = 10
    OUT_OF_RANGE = 11
    UNIMPLEMENTED = 12
    INTERNAL = 13
    UNAVAILABLE = 14
    DATA_LOSS = 15
    UNAUTHENTICATED = 16


# The status of each HTTP status: those of gRPC's http-grpc-status-mapping.md, and 431 as 400.
_STATUS_BY_HTTP = {
    HTTPStatus.BAD_REQUEST: Status.INTERNAL,
    HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE: Status.INTERNAL,
    HTTPStatus.UNAUTHORIZED: Status.UNAUTHENTICATED,
    HTTPStatus.FORBIDDEN: Status.PERMISSION_DENIED,
    HTTPStatus.NOT_FOUND: Status.UNIMPLEMENTED,
    HTTPStatus.TOO_MANY_REQUESTS: Status.UNAVAILABLE,
    HTTPStatus.BAD_GATEWAY: Status.UNAVAILABLE,
    HTTPStatus.SERVICE_UNAVAILABLE: Status.UNAVAILABLE,
    HTTPStatus.GATEWAY_TIMEOUT: Status.UNAVAILABLE,
}


def status_of_http(status_code: int) -> Status:
    """Return the status of a call that ends with the HTTP status ``status_code``; ``UNKNOWN`` for one gRPC names no status for."""
    return _STATUS_BY_HTTP.get(status_code, Status.UNKNOWN)


class RpcError(DubboError):
    """A call failed with a status.

    A handler raises it to fail its call with ``status``; the caller receives
    an `RpcError` of the same status and message. Over a format of Java
    objects, such as Dubbo with ``hessian2``, it arrives as a `RemoteError` of
    ``org.apache.dubbo.rpc.RpcException``, of the same status where that
    exception has a code for it, and another exception as a `RemoteError` of
    ``java.lang.RuntimeException``; otherwise another exception arrives as
    `Status.UNKNOWN`. A protocol may carry more about the failure in an error
    of its own, such as the details of `dubbo.protocol.triple.TripleError`.

    Attributes:
        status: Why the call failed.
        message: Description for people.
    """

    def __init__(self, status: Status, message: str = "") -> None:
        super().__init__(status, message)
        self.status = status
        self.message = message

    def __str__(self) -> str:
        return f"{self.status.name}: {self.message}" if self.message else self.status.name


class RemoteError(RpcError):
    """An exception the code of the other side raised, of a class it names, such as ``java.lang.IllegalStateException``.

    A caller receives it for an exception the method of a provider raised;
    a handler raises it to fail its call with an exception of
    ``class_name``. It is the answer of the method, so a cluster never
    retries it.

    Attributes:
        class_name: The class of the exception, as its language names it.
        fields: The other fields of the exception, such as ``code``, or the
            ``cause`` and ``stackTrace`` of a Java throwable.
    """

    def __init__(
        self,
        class_name: str,
        message: str = "",
        *,
        fields: Mapping[str, Any] | None = None,
        status: Status = Status.UNKNOWN,
    ) -> None:
        super().__init__(status, message)
        self.class_name = class_name
        self.fields: Mapping[str, Any] = MappingProxyType(dict(fields or {}))

    def __reduce__(self) -> tuple[Any, ...]:
        return partial(type(self), fields=dict(self.fields), status=self.status), (self.class_name, self.message)

    def __str__(self) -> str:
        return f"{self.class_name}: {self.message}" if self.message else self.class_name


class HTTPError(RpcError):
    """A call failed with an HTTP status, which a caller over plain HTTP receives as it is.

    A handler raises it, or a filter returns it as the error of a `Result`,
    to answer a call made over plain HTTP with ``status_code``, a JSON
    object whose ``detail`` is ``detail``, and ``headers``. A caller over
    gRPC or the Dubbo protocol receives it as any other `RpcError`, of the
    status gRPC gives ``status_code``: ``INTERNAL`` for 400 and 431,
    ``UNAUTHENTICATED`` for 401, ``PERMISSION_DENIED`` for 403,
    ``UNIMPLEMENTED`` for 404, ``UNAVAILABLE`` for 429, 502, 503 and 504,
    and ``UNKNOWN`` for every other; its message is the text of ``detail``.

    Attributes:
        status_code: The HTTP status of the response, from 400 to 599.
        detail: What went wrong: any value JSON carries. ``None`` stands for
            the reason phrase of ``status_code``, such as ``Not Found``.
        headers: Fields the response adds, whose names match in any case; a
            name may repeat, as ``WWW-Authenticate`` does for each challenge.

    Raises:
        ValueError: ``status_code`` is no integer from 400 to 599, or a header
            is no HTTP field: its name is no token, or its value holds a
            control character other than tab, or a character beyond Latin-1.
    """

    def __init__(
        self,
        status_code: int,
        detail: Any = None,
        headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
    ) -> None:
        if not (isinstance(status_code, int) and 400 <= status_code <= 599):
            raise ValueError(f"an HTTPError takes a status from 400 to 599, not {status_code!r}")
        fields = CIMultiDict[str](headers or ())
        for name, value in fields.items():
            if not (_FIELD_NAME.fullmatch(name) and _FIELD_VALUE.fullmatch(value)):
                raise ValueError(f"the header {name!r}: {value!r} is no HTTP field")

        if detail is None:
            detail = responses.get(status_code, "")
        super().__init__(status_of_http(status_code), str(detail))
        self.status_code = status_code
        self.detail = detail
        self.headers = fields

    def __reduce__(self) -> tuple[Any, ...]:
        return type(self), (self.status_code, self.detail, list(self.headers.items()))

    def __str__(self) -> str:
        return f"{self.status_code}: {self.message}" if self.message else str(self.status_code)
