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

# The Python provider registers Greeter and UserService for Java consumers.

import asyncio
import sys

import dubbo
from dubbo import Dubbo, RemoteError
from dubbo.config import ApplicationConfig, MetadataType, ProtocolConfig, RegistryConfig, RegistryMode, ServiceConfig

from greeter_dubbo import GreeterServicer
from greeter_pb2 import HelloReply, HelloRequest
from users import Role, User, UserService


def trace_id() -> str | bytes | None:
    # The attachments that the caller sent with the call being served.
    return dubbo.incoming().attachments.get("trace-id")


class GreeterImpl(GreeterServicer):
    async def say_hello(self, request: HelloRequest) -> HelloReply:
        print(f"[{trace_id()}] say_hello({request.name})")
        return HelloReply(message=f"Hello, {request.name}, from Python!")

    async def say_hello_stream(self, request: HelloRequest, stream: dubbo.SendStream[HelloReply]) -> None:
        for count in range(1, 4):
            await stream.send(HelloReply(message=f"Hello #{count}, {request.name}, from Python!"))

    async def greet_all(self, stream: dubbo.ReceiveStream[HelloRequest]) -> HelloReply:
        names = [request.name async for request in stream]
        return HelloReply(message=f"Hello {' and '.join(names)} from Python")

    async def chat(self, stream: dubbo.Stream[HelloReply, HelloRequest]) -> None:
        async for request in stream:
            await stream.send(HelloReply(message=f"Chat with {request.name} from Python"))


class UserServiceImpl(UserService):
    async def get_user(self, id: int) -> User:
        print(f"[{trace_id()}] get_user({id})")
        if id != 1:
            # A Java exception, by its class name, as the Java server throws.
            raise RemoteError("java.lang.IllegalArgumentException", f"no user has ID {id}")
        return User(id=1, name="Alice", email="alice@example.com")

    async def pick_int(self, value: int) -> str:
        return f"int {value}"

    async def pick_long(self, value: int) -> str:
        return f"long {value}"

    async def pick_boxed(self, value: int | None) -> str:
        return f"boxed {value if value is not None else 'null'}"

    async def repeat(self, name: str, count: int) -> str:
        return name * count

    async def pick_user(self, user: User) -> str:
        return f"user {user.name}"

    async def pick_map(self, fields: dict[str, str]) -> str:
        return f"map {fields['name']}"

    async def pick_list(self, names: list[str]) -> str:
        return "list " + ",".join(names)

    async def pick_array(self, names: tuple[str, ...]) -> str:
        return "array " + ",".join(names)

    async def pick_role(self, role: Role) -> Role:
        return Role.WRITER if role is Role.READER else Role.READER


async def main(
    address: str = "nacos://127.0.0.1:8848", metadata: str | None = None, group: str | None = None, port: str = "50051"
) -> None:
    direct = address == "direct"
    triple_only = direct or metadata is not None
    registries = {}
    if not direct:
        registries["default"] = RegistryConfig(
            address=address,
            group=group,
            mode=RegistryMode.INSTANCE if triple_only else RegistryMode.ALL,
            use_as_config_center=False,
        )
    protocols = {"tri": ProtocolConfig(port=int(port))}
    if not triple_only:
        protocols["dubbo"] = ProtocolConfig(port=20880)
    app = Dubbo(
        application=ApplicationConfig(name="python-server", metadata_type=MetadataType(metadata) if metadata else None),
        registries=registries,
        protocols=protocols,
    )
    identity = {"group": "greetings", "version": "1.0.0"} if triple_only else {}
    app.export(GreeterImpl(), config=ServiceConfig(protocols=("tri",), **identity))
    users = ServiceConfig(protocols=("tri" if triple_only else "dubbo",), serialization="hessian2", **identity)
    app.export(UserServiceImpl(), config=users)

    async with app:
        endpoint = f"tri:{port}" if triple_only else "dubbo:20880"
        print(f"Serving Greeter on tri:{port} and UserService on {endpoint}")
        await app.serve_forever()


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
