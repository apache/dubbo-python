# Apache Dubbo for Python 3.0.0

## What changed

- Define services as typed Python protocols and run providers and consumers in an asyncio application with an explicit `async with` lifecycle. The SDK has been rebuilt since 3.0.0b1. ([#53](https://github.com/apache/dubbo-python/pull/53))
- Use Triple for Protobuf and gRPC-compatible calls, including streaming, or expose selected unary methods as HTTP JSON routes. The Dubbo protocol supports Hessian 2 for existing services.
- Discover Java and Go services through ZooKeeper or Nacos, using interface or application discovery. Configuration, metadata and Triple interoperability have been aligned with Dubbo Java. ([#65](https://github.com/apache/dubbo-python/pull/65))
- Apply routing rules, load balancing and fault tolerance, then inspect metrics and trace propagation. Plugins can extend the framework through Python entry points.

## Migration from the beta

Use Python 3.11 or newer. Install `apache-dubbo==3.0.0` in a fresh environment. Existing beta applications should review their service contracts, configuration and startup code before upgrading. Start with one provider and consumer, check the interface, group and version against the peer, then enable registry discovery.

The wheel includes `protoc-gen-python-dubbo`. Install the optional dependencies needed by your registry or transport. The [examples](https://github.com/apache/dubbo-python/tree/v3.0.0/samples) cover service basics and interoperability.

[Full changelog](https://github.com/apache/dubbo-python/compare/3.0.0b1...v3.0.0)
