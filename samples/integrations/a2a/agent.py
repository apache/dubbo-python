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

# The agent: it speaks A2A, the protocol agents call each other with, over gRPC
# and over HTTP on one port, until Ctrl+C. a2a_dubbo and a2a_pb2 are generated
# from the proto file of A2A, as the README tells.

import asyncio
import typing
import uuid
from collections.abc import AsyncIterator

import dubbo
from dubbo import Dubbo, RpcError, Status
from dubbo.config import ApplicationConfig, ProtocolConfig, RestConfig, TripleConfig
from google.protobuf.empty_pb2 import Empty

from a2a_dubbo import A2AServiceServicer
from a2a_pb2 import (
    TASK_STATE_COMPLETED,
    TASK_STATE_WORKING,
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Artifact,
    ListTasksResponse,
    Part,
    SendMessageResponse,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskStatus,
    TaskStatusUpdateEvent,
)

PORT = 50051

CARD = AgentCard(
    name="Packing agent",
    description="Tells what to pack for a trip",
    version="1.0.0",
    # The same agent at two addresses; a client takes the one it speaks.
    supported_interfaces=[
        AgentInterface(url=f"127.0.0.1:{PORT}", protocol_binding="GRPC", protocol_version="1.0"),
        AgentInterface(url=f"http://127.0.0.1:{PORT}", protocol_binding="HTTP+JSON", protocol_version="1.0"),
    ],
    capabilities=AgentCapabilities(streaming=True),
    default_input_modes=["text/plain"],
    default_output_modes=["text/plain"],
    skills=[AgentSkill(id="pack", name="Pack", description="Lists what to pack for a trip", tags=["travel"])],
)


# Where a client looks for the card of an agent.
@dubbo.service("org.apache.dubbo.samples.a2a.Cards")
class Cards(typing.Protocol):
    @dubbo.get("/.well-known/agent-card.json", body=None)
    async def get_card(self, request: Empty) -> AgentCard: ...


class CardsImpl(Cards):
    async def get_card(self, request: Empty) -> AgentCard:
        return CARD


async def answer(question: str) -> AsyncIterator[str]:
    """Yield the answer piece by piece, as a model writes it; call yours here."""
    items = ["a rain jacket", "walking shoes"] if "hike" in question.lower() else ["a book", "a charger"]
    for item in ["For your trip, pack ", items[0], " and ", items[1], "."]:
        await asyncio.sleep(0.2)
        yield item


class PackingAgent(A2AServiceServicer):
    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}

    # Streaming: the caller sees the task at once, then each piece of the
    # answer as it is written. Over gRPC each response is a message of the
    # stream; over HTTP, an event of text/event-stream.
    async def send_streaming_message(self, request, stream: dubbo.SendStream[StreamResponse]) -> None:
        async for response in self._work(request):
            await stream.send(response)

    # The same work, answered once with the finished task.
    async def send_message(self, request) -> SendMessageResponse:
        async for response in self._work(request):
            if response.HasField("task"):
                task_id = response.task.id
        return SendMessageResponse(task=self._tasks[task_id])

    async def get_task(self, request) -> Task:
        try:
            return self._tasks[request.id]
        except KeyError:
            raise RpcError(Status.NOT_FOUND, f"no task {request.id}") from None

    async def list_tasks(self, request) -> ListTasksResponse:
        return ListTasksResponse(tasks=self._tasks.values(), total_size=len(self._tasks))

    async def _work(self, request) -> AsyncIterator[StreamResponse]:
        """Yield a new task, the pieces of its artifact, and its completion, keeping the task up to date."""
        task = Task(
            id=str(uuid.uuid4()),
            context_id=request.message.context_id or str(uuid.uuid4()),
            status=TaskStatus(state=TASK_STATE_WORKING),
            history=[request.message],
        )
        self._tasks[task.id] = task
        yield StreamResponse(task=task)

        text = ""
        async for piece in answer(" ".join(part.text for part in request.message.parts)):
            artifact = Artifact(artifact_id="answer", parts=[Part(text=piece)])
            yield StreamResponse(
                artifact_update=TaskArtifactUpdateEvent(
                    task_id=task.id, context_id=task.context_id, artifact=artifact, append=bool(text)
                )
            )
            text += piece

        task.artifacts.append(Artifact(artifact_id="answer", parts=[Part(text=text)]))
        task.status.state = TASK_STATE_COMPLETED
        yield StreamResponse(
            status_update=TaskStatusUpdateEvent(task_id=task.id, context_id=task.context_id, status=task.status)
        )

    # What this agent does not offer.

    async def cancel_task(self, request) -> Task:
        raise RpcError(Status.UNIMPLEMENTED, "tasks cannot be canceled")

    async def subscribe_to_task(self, request, stream: dubbo.SendStream[StreamResponse]) -> None:
        raise RpcError(Status.UNIMPLEMENTED, "tasks cannot be subscribed to")

    async def get_extended_agent_card(self, request) -> AgentCard:
        raise RpcError(Status.UNIMPLEMENTED, "there is no extended card")

    async def create_task_push_notification_config(self, request):
        raise RpcError(Status.UNIMPLEMENTED, "push notifications are not supported")

    async def get_task_push_notification_config(self, request):
        raise RpcError(Status.UNIMPLEMENTED, "push notifications are not supported")

    async def list_task_push_notification_configs(self, request):
        raise RpcError(Status.UNIMPLEMENTED, "push notifications are not supported")

    async def delete_task_push_notification_config(self, request):
        raise RpcError(Status.UNIMPLEMENTED, "push notifications are not supported")


async def main() -> None:
    # Triple is gRPC on the wire; rest.enabled serves the HTTP routes of the
    # proto file beside it.
    app = Dubbo(
        application=ApplicationConfig(name="packing-agent"),
        protocols={"tri": ProtocolConfig(port=PORT, triple=TripleConfig(rest=RestConfig(enabled=True)))},
    )
    app.export(PackingAgent())
    app.export(CardsImpl())

    async with app:
        print(f"Serving on port {PORT}; press Ctrl+C to stop")
        await app.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
