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

from dubbo import EndOfStream, StreamWrapper

pytestmark = pytest.mark.anyio


class _Recorded:
    """A stream of the messages ``a`` and ``b`` that records what is done to it."""

    def __init__(self) -> None:
        self.done: list[object] = []
        self.response_attachments = {"served-by": "echo"}
        self._messages = ["a", "b"]

    async def send(self, message: object) -> None:
        self.done.append(("send", message))

    async def end(self) -> None:
        self.done.append("end")

    async def receive(self) -> str:
        if not self._messages:
            raise EndOfStream
        return self._messages.pop(0)

    async def __aenter__(self) -> "_Recorded":
        self.done.append("enter")
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.done.append(("exit", exc))


async def test_a_stream_wrapper_passes_everything_on_to_its_stream():
    stream = _Recorded()
    error = RuntimeError("stop")

    async def talk() -> None:
        async with StreamWrapper(stream) as wrapper:
            await wrapper.send("q")
            await wrapper.end()
            received = [message async for message in wrapper]
            assert (received, wrapper.response_attachments) == (["a", "b"], {"served-by": "echo"})
            raise error

    with pytest.raises(RuntimeError, match="stop"):
        await talk()

    assert stream.done == ["enter", ("send", "q"), "end", ("exit", error)]


async def test_what_a_stream_wrapper_overrides_reaches_the_block_that_enters_it_through_the_wrappers_around_it():
    class Upper(StreamWrapper):
        async def receive(self) -> str:
            return (await super().receive()).upper()

    async with StreamWrapper(Upper(_Recorded())) as stream:
        received = [message async for message in stream]

    assert received == ["A", "B"]
