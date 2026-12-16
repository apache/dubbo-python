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

"""What a Triple server or invoker reads from its URL once, for every call it serves or makes."""

from typing import Self

import attrs

from dubbo.compression import Compressor
from dubbo.constants import (
    ACCEPTS_KEY,
    CONNECT_TIMEOUT_KEY,
    DEFAULT_MAX_RECEIVE_MESSAGE_SIZE,
    KEEP_ALIVE_KEY,
    LAZY_KEY,
    MAX_BODY_SIZE_KEY,
    MAX_RECEIVE_MESSAGE_SIZE_KEY,
    MAX_RESPONSE_BODY_SIZE_KEY,
    MAX_SEND_MESSAGE_SIZE_KEY,
    RECONNECT_INTERVAL_KEY,
    RECONNECT_KEY,
    SHUTWAIT_KEY,
    TRI_HTTP_VERSION_KEY,
    TRIPLE_KEY,
    VERBOSE_KEY,
)
from dubbo.transport.tls import TLS_KEYS
from dubbo.url import URL
from dubbo.utils.converters import boolean

from .compression import Compressors

__all__ = ["TripleSettings", "transport_url"]

_PREFIX = f"{TRIPLE_KEY}."
# The parameters besides the Triple settings that the HTTP/2 server or client reads.
_TRANSPORT_KEYS = frozenset(
    {
        *TLS_KEYS,
        TRI_HTTP_VERSION_KEY,
        KEEP_ALIVE_KEY,
        ACCEPTS_KEY,
        SHUTWAIT_KEY,
        CONNECT_TIMEOUT_KEY,
        LAZY_KEY,
        RECONNECT_KEY,
        RECONNECT_INTERVAL_KEY,
    }
)


def transport_url(url: URL) -> URL:
    """Return the URL of the server or connection that ``url`` is served or called over.

    It keeps the protocol, address and attributes of ``url``, the TLS
    parameters, connection policy, ``shutwait``, and the Triple settings, the parameters
    after ``triple.``, without the prefix: those the protocol reads, such as
    ``compressor``, ``health-enabled`` and ``client``, and those of the
    HTTP/2 implementation, such as ``max-concurrent-streams``.
    """
    parameters = url.parameters
    kept = {key: value for key, value in parameters.items() if key in _TRANSPORT_KEYS}
    kept |= {key.removeprefix(_PREFIX): value for key, value in parameters.items() if key.startswith(_PREFIX)}
    return URL(protocol=url.protocol, host=url.host, port=url.port, parameters=kept, attributes=url.attributes)


@attrs.define(frozen=True, kw_only=True)
class TripleSettings:
    """The message limits and compression of a Triple server or invoker.

    Attributes:
        max_message_size: Bytes of the largest message received, which
            ``max-receive-message-size`` sets, 4 MiB when absent.
        max_body_size: Bytes per plain HTTP request.
        max_response_body_size: Bytes per response body, if bounded.
        max_send_message_size: Bytes per outgoing gRPC message, if bounded.
        max_response_message_size: Bytes per gRPC message a server answers
            with, the smaller of the two above, if either bounds it.
        compressors: The compressors a peer's encoding may name.
        encoding: The encoding the ``compressor`` parameter names, identity
            when absent.
        compressor: The compressor of that encoding; ``None`` for identity.
    """

    max_message_size: int
    max_body_size: int
    max_response_body_size: int | None
    max_send_message_size: int | None
    max_response_message_size: int | None
    compressors: Compressors
    encoding: bytes
    compressor: Compressor | None
    verbose: bool = False

    @classmethod
    def from_url(cls, url: URL) -> Self:
        """Read the settings of ``url``.

        Raises:
            ValueError: A parameter is invalid, or names no installed compressor.
        """
        size = url.get_parameter(MAX_RECEIVE_MESSAGE_SIZE_KEY, int, DEFAULT_MAX_RECEIVE_MESSAGE_SIZE)
        body = url.get_parameter(MAX_BODY_SIZE_KEY, int, size)
        response = url.get_parameter(MAX_RESPONSE_BODY_SIZE_KEY, int, None)
        send = url.get_parameter(MAX_SEND_MESSAGE_SIZE_KEY, int, None)
        for key, limit in (
            (MAX_RECEIVE_MESSAGE_SIZE_KEY, size),
            (MAX_BODY_SIZE_KEY, body),
            (MAX_RESPONSE_BODY_SIZE_KEY, response),
            (MAX_SEND_MESSAGE_SIZE_KEY, send),
        ):
            if limit is not None and limit <= 0:
                raise ValueError(f"URL parameter {key!r} must be positive")

        compressors = Compressors(url)
        encoding, compressor = compressors.configured()
        return cls(
            max_message_size=size,
            max_body_size=body,
            max_response_body_size=response,
            max_send_message_size=send,
            max_response_message_size=min((limit for limit in (send, response) if limit is not None), default=None),
            compressors=compressors,
            encoding=encoding,
            compressor=compressor,
            verbose=url.get_parameter(VERBOSE_KEY, boolean, False),
        )
