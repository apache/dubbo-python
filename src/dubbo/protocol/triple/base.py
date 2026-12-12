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

"""Local codecs for unary HTTP Triple requests and replies."""

from typing import Protocol

from google.protobuf.message import Message

from dubbo.extension import extension_point


@extension_point("apache_dubbo.triple_codec")
class TripleCodec(Protocol):
    """A stateless HTTP body codec for a Protobuf message.

    Register under the suffix of application/vnd.triple.<name>. Only local
    configuration selects extensions. An implementation must reject invalid
    messages with ValueError and unsupported values with TypeError.
    """

    content_type: str

    def encode(self, message: Message) -> bytes:
        """Encode a single message without a gRPC frame."""
        ...

    def decode(self, data: bytes, message_type: type[Message]) -> Message:
        """Read the entire body as one message of the declared type."""
        ...
