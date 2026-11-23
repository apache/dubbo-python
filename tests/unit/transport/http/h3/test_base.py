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

from dubbo.transport.http.h3 import H3Client
from dubbo.url import URL


class _Client(H3Client):
    """A client that overrides nothing of the connection state."""


def test_a_client_that_does_not_say_otherwise_is_available_and_connected() -> None:
    client = _Client(URL(protocol="tri", host="127.0.0.1", port=443))  # ty: ignore[abstract-class-instantiation]

    assert (client.available, client.connected) == (True, True)


def test_a_client_that_is_not_available_is_not_connected() -> None:
    class Unavailable(_Client):
        @property
        def available(self) -> bool:
            return False

    client = Unavailable(URL(protocol="tri", host="127.0.0.1", port=443))  # ty: ignore[abstract-class-instantiation]

    assert (client.available, client.connected) == (False, False)
