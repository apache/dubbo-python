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

import logging
import math

from dubbo.constants import ACCEPTS_KEY
from dubbo.transport.http.h2.base import H2ErrorCode, H2StreamHandler
from dubbo.transport.http.h2.exceptions import H2ConnectionError, H2Error, H2StreamResetError, H2UsageError
from dubbo.transport.http.streams import HandlerErrors, StreamConnections
from dubbo.url import URL

from .connection import AioH2Connection
from .settings import h2_settings
from .stream import AioH2ServerStream

__all__ = ["AioH2Connections"]

_logger = logging.getLogger(__name__)

_ERRORS = HandlerErrors(
    version="HTTP/2",
    error=H2Error,
    gone=(H2ConnectionError, H2StreamResetError),
    usage=H2UsageError,
    refused=H2ErrorCode.REFUSED_STREAM,
    internal=H2ErrorCode.INTERNAL_ERROR,
)


class AioH2Connections(StreamConnections[AioH2Connection, AioH2ServerStream]):
    """The HTTP/2 connections of a server and the handler tasks of their streams.

    Every connection takes the HTTP/2 parameters of ``url``, and each stream
    a client opens runs ``handler`` in its own task. An ordinary handler
    failure is logged and resets only its stream. Once `closing` is set,
    new connections are aborted and new streams refused.

    Raises:
        ValueError: A parameter is invalid.
    """

    def __init__(self, url: URL, handler: H2StreamHandler, *, require_h2_alpn: bool) -> None:
        super().__init__(handler, _ERRORS, _logger)
        self._accepts = url.get_parameter(ACCEPTS_KEY, int, 0)
        self._settings = h2_settings(url, server=True)
        self._require_h2_alpn = require_h2_alpn
        # The Alt-Svc field value of each final response that gives none.
        self.alt_svc: bytes | None = None

    def create_connection(self, preface_timeout: float = math.inf) -> AioH2Connection:
        """Return the protocol of a new server connection, whose client has ``preface_timeout`` seconds to end its connection preface."""
        connection = AioH2Connection(
            self._settings,
            require_h2_alpn=self._require_h2_alpn,
            preface_timeout=preface_timeout,
            on_connected=self._connection_connected,
            on_stream=self._start_handler,
            on_closed=self.connections.discard,
        )
        connection.alt_svc = self.alt_svc
        return connection

    def _connection_connected(self, connection: AioH2Connection) -> None:
        """Own an established connection, or abort one that arrives while the server shuts down, as it carries nothing."""
        if self.closing or (self._accepts and len(self.connections) >= self._accepts):
            connection.start_close()
            connection.abort()
        else:
            self.connections.add(connection)
