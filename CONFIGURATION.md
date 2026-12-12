# Configuring a Dubbo application

## A service and a reference

This example runs two applications over a single loopback listener. The
provider exposes a Java interface with Hessian 2 over Triple and Dubbo.
The consumer requires Triple. Run the file with Python after installing
`apache-dubbo`. Hessian 2 is included.

```python
import asyncio

import dubbo
from dubbo.config import (
    ApplicationConfig,
    ConsumerConfig,
    MethodConfig,
    MetricsConfig,
    ProtocolConfig,
    ProviderConfig,
    ReferenceConfig,
    ServiceConfig,
)


@dubbo.service("example.Orders")
class Orders:
    @dubbo.method("getOrder")
    async def get_order(self, number: str) -> str:
        return "order " + number


async def main():
    server = dubbo.Dubbo(
        application=ApplicationConfig(name="orders", version="2026.1"),
        protocols={"tri": ProtocolConfig(host="127.0.0.1", port=0, ext_protocol="dubbo")},
        provider=ProviderConfig(timeout=2),
    )
    server.export(
        Orders(),
        config=ServiceConfig(
            group="retail",
            version="1.0",
            content_types=(
                "application/grpc+proto",
                "application/triple+wrapper",
                "application/json",
            ),
            timeout=1.5,
            methods={"getOrder": MethodConfig(timeout=0.8)},
        ),
    )
    client = dubbo.Dubbo(
        application=ApplicationConfig(name="checkout"),
        consumer=ConsumerConfig(timeout=1),
        metrics=MetricsConfig(enabled=True, buckets_ms=(10, 100, 250)),
    )
    async with server:
        endpoint = next(u for u in server.exported_urls if u.protocol == "tri")
        orders = client.refer(
            Orders,
            url=str(endpoint),
            config=ReferenceConfig(
                group="retail",
                version="1.0",
                protocol="tri",
                content_type="application/triple+wrapper",
                timeout=0.6,
                methods={"getOrder": MethodConfig(timeout=0.25, retries=1)},
            ),
        )
        async with client:
            print(await orders.get_order("42"))
            with dubbo.outgoing(content_type="application/json"):
                print(await orders.get_order("43"))
            print(client.prometheus())


asyncio.run(main())
```

The application release is published as `application.version`. The service
key uses `group`, the contract interface and the service `version`. Use wire
method names such as `getOrder` in `methods`. Durations in typed settings are
seconds, so this method gets 250 ms and up to one additional attempt. An
outer `anyio.fail_after` bounds the entire call across attempts.

## How settings combine

- Pass files or mappings to `Dubbo(...)` in increasing priority. The
  configuration center adds its shared entry, then the entry in the
  application name's group. Set `ConfigCenterConfig.app_config_file` for a
  different application key. The environment, constructor keyword arguments
  and individual `export` or `refer` settings follow in that order.
- Mappings merge by key. `None` inherits. Explicit zero and false are kept
  where the setting permits them. A method key is more specific than its
  service key. An advertised provider method timeout can therefore take
  precedence over a reference-wide timeout. Override the same method key to
  change it.
- Use `providers={"fast": ProviderConfig(...)}` and
  `ServiceConfig(provider="fast")` to select a separate set of defaults.
  Configure a service under `provider.services` or at `export`.
- `parameters` holds string values. Use dedicated fields for declared
  settings. `ReferenceConfig(parameters={"protocol": "tri"})` is also
  accepted. Conflicting typed and raw protocol choices fail at startup.
  `MethodConfig(parameters={"custom": "a"})` supplies `getOrder.custom` for
  a method named `getOrder`.

## Selecting a Triple Content-Type

One service can serve the same method in several representations. In the
example the first call sends a framed Java Wrapper and the second sends
one JSON string in an HTTP POST. Both use the same port and method path.
Omit the new settings to keep the existing serialization and REST behavior.

| Content-Type | Request and response | Contract |
| --- | --- | --- |
| `application/grpc+proto` or `application/grpc` | gRPC frames | Protobuf messages for IDL, legacy Wrapper for a Java interface |
| `application/grpc+json` | gRPC frames | ProtoJSON for IDL, including streaming, or JSON for unambiguous unary Java methods |
| `application/json` | Plain POST | Unary ProtoJSON or unambiguous Java method arguments |
| `application/proto` | Plain POST | Unary Protobuf messages |
| `application/triple+wrapper` | gRPC frames with a Triple Wrapper | Unary Java interface with Hessian 2, accepting the historical `hessian4` spelling |
| `application/triple+hessian2` | Same framed Wrapper with a fixed serialization | Unary Java interface, no media parameters |
| `application/vnd.triple.<name>` | Plain POST using a local codec | Unary Protobuf messages |

A Java JSON request carries `[]` for zero arguments, the value itself for
one, or an ordered array for several. A void result is `null`. Use a
Wrapper for overloads. Java's native bare HTTP client currently requires
unary Protobuf methods. For Java clients calling Java interfaces use
framed JSON or a Wrapper.

- Set `content_types` on `ProtocolConfig(triple=TripleConfig(...))`,
  `ProviderConfig`, `ServiceConfig` or `MethodConfig`. The provider
  intersects these allow lists with each method's contract. An empty
  intersection fails export. Explicit plain POST media enable the default
  mapping for those methods. Disabling REST or its default mapping
  removes these media. A custom REST route keeps its existing binding.
- On the client, `dubbo.outgoing(content_type=...)` overrides a method,
  then the reference, consumer and Triple protocol defaults. Use
  `MethodConfig(content_type=...)` with the wire method name. The raw
  equivalents are `tri.content-type` and comma-separated `tri.content-types`.
  Encode a literal `+` as `%2B` in URL query strings.
- Set `ReferenceConfig(http_version="1.1", content_type="application/json")`
  for plain HTTP/1.1. The default transport is HTTP/2. The HTTP version
  selects a connection independently of the codec. Framed calls require
  a multiplexed transport.
- Publish the new formats before enabling consumers. Discovery intersects
  service, method and transport capabilities before balancing each attempt.
  A provider without declarations remains eligible for the old binary
  format. Explicit Wrappers require both their exact name and a Hessian 2
  declaration. An incompatible set fails locally with `FAILED_PRECONDITION`.
  A direct URL can name a peer without metadata. A mismatch never triggers
  automatic codec fallback. For non-idempotent calls set `retries=0`.
- Use `dubbo.protocol.triple.TripleCodec` for a local, stateless IDL codec.
  Register its class under the suffix in the `apache_dubbo.triple_codec`
  entry point group, or use `extensions.register(TripleCodec, "base64", Base64Codec)`
  before startup. Both peers must install it and the provider must enable
  its full name. The suffix must match `[a-z][a-z0-9-]{0,47}`. Use a new
  name for an incompatible change.

See the [local Java and Node checks](tests/interop/README.md) for a
complete [Base64 example](tests/interop/content_type.py), shared vectors
and direct or registry-based calls.

## Registry and startup settings

Install the corresponding registry extra. Give the provider and consumer
the same registry settings and service key, omit the direct URL from
`refer` and set a different application name on each side.

```python
from dubbo.config import RegistryConfig, RegistryMode

registries = {
    "main": RegistryConfig(
        address="nacos://127.0.0.1:8848",
        mode=RegistryMode.INSTANCE,
        use_as_config_center=False,
        timeout=3,
    ),
}
```

For ZooKeeper use `address="zookeeper://127.0.0.1:2181"`. The `group` of a
registry isolates its data. A service's `group` selects implementations.
`namespace` selects a Nacos namespace ID. Supply credentials in `username`
and `password` from a protected source.

| Setting | Effect |
| --- | --- |
| `ApplicationConfig.register_mode`, `RegistryConfig.mode` | Choose `INSTANCE`, `INTERFACE` or `ALL`. The individual registry wins. The default is both, with instance discovery preferred. |
| `ServiceConfig.export`, `register`, `delay` | Skip export, export privately, or defer starting the service. A delayed export can occur after application readiness. |
| `RegistryConfig.register`, `subscribe`, `accepts` | Select what this registry publishes and discovers. For example `accepts=("tri",)` publishes only Triple. |
| `dynamic=False` | Keep an interface registration across session loss. A normal shutdown removes it. Arrange cleanup for a crashed provider. |
| `ReferenceConfig.provided_by` | Specify provider application names instead of waiting for interface mappings. Direct URLs skip discovery unless the reference explicitly selects registries. |
| `ApplicationConfig.metadata_service_protocol`, `metadata_service_port` | Choose the local MetadataService endpoint independently. Enable `only_use_metadata_v2` only when all consumers support V2. |
| `metadata_reports={"main": MetadataReportConfig(...)}` | Select a report per registry. The shared `metadata_report` and registry reuse are fallbacks. `use_as_metadata_center=False` disables reuse of that registry. |
| `MetadataReportConfig.report_metadata`, `report_definition` | Optionally copy local metadata or publish method signatures. Remote metadata is written before instance registration. `timeout` applies per attempt. `retry_times` counts additional attempts. |
| `check=False` | On a registry or report, recover from connection failures in the background. On a configuration center, continue with readable entries. On a reference, skip the available-provider requirement. Invalid configuration still fails. |
| `ConsumerConfig.check_reference_timeout` | Startup wait for checked references, three seconds by default. `init=False` defers creating a reference. `lazy=True` defers dialing. |
| `enable_empty_protection=True` | Briefly retain providers after a nonempty notification becomes empty. The default limit is 30 seconds. This can delay removal of a final provider. |
| `RegistryConfig.file`, `MetadataReportConfig.file` | Use an explicit local SQLite snapshot file. An optional registry can recover from a recent snapshot while unreachable. The default TTL is 30 seconds. Use a private writable directory. |

To isolate a service within the application, export it with `scope="local"`
and refer to it with the same scope. Use `scope="both"` on a service to
also accept remote calls. Local calls are unary. For a service mesh,
`mesh_enable=True` with one `provided_by` name uses Kubernetes service DNS.
An explicit Triple URL takes precedence. Use `unload_cluster_related=True`
to leave routing and retries to the mesh.

## Call policies

- `connections` above zero requests private connections. Otherwise references
  with compatible settings share a pool sized by `share_connections`.
  `accepts` on a protocol limits TCP connections. `threads` limits concurrent
  tasks and `queues` bounds waiting tasks. A named `executor` shares slots across
  services. Application startup parallelism is independently controlled by
  `export_concurrency` and `refer_concurrency`, both one by default.
- For multiple groups, use `ReferenceConfig(group="a,b", cluster="mergeable",
  merger="true")`. Each unary call selects one replica per group. The
  default merger combines collections in directory order. Failed groups are
  skipped and all failures yield `None`. A named `apache_dubbo.merger`
  extension can implement a custom merge. Omit the merger on methods that
  should call only one provider.
- `MethodConfig.on_invoke`, `on_return` and `on_throw` name
  `apache_dubbo.method_callback` extensions. Their asynchronous
  `notify(invocation, result)` receives `None` before the call and a
  `Result` after completion. These callbacks surround all retries.
- `validation` and `cache` accept local filter names. A validation filter can
  return `Result(error=RpcError(Status.INVALID_ARGUMENT, ...))` before the
  handler runs. On a reference use `mock="force:name"` to invoke a substitute
  filter, or `mock="fail:name"` to use it after an unavailable result. Calling
  `call_next` from the substitute returns the original failure.
- Use `cache="lru"` on a reference only for read-only calls that tolerate
  stale values. The cache has 128 entries per policy and no time expiry.
  It keys on method, simple typed arguments and attachments. Generic calls,
  streams, credential-bearing requests and replies with attachments bypass
  it. Use `cache="false"` to disable an inherited cache on one method.
- With the Dubbo protocol, `return_response=False` enables one-way calls and
  `sent=True` waits for local write backpressure to clear. Triple requires a
  response. `ServiceConfig.payload` adds a per-service Dubbo body limit to
  the listener's limit. Triple has separate request and response body limits
  and per-message send and receive limits.

For HTTP/2, use `TripleConfig.window_update_ratio` to batch credit returns
as a fraction of the initial stream or connection window. The transport may
coalesce updates. `enable_push` advertises client support for push but
pushed responses have no associated RPC and are discarded. Both settings
are opt-in. For HTTP/3, `initial_max_stream_data_bidi_local` and
`initial_max_stream_data_bidi_remote` override stream receive credit for
locally and remotely initiated streams, respectively.

## Security and diagnostics

Use `TLSConfig` to set separate `server_certfile`, `server_keyfile`,
`server_cafile` and corresponding `client_*` settings. `ssl_enabled` can
override TLS per protocol or reference. Use TLS when sending credentials.
Set `auth=True` on both service and reference. The `basic` authenticator
uses `username` and `password`. The `accesskey` authenticator uses
`access_key_id` and `secret_access_key`. Signatures alone do not prevent
replay. Set secrets through local settings and keep them out of URLs.

For workload certificates, install an `apache_dubbo.cert_provider` extension
and select it with `TLSConfig.cert_provider`. Its `open(config)` returns an
async context manager yielding concrete `TLSConfig` settings. The extension
owns CA communication, reading the OIDC token file and renewing credentials.
The application opens it before RPC endpoints and closes it after them.
There is no built-in issuer. A missing provider or empty result fails startup.

Read `app.running` and `app.ready` from your existing probe handlers. With
metrics enabled, `app.metrics` returns immutable snapshots and
`app.prometheus()` produces scrape text. Set `window_seconds` for rolling
rates and `percentiles=(0.5, 0.95)` with `buckets_ms` for the upper bound of
each percentile's bucket. Values above the largest bucket yield infinity.
Set `MetricsConfig.exporter` to an `apache_dubbo.metric_exporter` extension.
It receives snapshots through `await export(application, metrics)` at the
configured `export_interval` in seconds.

`TracingConfig(enabled=True, baggage_fields=("tenant",))` propagates
W3C trace parents and selected baggage. `app.spans` is bounded. A named
`apache_dubbo.span_exporter` receives sampled spans. Inspect
`app.dropped_spans` for queue saturation, exporter errors and drain timeout.
No separate management listener is opened.

For service paths, generated contracts, TLS and cross-language examples see
[the Java sample](samples/interop/java/README.md).
