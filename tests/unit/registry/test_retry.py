# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements. See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership. The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied. See the License for the
# specific language governing permissions and limitations
# under the License.

import anyio
import pytest

from dubbo.config import MetricsConfig, TracingConfig
from dubbo.extension import ApplicationScope
from dubbo.filter.telemetry import Telemetry
from dubbo.registry.retry import Deferred, check_center, retry_report
from dubbo.url import APPLICATION_SCOPE, METADATA_REPORT_URL, URL

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("required", [True, False])
async def test_each_metadata_attempt_has_its_own_timeout_and_counts_one_failure(required):
    telemetry = Telemetry("orders", MetricsConfig(enabled=True), TracingConfig())
    attempts = 0

    async def hang():
        nonlocal attempts
        attempts += 1
        await anyio.sleep(8)

    async with ApplicationScope() as scope, telemetry.open(scope):
        center = URL.parse(
            f"memory://user:hidden@meta?timeout=200&check={str(required).lower()}&retry-times=2&retry-period=50"
        ).replace(attributes={APPLICATION_SCOPE: scope})
        registry = URL.parse("memory://r?timeout=1000").replace(attributes={METADATA_REPORT_URL: center})
        start = anyio.current_time()
        with pytest.raises(TimeoutError if required else Deferred):
            await retry_report(registry, hang)
        assert anyio.current_time() == pytest.approx(start + 0.7)
        assert attempts == 3
        [metric] = telemetry.snapshot()
        assert (metric.stage, metric.count) == ("metadata", 3)
        assert "hidden" not in telemetry.prometheus()


async def test_disabling_center_metrics_and_cancelling_a_report_do_not_count_failures_or_retry():
    telemetry = Telemetry("orders", MetricsConfig(enabled=True, enable_registry=False), TracingConfig())
    async with ApplicationScope() as scope, telemetry.open(scope):
        registry = URL.parse("memory://r?timeout=1000&retry-times=3").replace(attributes={APPLICATION_SCOPE: scope})
        with pytest.raises(OSError, match="unavailable"), check_center(registry):
            raise OSError("unavailable")
        with anyio.move_on_after(0.1) as caller:
            await retry_report(registry, anyio.sleep_forever)
        assert caller.cancelled_caught
        assert not telemetry.snapshot()
