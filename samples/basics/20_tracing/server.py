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

# The provider: serves Greeter over Triple with the OpenTelemetry server tracing
# filter enabled, exporting finished SERVER spans to the console.

import asyncio

from dubbo import Dubbo
from dubbo.config import ApplicationConfig, ProtocolConfig, ProviderConfig, ServiceConfig
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor

from greeter import Greeter


class GreeterImpl(Greeter):
    async def greet(self, name: str) -> str:
        return f"Hello, {name}!"


def configure_tracing() -> None:
    provider = TracerProvider(resource=Resource.create({"service.name": "tracing-server"}))
    provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)


async def main() -> None:
    configure_tracing()
    app = Dubbo(
        application=ApplicationConfig(name="tracing-server"),
        protocols={"tri": ProtocolConfig(port=50051)},
        provider=ProviderConfig(filters=("otel-server-trace",)),
    )
    app.export(GreeterImpl(), config=ServiceConfig(serialization="hessian2"))

    async with app:
        print("Serving on port 50051; press Ctrl+C to stop")
        await app.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
