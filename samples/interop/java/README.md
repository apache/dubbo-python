# Java

Most Dubbo services are written in Java. A Python service joins them in the
same registry: Java consumers call it as they call a Java service, and it
calls Java services, over both protocols. This sample runs a provider and a
consumer in each language. By default they find each other in Nacos.
The Triple-only example also works with ZooKeeper.

## What you will learn

- how Python and Java share a Protobuf contract over Triple and a Java
  interface over Triple or Dubbo
- how a Python class stands for a Java class in Hessian 2, and a Python int
  for a Java `long`
- how exceptions cross between the languages
- how attachments, such as a trace id, cross between them
- how each side finds the other through a registry, with no addresses in
  the code.

## Before you start

You need a JDK 17 or later and Maven, and Nacos, as in
[04_registry](../../basics/04_registry):

```console
$ pip install "apache-dubbo[nacos]"
$ docker compose -f ../../compose.yaml up -d --wait
```

## The files

| File | Role |
|---|---|
| `proto/greeter.proto` | The contract of `Greeter`, which both languages generate code from |
| `greeter_pb2.py`, `greeter_pb2.pyi`, `greeter_dubbo.py` | The Python code generated from it, as in [02_protobuf](../../basics/02_protobuf) |
| `users.py` | The contract of `UserService` in Python, with the `User` class |
| `python_server.py`, `python_client.py` | The Python provider and consumer |
| `java/` | A Maven project: `UserService` and `User` in Java, the Java provider and consumer; Maven generates the Java code of `greeter.proto` |

## Run it

### Python calls Java

From this directory, start the Java server:

```console
$ mvn -q -f java/pom.xml compile exec:java -Dexec.mainClass=org.apache.dubbo.samples.JavaServer
Serving Greeter on tri:50052 and UserService on dubbo:20881
```

The first run downloads the dependencies, which takes a while. In another
terminal, run the Python client:

```console
$ python python_client.py
Hello, Alice, from Java!
Hello #1, Bob, from Java!
Hello #2, Bob, from Java!
Hello #3, Bob, from Java!
Hello Alice and Bob from Java
Chat with Alice from Java
Chat with Bob from Java
User(id=1, name='Alice', email='alice@example.com')
java.lang.IllegalArgumentException: no user has ID 42
int 7
long 7
boxed null
gogo
user Alice
map Alice
list Alice,Bob
array Alice,Bob
WRITER
long 8
gogogo
```

The Java server prints the unary greeting and user lookups with the trace id that the
Python client attached:

```console
[py-4bf9] sayHello(Alice)
[py-4bf9] getUser(1)
[py-4bf9] getUser(42)
```

Recent JDKs make the Java server and client print a few `WARNING:` lines
as they start, and the server logs the stack trace of the exception that
`getUser(42)` throws on purpose. Stop the Java server with Ctrl+C. Its
Nacos client may log interrupted threads as it stops; they do no harm.

### Java calls Python

Start the Python server:

```console
$ python python_server.py
Serving Greeter on tri:50051 and UserService on dubbo:20880
```

In another terminal, run the Java client:

```console
$ mvn -q -f java/pom.xml compile exec:java -Dexec.mainClass=org.apache.dubbo.samples.JavaClient
Hello, Alice, from Python!
Hello #1, Bob, from Python!
Hello #2, Bob, from Python!
Hello #3, Bob, from Python!
Hello Alice and Bob from Python
Chat with Alice from Python
Chat with Bob from Python
User(id=1, name=Alice, email=alice@example.com)
java.lang.IllegalArgumentException: no user has ID 42
int 7
long 7
boxed null
gogo
user Alice
map Alice
list Alice,Bob
array Alice,Bob
WRITER
long 8
gogogo
```

The Python server prints the trace id that the Java client attached:

```console
[java-7f3a] say_hello(Alice)
[java-7f3a] get_user(1)
[None] get_user(42)
```

Run one provider at a time to check the replies of a specific language.

### Serve both contracts over Triple

Pass a registry URL and a metadata mode to both processes. This selects
application-level discovery only. Stop the earlier examples before starting
these. With Nacos and local metadata, start the Java server in one terminal
and the Python client in another.

```console
$ mvn -q -f java/pom.xml compile exec:java -Dexec.mainClass=org.apache.dubbo.samples.JavaServer -Dexec.args="nacos://127.0.0.1:8848 local"
Serving Greeter on tri:50052 and UserService on tri:50052
```

```console
$ python python_client.py nacos://127.0.0.1:8848 local
```

To call Python from Java through ZooKeeper, start ZooKeeper on port 2181
and install the Python ZooKeeper extra. This example publishes the
application metadata in ZooKeeper.

```console
$ pip install "apache-dubbo[zookeeper]"
$ python python_server.py zookeeper://127.0.0.1:2181 remote
Serving Greeter on tri:50051 and UserService on tri:50051
```

```console
$ mvn -q -f java/pom.xml compile exec:java -Dexec.mainClass=org.apache.dubbo.samples.JavaClient -Dexec.args="zookeeper://127.0.0.1:2181 remote"
```

Both registries support both directions and both metadata modes. With
`local`, consumers fetch metadata from the provider's MetadataService.
With `remote`, they read it from the metadata report. The optional third
argument sets the registry group on both ends. Servers accept a fourth
argument for the Triple port. Clients discover that port from the registry.

Both Triple services use the business group `greetings` and version
`1.0.0`, independent of the registry group. To bypass registration, pass
`direct` as the sole argument on both sides. The clients then call ports
50051 (Python) or 50052 (Java) directly.

From the repository root, run the Java scenarios with the development
dependencies installed. They cover direct calls, signed integer boundaries,
the mixed example, the four registry and metadata combinations and a rolling
deployment with a Python and a Java replica in one application. One ZooKeeper
provider serves MetadataService 1.0.0 over Dubbo while both business
services use Triple.

```console
$ DUBBO_TEST_NACOS=127.0.0.1:8848 DUBBO_TEST_ZOOKEEPER=127.0.0.1:2181 uv run --locked pytest tests/integration/test_samples.py -k java_sample
```

The default Maven version of Dubbo is 3.3.7. Select another release or
an already installed local build with `DUBBO_TEST_JAVA_VERSION`. Run the
versions separately because Maven uses the same output directory.

```sh
export DUBBO_TEST_NACOS=127.0.0.1:8848 DUBBO_TEST_ZOOKEEPER=127.0.0.1:2181
for version in 3.3.0 3.3.7; do
  DUBBO_TEST_JAVA_VERSION="$version" uv run --locked pytest tests/integration/test_samples.py -k java_sample || break
done
```

For a particular Java 3.3 commit, use a clean Java checkout at that
commit. Install the BOM, Dubbo artifact and Maven plugin locally under a
version that identifies the commit. From the Python repository root with
`DUBBO_JAVA` set to that Java directory, run the following.

```sh
(
  set -e
  java_sha=$(git -C "$DUBBO_JAVA" rev-parse --short=12 HEAD)
  version="3.3.8-$java_sha-SNAPSHOT"
  mvn -f "$DUBBO_JAVA/pom.xml" -Drevision="$version" -DskipTests \
    -pl dubbo-dependencies-bom,dubbo-distribution/dubbo-all,dubbo-maven-plugin -am install
  DUBBO_TEST_JAVA_VERSION="$version" uv run --locked pytest tests/integration/test_samples.py -k java_sample
)
```

To run without either registry, select `-k 'java_sample and (direct or tls)'`.

For a comparison that needs no running server, see the
[order service URL capture](../../../tests/unit/config/data/orders.md).
It checks which timeout wins when a consumer supplies a method override
or only a reference timeout.

### TLS and mutual TLS

The two TLS sample cases call the Java provider from Python using the
loopback certificate and key in `tests/certificates`. Use those fixtures
only in local tests. The Python consumer checks the server name
`localhost` and negotiates HTTP/2. In the mutual TLS case it also sends
a client certificate.

For the reverse direction, the standard gRPC client exercises the Python
provider over TLS and mutual TLS, including a missing client certificate.
Run `uv run --locked pytest tests/integration/protocol/triple/test_server.py -k secure_grpc`.
The native Dubbo Java 3.3.7 client with the sample's JDK 21 configuration
does not offer ALPN h2 or pass a host to the TLS engine. Its direct TLS
connection to a Python provider remains unsupported in this example.
Keep hostname verification enabled.

#### Java calls Python with client ALPN support

For a Dubbo build that passes the peer host to the TLS engine and supports
`Cert.getApplicationProtocols()`, [LocalTlsClient.java](java/LocalTlsClient.java)
offers `h2` through a test-only certificate provider. This example was
verified with the 3.3.8 snapshot dated 2026-12-11 and JDK 21. Compile it
separately because the sample's default 3.3.7 lacks those APIs.

Run both terminals from the repository root. First start a loopback
provider using the test certificate.

```sh
export DUBBO__PROTOCOLS__TRI__HOST=127.0.0.1
export DUBBO__TLS__CERTFILE="$PWD/tests/certificates/localhost-cert.pem"
export DUBBO__TLS__KEYFILE="$PWD/tests/certificates/localhost-key.pem"
uv run --locked python samples/interop/java/python_server.py direct local tests 50054
```

In the second terminal, use the snapshot or set `DUBBO_TEST_JAVA_VERSION`
to your locally installed build. The extension descriptor is visible only
on this test classpath.

```sh
sample=samples/interop/java/java
out=$(mktemp -d)
mvn -q -f "$sample/pom.xml" -Ddubbo.version="${DUBBO_TEST_JAVA_VERSION:-3.3.8-SNAPSHOT}" \
  compile dependency:build-classpath -Dmdep.outputFile="$out/cp"
cp="$out:$sample/target/classes:$(cat "$out/cp")"
javac -proc:none -cp "$cp" -d "$out" "$sample/LocalTlsClient.java"
mkdir -p "$out/META-INF/dubbo"
printf '%s\n' 'local-h2=LocalTlsClient' > "$out/META-INF/dubbo/org.apache.dubbo.common.ssl.CertProvider"
java -Djava.net.preferIPv4Stack=true -DcertDir="$PWD/tests/certificates" -cp "$cp" LocalTlsClient
```

For mutual TLS, stop the server and restart it in the first terminal with
`export DUBBO__TLS__CAFILE="$DUBBO__TLS__CERTFILE"` set. The Java command
above should now fail before a handler runs. Present the client identity
with the following command.

```sh
java -Djava.net.preferIPv4Stack=true -DcertDir="$PWD/tests/certificates" \
  -DclientIdentity=true -cp "$cp" LocalTlsClient
```

Both successful runs check the Protobuf reply `Hello, TLS, from Python!`
and the Java interface reply `long 2147483648`.

## How it works

### Finding each other

In the default example both sides use Nacos. A provider registers per
application and per service, and a consumer finds providers per application
while there are any, as [04_registry](../../basics/04_registry) explains.
Neither knows the language of the other: a consumer looks a service up by
its name, and reads from the metadata of each instance which protocol and
port to call it on.

To restrict a reference to Triple, use `ReferenceConfig(protocol="tri")`.
The restriction applies to direct URLs and every registry, including
both discovery modes in `all`. An unavailable Triple endpoint cannot
fall back to Dubbo. Leave the protocol unset to accept all installed
protocols. The older `parameters={"protocol": "tri"}` setting works too.
Setting the field and parameter to different values raises an error.

During an application metadata rollout, Python can keep the previous
addresses for up to 30 seconds while reading an unavailable revision.
The instance address and its advertised protocol endpoints must stay
unchanged. Withdrawal or an endpoint change removes the old addresses.
Retries continue after expiry. Enable DEBUG logging for
`dubbo.registry.discovery` and `dubbo.registry.consumer` to see mappings,
metadata sources, selected endpoints and reasons for exclusion.

### Triple and Protobuf

`Greeter` is defined once, in `proto/greeter.proto`. protoc generates the
Python code, and the `dubbo-maven-plugin` of the Maven project the Java code,
from the same file. Each language calls and serves it as its own code:
`StreamObserver` in Java, `async for` in Python. The calls include unary,
server streaming, client streaming and bidirectional streaming.

The protobuf service is `greeting.v1.Greeter`. The `java_package` option
gives its Java interface the name `org.apache.dubbo.samples.Greeter`.
The generated client and servicer declare both names. Handwritten
contracts can use the same decorator.

```python
@dubbo.service("greeting.v1.Greeter", java_interface="org.apache.dubbo.samples.Greeter")
class Greeter(typing.Protocol):
    @dubbo.method("SayHello")
    async def say_hello(self, request: HelloRequest) -> HelloReply: ...
```

Python publishes both names and serves both Triple paths. The consumer
uses the path the provider advertises, which can differ from the registry
name. A provider found under both names gets one load-balancing weight.
Regenerate older Python stubs to pick up `java_package` automatically.

### Java interfaces and Hessian 2

`UserService` is a Java interface, the most common kind of Dubbo service.
Python declares the same contract in `users.py`, with the Java names:

- `@dubbo.service("org.apache.dubbo.samples.UserService")` names the
  interface, and `@dubbo.method("getUser")` the method;
- `@hessian2.java_class("org.apache.dubbo.samples.User")` makes the
  dataclass `User` travel as the Java class `User`, field by field; a field
  such as `user_id` would travel as `userId`, as Java names it;
- `hessian2.Long` marks an int that Java declares `long`. Java tells methods
  apart by the types of their parameters as well as by name, so the types
  must match.

Triple checks the declared Java range when encoding and decoding wrapped
arguments and results. `int` and `Integer` take signed 32-bit values,
`long` and `Long` signed 64-bit values. Boxed parameters can still be null.
For example, `await users.pick_int(2147483648)` raises `dubbo.RpcError`
before sending the request. The same value reaches `pick(long)` unchanged
through `await users.pick_long(2147483648)`.

The check also applies to generic arguments with explicit Java type names.
It does not infer integer widths for untyped arguments or inspect fields
inside DTOs and collections. The general Hessian 2 codec is unchanged.

Over Triple, set `serialization="hessian2"` on the Python service and
reference for `UserService`. Triple wraps the encoded Java values and
parameter types in protobuf envelopes. The `Greeter` messages on the same
port use protobuf directly.

```python
app.export(UserServiceImpl(), config=ServiceConfig(protocols=("tri",), serialization="hessian2"))
users = app.refer(UserService, config=ReferenceConfig(protocol="tri", serialization="hessian2"))
```

### Overloaded Java methods

Give each unary signature a different Python attribute and the same
`@dubbo.method` name. The declared parameter types select the overload,
so even the same value can call different handlers.

```python
@dubbo.service("org.apache.dubbo.samples.UserService")
class UserService(typing.Protocol):
    @dubbo.method("pick")
    async def pick_int(self, value: int) -> str: ...

    @dubbo.method("pick")
    async def pick_long(self, value: hessian2.Long) -> str: ...
```

| Python declaration in the sample | Java parameter |
|---|---|
| `int`, `hessian2.Long`, `int \| None` | `int`, `long`, `Integer` |
| `str, int` | `String, int` |
| `User`, `dict[str, str]` | `User`, `Map` |
| `list[str]`, `tuple[str, ...]` | `List`, `String[]` |
| `Role` | `UserService.Role` (binary name `UserService$Role`) |

A generic caller can select a signature with
`await generic.call("pick", 7, types=["long"])`. When types are omitted,
a Python provider accepts exactly one candidate with that argument count.
It rejects ambiguity before decoding the values as any candidate's types.
When calling a Java provider, send the exact Java names. An explicit
unknown signature fails before the handler runs.

Java erases generic type arguments, so `list[int]` and `list[str]`
cannot distinguish two signatures. Neither the return type nor a Python
default argument distinguishes them. Overloads require the Java wrapper
on Triple or parameter descriptors on Dubbo. The sample exposes no REST
route for an overloaded method.

### Exceptions

An exception a Java provider throws reaches Python as a `dubbo.RemoteError`,
an `RpcError` that names the Java class. A Python provider throws a Java
exception the same way, with
`RemoteError("java.lang.IllegalArgumentException", message)`, which Java
catches as an `IllegalArgumentException`. An `RpcError` of a Python
provider reaches Java as an `RpcException`, as a failure of the call rather
than of the service.

### Attachments

Attachments travel with a call in both protocols, as headers over Triple
and as a map over Dubbo, so each language reads what another attached:

| | Attach to calls | Read in a handler |
|---|---|---|
| Python | `with dubbo.outgoing({"trace-id": ...}):` | `dubbo.incoming().attachments` |
| Java | `RpcContext.getClientAttachment().setAttachment("trace-id", ...)` | `RpcContext.getServerAttachment().getAttachment("trace-id")` |

Python attaches to every call in the block. Java attaches to the next call
only: the Java client attaches the trace id before `sayHello` and
`getUser(1)`, and `getUser(42)` arrives without one.

### Test authentication and trace propagation locally

The `AuthProbe` Java class and the Python tests make direct Triple calls
in both directions with the `basic` and `accesskey` authenticators. They
use fixed test credentials on loopback. The Java provider also returns
the W3C trace parent and baggage it received. The Java client sets a
parent through `RpcContext`. These calls need the JDK, Maven and the
Python development environment. Leave TCP port 50052 free.

Run from the Python repository root. The default is the Dubbo version
from the sample POM. To select another version, set
`DUBBO_TEST_JAVA_VERSION` to a version Maven can resolve.

```sh
uv run --locked pytest -q tests/integration/test_samples.py -k verifies_service_authentication
DUBBO_TEST_JAVA_VERSION=3.3.0 uv run --locked pytest -q tests/integration/test_samples.py -k verifies_service_authentication
```

For the complete Java set, start the sample registries on their default
ports and use `-k java_sample`. Run it separately from other tests binding
the sample ports. See the [configuration guide](../../../CONFIGURATION.md)
for service and reference options.

## Next

- [interop/go](../go): call Go services from Python, and Python services
  from Go.
