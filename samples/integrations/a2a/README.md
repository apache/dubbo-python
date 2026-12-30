# A2A

[A2A](https://a2a-protocol.org/) is the protocol agents of different makers
call each other with. It is defined by a `.proto` file, over gRPC and over
HTTP with JSON, and Dubbo serves both from that file. This sample is an agent
that tells what to pack for a trip, and a caller built with the official A2A
SDK, which knows nothing of Dubbo.

```
  client.py                        agent.py
  official A2A SDK ── the card ──▶ Cards            GET /.well-known/agent-card.json
                   ── gRPC ──────▶ PackingAgent ┐
                   ── HTTP+JSON ─▶ PackingAgent ┴── one implementation, one port
```

## What you will learn

- how to generate a Dubbo contract from a proto file someone else publishes;
- how one implementation answers gRPC and HTTP, streams included;
- how an agent tells others where and how to call it, with its card.

## Before you start

```console
$ pip install "apache-dubbo[protoc]" "a2a-sdk[grpc]"
```

Then get the proto file of A2A 1.0, and generate the messages and the
contract from it, in this directory:

```console
$ curl -fsSLo a2a.proto https://raw.githubusercontent.com/a2aproject/A2A/v1.0.1/specification/a2a.proto
$ python -m grpc_tools.protoc -I. -I"$(python -c 'import google.api.annotations_pb2 as m, pathlib; print(pathlib.Path(m.__file__).parents[2])')" --python_out=. --pyi_out=. --python-dubbo_out=. a2a.proto
```

## The files

| File | Role |
|---|---|
| `agent.py` | The agent, on port 50051 |
| `client.py` | The caller, with the official SDK |
| `a2a_pb2.py`, `a2a_pb2.pyi`, `a2a_dubbo.py` | The messages and the contract, once you generate them |

## Run it

From this directory, start the agent:

```console
$ python agent.py
Serving on port 50051; press Ctrl+C to stop
```

In another terminal, call it. The answers appear piece by piece:

```console
$ python client.py
GRPC: For your trip, pack a rain jacket and walking shoes.
  the task has 1 artifact, of 52 characters
HTTP+JSON: For your trip, pack a rain jacket and walking shoes.
  the task has 1 artifact, of 52 characters
```

Any HTTP client can call it too; `-N` has `curl` print each event as it
arrives:

```console
$ curl -N localhost:50051/message:stream -H 'content-type: application/json' \
    -d '{"message": {"messageId": "1", "role": "ROLE_USER", "parts": [{"text": "A week of reading"}]}}'
data: {"task":{"id":"...","contextId":"...","status":{"state":"TASK_STATE_WORKING"},...}}

data: {"artifactUpdate":{"taskId":"...","contextId":"...","artifact":{"artifactId":"answer","parts":[{"text":"For your trip, pack "}]}}}

...
```

## How it works

### The contract

`a2a.proto` declares the service `A2AService` and, with `google.api.http`,
the HTTP route of each method, such as `POST /message:send`. The generated
`A2AServiceServicer` holds both, so `PackingAgent` implements the methods and
nothing else: `rest.enabled` serves the routes beside gRPC.

### Tasks

The work an agent does is a task. `send_streaming_message` sends the task as
soon as it starts, then the pieces of its answer, then its completion;
`send_message` does the same work and answers once with the finished task.
`answer` writes the text; call a model there, such as an agent of
[Pydantic AI](../pydantic_ai), to have a real one.

A caller that disconnects cancels `send_streaming_message`, and with it the
call to the model.

### The card

A client first reads the card of an agent, at `/.well-known/agent-card.json`,
which names its skills and the addresses it answers at. The card is a method
of a small contract in Python, `Cards`. `127.0.0.1` in it is for this sample;
name the address your callers reach.

### What to add

This agent keeps its tasks in memory, so two replicas do not share them, and
leaves out canceling, subscribing and push notifications. An error over HTTP
has the JSON of Dubbo, `{"detail": ...}`, where A2A describes one of its own,
so the SDK reports its status without its reason.

JSON-RPC, the third binding of A2A, is not served. Clients of the official
SDK use it unless told otherwise, so `client.py` names the binding. For an
agent that any client may call, use the server of the SDK, and call your
Dubbo services from it.

## Next

- [REST](../../basics/18_rest): routes and streaming over plain HTTP.
- [Pydantic AI](../pydantic_ai): an agent whose tools are Dubbo services.
- [Samples](../..): the other samples.
