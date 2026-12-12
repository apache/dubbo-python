# Order service URL parameters

`orders.csv` records two cases for Dubbo Java's `DefaultProviderURLMergeProcessor`
using parameters from `AbstractConfig.appendParameters`. The capture uses
Dubbo Java 3.3.7 and JDK 21. All times in the file are milliseconds.

The provider publishes a 1500 ms service timeout and an 800 ms timeout
for `getOrder`. The consumer sets a 600 ms reference timeout. The first
row adds a 250 ms method override. The second leaves it unset. The
discovered URL retains the provider method key, while the direct URL
contains just the provider service timeout. The test also checks both
application versions, the service version and an explicit zero retry count.
The capture checks parameter construction and merging without a registry
or a network call.

Compare a local Java build or a release against the fixture from the Python
repository root. Set `DUBBO_TEST_JAVA_VERSION` to select a different version.

```sh
data=tests/unit/config/data
out=$(mktemp -d)
mvn -q -f samples/interop/java/java/pom.xml -Ddubbo.version="${DUBBO_TEST_JAVA_VERSION:-3.3.7}" \
  dependency:build-classpath -Dmdep.outputFile="$out/cp"
java --source 17 -Dorg.slf4j.simpleLogger.defaultLogLevel=error -cp "$(cat "$out/cp")" \
  "$data/OrderConfig.java.txt" > "$out/orders.csv"
diff -u "$data/orders.csv" "$out/orders.csv"
uv run --locked pytest tests/unit/config/test_urls.py -k method_settings_survive
```
