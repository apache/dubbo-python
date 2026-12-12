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

# The Python consumer finds the Java services in the registry and calls them.

import asyncio
import sys

import dubbo
from dubbo import Dubbo, RpcError
from dubbo.config import ApplicationConfig, ReferenceConfig, RegistryConfig, RegistryMode

from greeter_dubbo import Greeter
from greeter_pb2 import HelloRequest
from users import Role, UserService


async def main(address: str = "nacos://127.0.0.1:8848", metadata: str | None = None, group: str | None = None) -> None:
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
    app = Dubbo(
        application=ApplicationConfig(name="python-client"),
        registries=registries,
    )
    url = "tri://127.0.0.1:50052" if direct else None
    identity = {"group": "greetings", "version": "1.0.0"} if triple_only else {}
    greeter = app.refer(Greeter, url=url, config=ReferenceConfig(protocol="tri", **identity))
    reference = ReferenceConfig(protocol="tri" if triple_only else "dubbo", serialization="hessian2", **identity)
    users = app.refer(UserService, url=url, config=reference)
    generic = app.refer_generic("org.apache.dubbo.samples.UserService", name="generic", url=url, config=reference)

    async with app:
        # Every call in the block attaches the trace id.
        with dubbo.outgoing({"trace-id": "py-4bf9"}):
            reply = await greeter.say_hello(HelloRequest(name="Alice"))
            print(reply.message)
            async with greeter.say_hello_stream(HelloRequest(name="Bob")) as replies:
                async for reply in replies:
                    print(reply.message)

            async with greeter.greet_all() as stream:
                for name in ("Alice", "Bob"):
                    await stream.send(HelloRequest(name=name))
                await stream.end()
                print((await stream.receive()).message)
            async with greeter.chat() as chat:
                for name in ("Alice", "Bob"):
                    await chat.send(HelloRequest(name=name))
                    print((await chat.receive()).message)
                await chat.end()

            alice = await users.get_user(1)
            print(alice)
            try:
                await users.get_user(42)
            except RpcError as error:
                print(error)
            print(await users.pick_int(7))
            print(await users.pick_long(7))
            print(await users.pick_boxed(None))
            print(await users.repeat("go", 2))
            print(await users.pick_user(alice))
            print(await users.pick_map({"name": "Alice"}))
            print(await users.pick_list(["Alice", "Bob"]))
            print(await users.pick_array(("Alice", "Bob")))
            print((await users.pick_role(Role.READER)).name)
            print(await generic.call("pick", 8, types=["long"]))
            print(await generic.call("pick", "go", 3, types=["java.lang.String", "int"]))


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
