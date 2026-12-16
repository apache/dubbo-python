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

# The consumer: calls Greeter with OpenTelemetry tracing enabled on the
# application, exporting its CLIENT span to the console and propagating W3C
# TraceContext to the server.

import asyncio

from dubbo import Dubbo
from dubbo.config import ApplicationConfig, ReferenceConfig
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor

from greeter import Greeter


def configure_tracing() -> None:
    provider = TracerProvider(resource=Resource.create({"service.name": "tracing-client"}))
    provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)


async def main() -> None:
    configure_tracing()
    app = Dubbo(application=ApplicationConfig(name="tracing-client", tracing=True))
    greeter = app.refer(
        Greeter,
        url="tri://127.0.0.1:50051",
        config=ReferenceConfig(serialization="hessian2"),
    )

    async with app:
        print(await greeter.greet("Dubbo"))


if __name__ == "__main__":
    asyncio.run(main())
