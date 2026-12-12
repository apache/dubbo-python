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

"""Pair with the Java and Node peers of dubbo-node-test. See README.md."""

import argparse
import asyncio
import base64

from google.protobuf.message import DecodeError
from hessian2 import Long
from interop_pb2 import Payload

import dubbo
from dubbo.config import ApplicationConfig, ProtocolConfig, ReferenceConfig, RegistryConfig, RegistryMode, ServiceConfig
from dubbo.extension import extensions
from dubbo.protocol.triple import TripleCodec

GRPC = "application/grpc+proto"
JSON = "application/grpc+json"
HTTP = "application/json"
PROTO = "application/proto"
CUSTOM = "application/vnd.triple.base64"
WRAPPER = "application/triple+wrapper"
FIXED = "application/triple+hessian2"
IDL = (GRPC, JSON, HTTP, PROTO, CUSTOM)
JAVA = (GRPC, JSON, HTTP, WRAPPER, FIXED)
SCOPE = {"group": "interop", "version": "2.1.0"}


class Base64Codec:
    content_type = CUSTOM

    def encode(self, message):
        return base64.b64encode(message.SerializeToString())

    def decode(self, data, message_type):
        binary = base64.b64decode(data, validate=True)
        if base64.b64encode(binary) != data:
            raise ValueError("noncanonical base64")
        try:
            return message_type.FromString(binary)
        except DecodeError as error:
            raise ValueError("invalid protobuf") from error


@dubbo.service("org.apache.dubbo.js.interop.TripleInterop")
class Interop:
    def __init__(self, prefix="java"):
        self.prefix = prefix

    @dubbo.method("Unary")
    async def unary(self, request: Payload) -> Payload:
        return Payload(text=self.prefix + ":" + request.text, count=request.count)


@dubbo.service("org.apache.dubbo.js.interop.LegacyService")
class Legacy:
    @dubbo.method("describe")
    async def describe(self, name: str, count: int) -> str:
        return f"{name}:{count}"

    @dubbo.method("echoLong")
    async def echo_long(self, value: Long) -> Long:
        return value

    @dubbo.method("echoList")
    async def echo_list(self, value: list[str]) -> list[str]:
        return value

    @dubbo.method("ping")
    async def ping(self) -> None:
        pass


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("provider", "java", "js"))
    parser.add_argument("port", type=int)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--http1-port", type=int)
    parser.add_argument("--registry")
    args = parser.parse_args()
    extensions.register(TripleCodec, "base64", Base64Codec)
    registries = (
        {"discovery": RegistryConfig(address=args.registry, mode=RegistryMode.INSTANCE)} if args.registry else {}
    )
    app = dubbo.Dubbo(
        registries=registries,
        application=ApplicationConfig(name="python-peer"),
        protocols={"tri": ProtocolConfig(host=args.host, port=args.port)},
    )
    if args.mode == "provider":
        app.export(Interop("js" if args.registry else "java"), config=ServiceConfig(**SCOPE, content_types=IDL))
        app.export(Legacy(), config=ServiceConfig(**SCOPE, content_types=JAVA))
        async with app:
            print("PYTHON_READY", flush=True)
            await asyncio.Event().wait()
        return

    peers = []
    for version in ("2", "1.1"):
        port = args.port if version == "2" else args.http1_port or args.port

        def reference(cls, version=version, port=port):
            config = ReferenceConfig(**SCOPE, http_version=version, content_type=HTTP, timeout=5, retries=0)
            return app.refer(
                cls,
                name=f"{cls.__name__}-{version}",
                url=None if args.registry else f"tri://127.0.0.1:{port}",
                config=config,
            )

        peers.append((version, reference(Interop), reference(Legacy) if args.mode == "java" else None))

    async with app:
        for version, client, legacy in peers:
            for media in IDL if version == "2" else (HTTP, PROTO, CUSTOM):
                with dubbo.outgoing(content_type=media):
                    for text in ("hello", "互通"):
                        message = Payload(text=text, count=2**53 + 1)
                        received = await client.unary(message)
                        assert received == Payload(text=f"{args.mode}:" + text, count=message.count), received
                    print(version, "IDL", media, "OK", flush=True)
            if legacy is not None:
                for media in JAVA if version == "2" else (HTTP,):
                    with dubbo.outgoing(content_type=media):
                        assert await legacy.describe("Ada", 3) == "Ada:3"
                        print(version, "Java", media, "OK", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
