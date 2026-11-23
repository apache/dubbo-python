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

from contextlib import AsyncExitStack

import pytest

from dubbo.config import ConfigError
from dubbo.metadata import MetadataInfo
from dubbo.metadata.service.server import LocalMetadata

pytestmark = pytest.mark.anyio


async def test_local_metadata_serves_nothing_and_has_no_version_until_a_revision_is_served() -> None:
    async with AsyncExitStack() as stack:
        local = LocalMetadata({}, stack)

        assert (local.urls, local.version) == ((), None)


async def test_local_metadata_refuses_to_serve_an_application_without_tri_or_dubbo() -> None:
    async with AsyncExitStack() as stack:
        local = LocalMetadata({}, stack)

        with pytest.raises(ConfigError, match="served over tri or dubbo"):
            await local.serve(MetadataInfo(app="demo"))

        assert (local.urls, local.version) == ((), None)
