# Triple Java interface messages

The first four rows of `wrappers.hex` are the payloads inside gRPC frames
produced by Dubbo Java 3.3.7 with Hessian Lite 4.0.5 and JDK 21. The peer is
the Java interop sample. `getUser(long)` takes 1 and replies with Alice or an
IllegalArgumentException. `pick(User)` takes Alice. The standalone capture
registers that one DTO and keeps Java's strict serialization check enabled.
The exception has an empty stack trace for reproducibility.

The last row contains the Python encoding of both the single DTO argument
and the DTO response. Both use field 2 for the serialized object and
field 3 for its Java class. The capture program also checks that Java can
read these two messages. Run from the repository root.

```sh
data=tests/unit/protocol/triple/data
out=$(mktemp -d)
mvn -q -f samples/interop/java/java/pom.xml compile dependency:build-classpath -Dmdep.outputFile="$out/cp"
cp="samples/interop/java/java/target/classes:$(cat "$out/cp")"
dto=$(awk '$1=="python" {print $2}' "$data/wrappers.hex")
java --source 17 -Dorg.slf4j.simpleLogger.defaultLogLevel=error -cp "$cp" "$data/Capture.java.txt" "$dto" "$dto" > "$out/java"
head -4 "$data/wrappers.hex" | diff - "$out/java"
uv run --locked pytest tests/unit/protocol/triple/test_wrapper.py
```
