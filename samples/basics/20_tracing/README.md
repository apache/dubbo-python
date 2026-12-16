# Distributed tracing with OpenTelemetry

Setting `ApplicationConfig(tracing=True)` with the `otel` extra traces every
call an application serves and every provider attempt it makes, propagating W3C
TraceContext (`traceparent` / `tracestate`) and baggage across Triple and Dubbo
calls.

## What you will learn

- how to turn on OpenTelemetry tracing for a provider and a consumer with
  `ApplicationConfig(tracing=True)`;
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
        "net.peer.name": "127.0.0.1",
        "net.peer.port": 50051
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
        "rpc.method": "greet"
    },
    ...
}
```

## How it works

- `ApplicationConfig(tracing=True)` adds `otel-server-trace` as the outermost
  filter on every exported service (so calls refused by `token`, `tps`, or
  `executes` are traced too) and `otel-client-trace` as the outermost attempt
  filter on every reference (recording `net.peer.name` and `net.peer.port` on
  each request sent).
- The application configures the OpenTelemetry SDK itself; Dubbo never sets the
  global `TracerProvider`.
- This sample uses `SimpleSpanProcessor` and `ConsoleSpanExporter` so spans
  print right away. In production, use `BatchSpanProcessor` with an OTLP
  exporter, or launch under `opentelemetry-instrument`, and configure sampling
  with `OTEL_TRACES_SAMPLER`.
- Once tracing is on, `traceparent`, `tracestate`, and `baggage` come from the
  OpenTelemetry context, so set baggage through the OpenTelemetry baggage API
  rather than `dubbo.outgoing`.
