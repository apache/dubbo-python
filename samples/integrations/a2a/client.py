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

# The caller: the client of the official A2A SDK, which knows nothing of Dubbo.
# It reads the card of the agent, then calls it over gRPC and over HTTP.

import asyncio

import grpc
from a2a.client import ClientConfig, create_client
from a2a.helpers import new_text_message
from a2a.types import GetTaskRequest, Role, SendMessageRequest

AGENT = "http://127.0.0.1:50051"


async def main() -> None:
    for binding in ("GRPC", "HTTP+JSON"):
        config = ClientConfig(
            supported_protocol_bindings=[binding], grpc_channel_factory=grpc.aio.insecure_channel, streaming=True
        )
        client = await create_client(AGENT, config)
        try:
            print(f"{binding}: ", end="")
            message = new_text_message("What do I pack for a hike?", role=Role.ROLE_USER)
            async for response in client.send_message(SendMessageRequest(message=message)):
                if response.HasField("task"):
                    task_id = response.task.id
                for part in response.artifact_update.artifact.parts:
                    print(part.text, end="", flush=True)

            task = await client.get_task(GetTaskRequest(id=task_id))
            text = task.artifacts[0].parts[0].text
            print(f"\n  the task has {len(task.artifacts)} artifact, of {len(text)} characters")
        finally:
            await client.close()


if __name__ == "__main__":
    asyncio.run(main())
