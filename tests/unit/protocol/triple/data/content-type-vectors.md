# Triple media vectors

`content-type-vectors.json` is shared byte for byte with Apache Dubbo's
[Java fixture](https://github.com/apache/dubbo/blob/bf4b5b7eb3/dubbo-rpc/dubbo-rpc-triple/src/test/resources/content-type-vectors.json)
and [Node fixture](https://github.com/apache/dubbo-js/blob/a18457d/packages/dubbo-node-test/java/content-type-vectors.json).
The test checks the SHA-256 digest before comparing the Protobuf, ProtoJSON,
Java JSON and Hessian 2 Wrapper bytes. Preserve the original UTF-8 bytes
and line endings. When changing the contract, compare both upstream fixtures
before updating the digest in `test_media.py`.

From the Python project root run
`uv run --locked pytest tests/unit/protocol/triple/test_media.py`.
For real peers see the [interop guide](../../../../interop/README.md).
