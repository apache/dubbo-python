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

import pytest

from dubbo.metadata.report.zookeeper import ZookeeperMetadataReport
from dubbo.url import URL

pytestmark = pytest.mark.anyio


async def test_a_report_that_is_not_connected_refuses_to_read_write_or_subscribe(memory_zookeeper) -> None:
    report = ZookeeperMetadataReport(URL.parse("zookeeper://127.0.0.1?client=memory"))

    with pytest.raises(RuntimeError, match="the metadata report is not connected"):
        await report.get_app_metadata("demo", "r1")
    with pytest.raises(RuntimeError, match="the metadata report is not connected"):
        await report.register_service_app_mapping("test.Greeter", "demo")
    with pytest.raises(RuntimeError, match="the metadata report is not connected"):
        async with report.subscribe_service_app_mapping("test.Greeter"):
            pass
