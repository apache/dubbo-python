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

import pickle

import anyio
import pytest

from dubbo import EndOfStream, HTTPError, RpcError, Status
from dubbo.exceptions import RemoteError


@pytest.mark.parametrize(
    "error",
    [
        RpcError(Status.NOT_FOUND, "no such user"),
        RemoteError("java.lang.IllegalStateException", "closed", fields={"code": 7}, status=Status.INTERNAL),
        EndOfStream(),
        HTTPError(409, detail={"order": 7}, headers={"retry-after": "5"}),
    ],
    ids=["rpc", "remote", "end-of-stream", "http"],
)
def test_errors_survive_pickling(error: Exception) -> None:
    copy = pickle.loads(pickle.dumps(error))

    assert (type(copy), str(copy), vars(copy)) == (type(error), str(error), vars(error))


def test_the_end_of_a_stream_is_anyios() -> None:
    assert issubclass(EndOfStream, anyio.EndOfStream)


@pytest.mark.parametrize(
    ("status_code", "status"),
    [
        (400, Status.INTERNAL),
        (431, Status.INTERNAL),
        (401, Status.UNAUTHENTICATED),
        (403, Status.PERMISSION_DENIED),
        (404, Status.UNIMPLEMENTED),
        (429, Status.UNAVAILABLE),
        (502, Status.UNAVAILABLE),
        (503, Status.UNAVAILABLE),
        (504, Status.UNAVAILABLE),
        (409, Status.UNKNOWN),
        (500, Status.UNKNOWN),
        (599, Status.UNKNOWN),
    ],
)
def test_an_http_error_has_the_status_grpc_gives_its_http_status(status_code: int, status: Status) -> None:
    assert HTTPError(status_code).status is status


@pytest.mark.parametrize(
    ("error", "detail", "message"),
    [
        (HTTPError(409, detail="order already paid"), "order already paid", "order already paid"),
        (HTTPError(422, detail={"order": 7}), {"order": 7}, "{'order': 7}"),
        (HTTPError(404), "Not Found", "Not Found"),
        (HTTPError(499), "", ""),
    ],
    ids=["text", "structured", "reason-phrase", "no-reason-phrase"],
)
def test_the_message_of_an_http_error_is_the_text_of_its_detail(error: HTTPError, detail, message) -> None:
    assert (error.detail, error.message) == (detail, message)


@pytest.mark.parametrize("status_code", [200, 302, 399, 600, "404"], ids=repr)
def test_an_http_error_takes_only_the_status_of_an_error(status_code) -> None:
    with pytest.raises(ValueError, match="from 400 to 599"):
        HTTPError(status_code)


@pytest.mark.parametrize(
    "headers",
    [
        {"retry-after": "5\r\nset-cookie: a=b"},
        {"bad name": "x"},
        {"": "x"},
        {"x-null": "a\0b"},
        {"x-control": "a\x01b"},
        {"x-text": "\u4e2d"},
    ],
    ids=["crlf-in-value", "space-in-name", "empty-name", "nul-in-value", "control-in-value", "beyond-latin-1"],
)
def test_an_http_error_takes_only_headers_that_are_http_fields(headers) -> None:
    with pytest.raises(ValueError, match="is no HTTP field"):
        HTTPError(400, headers=headers)


def test_the_headers_of_an_http_error_keep_each_value_of_a_name_in_any_case() -> None:
    error = HTTPError(401, headers=[("WWW-Authenticate", "Basic"), ("WWW-Authenticate", "Bearer")])

    copy = pickle.loads(pickle.dumps(error))

    assert (error.headers.getall("Www-Authenticate"), copy.headers.getall("www-authenticate")) == (
        ["Basic", "Bearer"],
        ["Basic", "Bearer"],
    )
