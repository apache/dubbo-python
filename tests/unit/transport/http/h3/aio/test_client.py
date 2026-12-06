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

import pytest

pytest.importorskip("ngquic")

from dubbo.transport.http.h3.aio import AioH3Client
from dubbo.url import URL

_TLS = {"ssl-enabled": "true"}


@pytest.mark.parametrize(("host", "port"), [(None, None), ("localhost", None)], ids=["without-host", "without-port"])
def test_a_client_needs_a_host_and_a_port(host, port) -> None:
    url = URL(protocol="tri", host=host, port=port, parameters=_TLS)

    with pytest.raises(ValueError, match="needs a host and a port"):
        AioH3Client(url)


def test_a_client_needs_a_positive_connect_timeout() -> None:
    url = URL(protocol="tri", host="localhost", port=443, parameters={**_TLS, "connect-timeout": "0"})

    with pytest.raises(ValueError, match="'connect-timeout' must be positive"):
        AioH3Client(url)
