# Local Triple Content-Type interoperability checks

The [Python peer](content_type.py) uses the same `interop.proto`, service
group, version and Java method descriptors as the Apache Dubbo
[Node test project](https://github.com/apache/dubbo-js/tree/a18457d/packages/dubbo-node-test).
The JS provider exposes IDL. The Python and Java providers expose IDL
and a Java interface. The `java:` and `js:` reply prefixes are the values
the upstream Java test clients assert. The payload includes Chinese text
and an int64 above the JS safe integer limit.

## Prerequisites

Use the Python project's locked development environment, JDK 21, Maven,
Node 22, a built dubbo-js checkout with the Content-Type changes and a
matching local Dubbo Java runtime. The Java sample uses the 3.3.7 code
generator with a separately selected runtime. The release alone does
not contain the new media configuration API. Build the Node SDK and
its code generator as described in the Node test project. No CI or
additional Python runtime dependencies are required.

The following commands use Bash from the dubbo-python root. Set
`DUBBO_JS` to the path of the JS checkout and `DUBBO_RUNTIME` to the
version installed in the local Maven repository. The working directory
holds generated files and the test-only SPI registration.

```bash
set -eu
export DUBBO_JS="${DUBBO_JS:-../dubbo-js}"
export DUBBO_RUNTIME="${DUBBO_RUNTIME:-3.3.8-ct-6da75348-SNAPSHOT}"
NODE_TEST=$(cd "$DUBBO_JS/packages/dubbo-node-test" && pwd)
FIXTURE="$NODE_TEST/java"
WORK=$(mktemp -d)
PYTHON="$PWD/.venv/bin/python"
export PYTHONPATH="$WORK"
mkdir -p "$WORK/js"
ln -s "$NODE_TEST/node_modules" "$WORK/js/node_modules"
echo '{"type":"module"}' >"$WORK/js/package.json"
"$PYTHON" -m grpc_tools.protoc -I "$FIXTURE/src/main/proto" \
  --python_out="$WORK" \
  --plugin=protoc-gen-es="$NODE_TEST/node_modules/.bin/protoc-gen-es" \
  --plugin=protoc-gen-apache-dubbo-es="$NODE_TEST/node_modules/.bin/protoc-gen-apache-dubbo-es" \
  --es_out="$WORK/js" --es_opt=target=js,import_extension=.js \
  --apache-dubbo-es_out="$WORK/js" --apache-dubbo-es_opt=target=js,import_extension=.js interop.proto
export DUBBO_INTEROP_SERVICE="$WORK/js/interop_dubbo.js"
mvn -q -f "$FIXTURE/pom.xml" package -Ddubbo.runtime.version="$DUBBO_RUNTIME" \
  -Ddubbo.fixture.buildDirectory="$WORK/java"
CLASS_DIR="$WORK/java/classes"
CP="$CLASS_DIR:$(cat "$WORK/java/classpath.txt")"
javac -proc:none -cp "$CP" -d "$CLASS_DIR" \
  "$FIXTURE/src/codec/Base64Codec.java" tests/interop/ContentTypePeer.java
mkdir -p "$CLASS_DIR/META-INF/dubbo"
echo 'base64=org.apache.dubbo.js.interop.Base64Codec' \
  >"$CLASS_DIR/META-INF/dubbo/org.apache.dubbo.rpc.protocol.tri.TripleCodec"
java_peer() {
  java -Ddubbo.application.logger=jdk -Dinterop.codec=true -cp "$CP" "$@"
}
node_peer() {
  (cd "$NODE_TEST" && node --input-type=module - "$@") <tests/interop/node.mjs
}
python_peer() {
  "$PYTHON" tests/interop/content_type.py "$@"
}
```

## Direct calls

Use the same shell for each block. Wait for each server to start before
running its clients. Stop the child processes at the end of each block.
A nonzero exit or a missing success line indicates an incomplete run.

```bash
java -Ddubbo.application.logger=jdk -Dinterop.codec=true -cp "$CP" org.apache.dubbo.js.interop.InteropMain provider 29521 &
JAVA_JOB=$!
# Wait for JAVA_READY. Node exposes separate H2 and H1 ports.
(cd "$NODE_TEST" && exec node --input-type=module - provider 29525 29526) <tests/interop/node.mjs &
NODE_JOB=$!
python_peer java 29521
python_peer js 29525 --http1-port 29526
kill "$JAVA_JOB" "$NODE_JOB"
```

The Node consumer uses IPv4 loopback. The Java consumer uses IPv6
loopback to keep the Java transport from rewriting `127.0.0.1` as the
machine's primary address. Use a host with IPv6 loopback enabled.

```bash
"$PYTHON" tests/interop/content_type.py provider 29522 &
P4=$!
"$PYTHON" tests/interop/content_type.py provider 29523 --host ::1 &
P6=$!
# Wait for both PYTHON_READY lines.
node_peer consumer 29522
for api in idl legacy; do
  formats=(grpc+proto grpc+json)
  if [[ "$api" == idl ]]; then
    formats+=(json proto vnd.triple.base64)
  else
    formats+=(triple+wrapper triple+hessian2)
  fi
  for format in "${formats[@]}"; do
    java_peer ContentTypePeer 29523 "$api" "application/$format" 2
  done
done
for format in json proto vnd.triple.base64; do
  java_peer ContentTypePeer 29523 idl "application/$format" 1.1
done
kill "$P4" "$P6"
```

Python → Java and Node → Python have 14 cases each. Python → Node
has eight IDL cases. Java → Python has eight IDL and four Java interface
cases. The Java native HTTP consumer rejects a non-Protobuf contract
before sending. To reproduce, run
`java_peer ContentTypePeer 29523 legacy application/json 2` before
stopping the Python peer. Java consumers can use `application/grpc+json`
for that method.

## Application discovery

Use an isolated test registry. See
[the local registry services](../integration/compose.yaml).
Run each direction separately, stopping the previous provider and waiting
for deregistration. Both tests use local metadata. Run once with
`REGISTRY=zookeeper://127.0.0.1:2181` and again with
`REGISTRY=nacos://127.0.0.1:8848`. Set `TEST_IP` to a reachable IPv4
address on the test machine. The test listener will bind that address.
Use an isolated network. Java's registry consumer may replace IPv4
loopback or emit an invalid HTTP/1.1 Host for an unbracketed IPv6 address.

```bash
DISCOVERY=org.apache.dubbo.js.interop.DiscoveryMain
java -Ddubbo.application.logger=jdk -Dinterop.codec=true -cp "$CP" "$DISCOVERY" provider "$REGISTRY" java-ct-provider local 29527 interop &
JP=$!
# Wait for DISCOVERY_READY.
python_peer java 0 --registry "$REGISTRY"
kill "$JP"
# Wait for the previous instance to leave.
"$PYTHON" tests/interop/content_type.py provider 29529 --host "$TEST_IP" --registry "$REGISTRY" &
PP=$!
# Wait for PYTHON_READY.
for format in grpc+proto grpc+json proto json vnd.triple.base64; do
  for version in 2 1.1; do
    if [[ "$version" == 1.1 && "$format" == grpc* ]]; then continue; fi
    java_peer "-Dinterop.type=application/$format" "-Dinterop.version=$version" \
      "$DISCOVERY" consumer "$REGISTRY" java-ct-consumer local 0 interop
  done
done
kill "$PP"
```

Check for 14 Python `OK` lines and eight `DISCOVERY_OK` markers per
registry. The Python CLI ignores the direct port when a registry is set.
For byte-level checks see the [shared fixtures](../unit/protocol/triple/data/content-type-vectors.md).
