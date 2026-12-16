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
import attrs
import pytest

import dubbo
from dubbo import Invocation, Invoker, Method, Parameter, Result, RpcType, Service, Status
from dubbo.extension import ApplicationScope
from dubbo.protocol.local import LocalInvoker, LocalService
from dubbo.url import APPLICATION_SCOPE, URL

pytestmark = pytest.mark.anyio

_GREET = Method(name="greet", request=(Parameter(name="name", type=str),), response=str)
_GREETER = Service(interface="test.Greeter", methods=(_GREET,))


@attrs.define(kw_only=True)
class _Handler(Invoker):
    """Answers with what the call carried, holding the calls of ``hold`` until ``release`` is set."""

    url: URL
    entered: anyio.Event = attrs.field(factory=anyio.Event)
    release: anyio.Event = attrs.field(factory=anyio.Event)
    seen: list[tuple[tuple, dict]] = attrs.field(factory=list)
    closed: bool = False

    async def invoke(self, invocation: Invocation) -> Result:
        self.seen.append((invocation.arguments, dict(dubbo.incoming().attachments)))
        if invocation.arguments == ("hold",):
            self.entered.set()
            await self.release.wait()
        return Result(value=invocation.arguments[0])

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def scope() -> ApplicationScope:
    return ApplicationScope()


@pytest.fixture
def serve(scope):
    def create(query: str = "") -> tuple[LocalService, _Handler]:
        url = URL.parse(f"local:///test.Greeter?{query}").replace(attributes={APPLICATION_SCOPE: scope})
        handler = _Handler(url=url)
        return LocalService(handler, _GREETER), handler

    return create


@pytest.fixture
def reference(scope):
    def create(query: str = "") -> LocalInvoker:
        url = URL.parse(f"consumer:///test.Greeter?scope=local&{query}")
        return LocalInvoker(url.replace(attributes={APPLICATION_SCOPE: scope}))

    return create


def _call(*arguments: object, method: Method = _GREET, **attachments: str) -> Invocation:
    return Invocation(
        interface="test.Greeter", method=method.name, definition=method, arguments=arguments, attachments=attachments
    )


async def test_a_local_invoker_is_available_only_while_its_service_is_served(serve, reference):
    invoker = reference()
    before = (invoker.available, (await invoker.invoke(_call("a"))).error.status)

    service, _ = serve()
    during = (invoker.available, (await invoker.invoke(_call("a"))).value)
    await service.aclose()

    after = (invoker.available, (await invoker.invoke(_call("a"))).error.status)
    assert (before, during, after) == ((False, Status.UNAVAILABLE), (True, "a"), (False, Status.UNAVAILABLE))


async def test_a_local_call_finds_the_service_of_its_group_and_version_only(serve, reference):
    serve("group=red&version=2")

    assert reference("group=red&version=2").available
    assert not reference("group=blue&version=2").available
    assert not reference().available


async def test_a_second_local_service_of_one_key_is_refused(serve):
    serve("version=1")

    with pytest.raises(ValueError, match=r"duplicate local service 'test\.Greeter:1'"):
        serve("version=1")


async def test_a_local_call_passes_its_argument_and_result_by_reference(serve, reference):
    serve()
    argument = ["not", "copied"]

    result = await reference().invoke(_call(argument))

    assert result.value is argument


async def test_a_local_call_carries_the_token_of_the_service_and_refuses_one_from_the_caller(serve, reference):
    _, handler = serve("token=s3")
    invoker = reference()

    served = await invoker.invoke(_call("a", tenant="one"))
    refused = await invoker.invoke(_call("a", token="forged"))

    assert (served.value, handler.seen) == ("a", [(("a",), {"tenant": "one", "token": "s3"})])
    assert (refused.error.status, refused.error.message) == (Status.INVALID_ARGUMENT, "token is reserved")


@pytest.mark.parametrize(
    ("consumer", "provider", "expected"),
    [
        ("greet.timeout=100&timeout=400", "greet.timeout=200&timeout=300", 0.1),
        ("timeout=400", "greet.timeout=200&timeout=300", 0.2),
        ("timeout=400", "timeout=300", 0.4),
        ("", "timeout=300", 0.3),
        ("", "", 1.0),
    ],
    ids=["method of the reference", "method of the service", "reference", "service", "default"],
)
async def test_a_local_call_may_take_the_first_timeout_set_among(consumer, provider, expected, serve, reference):
    serve(provider)
    started = anyio.current_time()

    result = await reference(consumer).invoke(_call("hold"))

    assert result.error.status is Status.DEADLINE_EXCEEDED
    assert anyio.current_time() - started == pytest.approx(expected)


async def test_a_local_call_that_is_not_unary_is_unimplemented(serve, reference):
    serve()
    stream = attrs.evolve(_GREET, rpc_type=RpcType.SERVER_STREAM)

    result = await reference().invoke(_call("a", method=stream))

    assert (result.error.status, result.error.message) == (Status.UNIMPLEMENTED, "local calls are unary")


async def test_a_local_reference_that_expects_no_response_is_refused(reference):
    with pytest.raises(ValueError, match="local calls require a response"):
        reference("return=false")


async def test_closing_a_service_waits_for_a_running_call_that_ends_within_its_grace(serve, reference):
    service, handler = serve("shutwait=200")
    invoker = reference("timeout=60000")
    results = []

    async def call():
        results.append(await invoker.invoke(_call("hold")))

    async def release():
        await anyio.sleep(0.05)
        handler.release.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call)
        await handler.entered.wait()
        tasks.start_soon(release)
        started = anyio.current_time()
        await service.aclose()
        waited = anyio.current_time() - started

    assert (waited, results, handler.closed) == (pytest.approx(0.05), [Result(value="hold")], True)


async def test_closing_a_service_fails_a_call_that_outlasts_its_grace_and_leaves_the_caller_running(serve, reference):
    service, handler = serve("shutwait=200")
    invoker = reference("timeout=60000")
    outcomes = []

    async def call():
        result = await invoker.invoke(_call("hold"))
        await anyio.sleep(0)
        outcomes.append((result.error.status, result.error.message))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call)
        await handler.entered.wait()
        started = anyio.current_time()
        await service.aclose()
        waited = anyio.current_time() - started

    assert waited == pytest.approx(0.2)
    assert outcomes == [(Status.UNAVAILABLE, "the local service test.Greeter stopped before greet completed")]
    assert handler.closed


async def test_a_cancelled_close_fails_the_running_calls_at_once_and_still_closes_the_invoker(serve, reference):
    service, handler = serve("shutwait=60000")
    invoker = reference("timeout=60000")
    outcomes = []

    async def call():
        outcomes.append((await invoker.invoke(_call("hold"))).error.status)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(call)
        await handler.entered.wait()
        started = anyio.current_time()
        with anyio.move_on_after(0.01):
            await service.aclose()
        waited = anyio.current_time() - started

    assert (waited, outcomes, handler.closed) == (pytest.approx(0.01), [Status.UNAVAILABLE], True)


async def test_cancelling_the_caller_of_a_local_call_cancels_it(serve, reference):
    service, _ = serve()
    invoker = reference("timeout=60000")

    with anyio.move_on_after(0.01) as scope:
        await invoker.invoke(_call("hold"))

    assert scope.cancelled_caught
    started = anyio.current_time()
    await service.aclose()
    assert anyio.current_time() == started
