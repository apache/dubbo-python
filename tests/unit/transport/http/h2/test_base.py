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

from dubbo.transport.http.h2 import H2Client
from dubbo.url import URL


def test_a_client_that_does_not_say_otherwise_is_available() -> None:
    class Client(H2Client):
        pass

    client = Client(URL(protocol="tri", host="127.0.0.1", port=1))  # ty: ignore[abstract-class-instantiation]

    assert client.available is True
