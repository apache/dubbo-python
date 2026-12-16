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

from dubbo.registry.retry import Deferred, retry_report
from dubbo.url import METADATA_REPORT_URL, URL

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("required", [True, False])
async def test_each_metadata_attempt_has_its_own_timeout(required):
    attempts = 0

    async def hang():
        nonlocal attempts
        attempts += 1
        await anyio.sleep(8)

    center = URL.parse(f"memory://meta?timeout=200&check={str(required).lower()}&retry-times=2&retry-period=50")
    registry = URL.parse("memory://r?timeout=1000").replace(attributes={METADATA_REPORT_URL: center})
    start = anyio.current_time()
    with pytest.raises(TimeoutError if required else Deferred):
        await retry_report(registry, hang)

    assert anyio.current_time() == pytest.approx(start + 0.7)
    assert attempts == 3


async def test_a_cancelled_report_is_not_retried():
    registry = URL.parse("memory://r?timeout=1000&retry-times=3")
    start = anyio.current_time()

    with anyio.move_on_after(0.1) as caller:
        await retry_report(registry, anyio.sleep_forever)

    assert caller.cancelled_caught
    assert anyio.current_time() == pytest.approx(start + 0.1)
