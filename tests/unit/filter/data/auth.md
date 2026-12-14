# Dubbo Auth attachments

`auth.csv` holds what Dubbo Java attaches to a call of `greet` on
`test.Greeter`, version `1.2`, group `blue`: the `authorization` of
`BasicAuthenticator.sign` for `alice` with a non-ASCII password, and the
`signature` that `AccessKeyAuthenticator` computes with `SignatureUtils.sign`
for the access key `sample`, the secret `test-only` and the timestamp
`1700000000000`.

Peer: Apache Dubbo 3.3.7 (`org.apache.dubbo:dubbo:3.3.7`), on OpenJDK 27.
Captured on 2026-12-14 with the Java program in `Capture.java.txt`. Compare
a release against the fixture from the Python repository root. Set
`DUBBO_TEST_JAVA_VERSION` to select a different version.

```sh
data=tests/unit/filter/data
out=$(mktemp -d)
mvn -q -f samples/interop/java/java/pom.xml -Ddubbo.version="${DUBBO_TEST_JAVA_VERSION:-3.3.7}" \
  dependency:build-classpath -Dmdep.outputFile="$out/cp"
java --source 17 -Dorg.slf4j.simpleLogger.defaultLogLevel=error -cp "$(cat "$out/cp")" \
  "$data/Capture.java.txt" > "$out/auth.csv"
diff -u "$data/auth.csv" "$out/auth.csv"
uv run --locked pytest tests/unit/filter/test_auth.py -k java_auth_vectors
```
