# Distributed tracing with OpenTelemetry

The `otel` extra provides two built-in filters — `otel-client-trace` and
`otel-server-trace` — that record OpenTelemetry spans and propagate W3C
TraceContext (`traceparent` / `tracestate`) across both Triple and Dubbo calls.

## What you will learn

- how to enable OpenTelemetry tracing on a provider and a consumer using the
  built-in filters;
- how client and server spans share a single `trace_id` and link via
  `parent_id`.

## Before you start

Install the `otel` extra together with an OpenTelemetry SDK (such as
`opentelemetry-sdk`):

```console
$ pip install "apache-dubbo[otel]" opentelemetry-sdk
```

## Run it

From this directory, start the server:

```console
$ python server.py
Serving on port 50051; press Ctrl+C to stop
```

In another terminal, run the client:

```console
$ python client.py
{
    "name": "org.apache.dubbo.samples.Greeter/greet",
    "context": {
        "trace_id": "0xfdc4aa81713f462b6405989c82e602c2",
        "span_id": "0xd00f92d85b63cd53",
        "trace_state": "[]"
    },
    "kind": "SpanKind.CLIENT",
    "parent_id": null,
    "attributes": {
        "rpc.system": "apache_dubbo",
        "rpc.service": "org.apache.dubbo.samples.Greeter",
        "rpc.method": "greet",
        "server.address": "127.0.0.1",
        "server.port": 50051
    },
    ...
}
Hello, Dubbo!
```

The server prints the linked `SERVER` span with the same `trace_id` and the
client's `span_id` as its `parent_id`:

```console
{
    "name": "org.apache.dubbo.samples.Greeter/greet",
    "context": {
        "trace_id": "0xfdc4aa81713f462b6405989c82e602c2",
        "span_id": "0xa73c013feb56f46f",
        "trace_state": "[]"
    },
    "kind": "SpanKind.SERVER",
    "parent_id": "0xd00f92d85b63cd53",
    "attributes": {
        "rpc.system": "apache_dubbo",
        "rpc.service": "org.apache.dubbo.samples.Greeter",
        "rpc.method": "greet",
        "network.peer.address": "127.0.0.1",
        "network.peer.port": 64778
    },
    ...
}
```

## How it works

- `ProviderConfig(filters=("otel-server-trace",))` extracts incoming trace
  context from call attachments and starts a `SERVER` span.
- `ConsumerConfig(attempt_filters=("otel-client-trace",))` starts a `CLIENT`
  span for each attempt (recording `server.address` and `server.port`) and
  injects the span context into the outgoing call's attachments. Use
  `filters=("otel-client-trace",)` instead to record one span per logical call
  across retries, or both together to nest attempt spans under the logical call.
