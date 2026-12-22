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

import json
from contextlib import ExitStack
from pathlib import Path

import attrs
import pytest
from multidict import MultiDict

from dubbo.cluster import LoadBalance
from dubbo.cluster.loadbalance.consistenthash import ConsistentHashLoadBalance
from dubbo.extension import ApplicationScope
from dubbo.filter.activecount import active_counts
from dubbo.rpc.invocation import Invoker
from dubbo.url import APPLICATION_SCOPE, URL


@pytest.fixture
def providers(invokers):
    return invokers("", "", "", port=20880)


@pytest.fixture
def hashed(providers, call):
    def select(load_balance: LoadBalance, *arguments: object, candidates: tuple[Invoker, ...] = providers) -> str:
        chosen = load_balance.select(candidates, attrs.evolve(call, arguments=arguments))

        return str(chosen.url.host)[-1]

    return select


@pytest.mark.parametrize("query", ["", "?hash.nodes=8"], ids=["default-nodes", "eight-nodes"])
def test_consistent_hash_preserves_the_recorded_dubbo_key_assignments(query, hashed):
    cases = json.loads((Path(__file__).parent / "data" / "consistenthash.json").read_text())[query]
    load_balance = ConsistentHashLoadBalance(URL.parse(f"consumer://h/test.Greeter{query}"))

    chosen = {argument: hashed(load_balance, int(argument) if argument.isdigit() else argument) for argument in cases}

    assert chosen == cases


@pytest.mark.parametrize(
    ("query", "arguments", "key"),
    [
        ("?hash.arguments=1", ("ignored", "alice"), ("alice",)),
        ("?hash.arguments=0,1,5", ("al", "ice"), ("alice",)),
        ("?greet.hash.arguments=1", ("x", "bob"), ("bob",)),
        ("?hash.arguments=-1", ("alice",), ()),
        ("", (None,), ("null",)),
        ("", (True,), ("true",)),
    ],
    ids=["second-argument", "joined-and-out-of-range", "method-override", "negative-index", "null", "boolean"],
)
def test_consistent_hash_builds_the_key_from_the_selected_arguments(query, arguments, key, hashed):
    selected = ConsistentHashLoadBalance(URL.parse(f"consumer://h/test.Greeter{query}"))
    default = ConsistentHashLoadBalance(URL(protocol="consumer"))

    assert hashed(selected, *arguments) == hashed(default, *key)


def test_consistent_hash_moves_only_the_keys_of_a_provider_that_leaves(hashed, providers):
    load_balance = ConsistentHashLoadBalance(URL(protocol="consumer"))
    keys = [f"key{index}" for index in range(300)]
    before = {key: hashed(load_balance, key) for key in keys}

    after = {key: hashed(load_balance, key, candidates=providers[:2]) for key in keys}

    assert {key: host for key, host in before.items() if host != "3"} == {
        key: host for key, host in after.items() if before[key] != "3"
    }
    assert set(after.values()) == {"1", "2"}


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("?hash.nodes=3", "at least 4"),
        ("?greet.hash.nodes=0", "at least 4"),
        ("?hash.arguments=first", "first"),
        ("?hash.balance.factor=0.99", "at least 1"),
        ("?greet.hash.balance.factor=0", "at least 1"),
        ("?hash.balance.factor=inf", "finite"),
        ("?hash.balance.factor=nan", "finite"),
        ("?hash.balance.factor=heavy", "heavy"),
    ],
    ids=[
        "too-few-nodes",
        "method-nodes",
        "non-integer-index",
        "factor-below-1",
        "method-factor",
        "infinite-factor",
        "nan-factor",
        "non-number-factor",
    ],
)
def test_consistent_hash_refuses_invalid_settings(query, message):
    with pytest.raises(ValueError, match=message):
        ConsistentHashLoadBalance(URL.parse(f"consumer://h/test.Greeter{query}"))


@pytest.mark.parametrize(
    ("query", "attachments", "key"),
    [
        ("?hash.attachment=session-id", {"session-id": "alice"}, "alice"),
        ("?hash.attachment=session-id", MultiDict([("session-id", "alice"), ("session-id", "bob")]), "alice"),
        ("?hash.attachment=tenant&greet.hash.attachment=session-id", {"tenant": "x", "session-id": "alice"}, "alice"),
        ("?hash.attachment=session-id", {"tenant": "x"}, "argument"),
    ],
    ids=["attachment", "first-of-repeated", "method-override", "arguments-without-the-attachment"],
)
def test_consistent_hash_takes_the_key_from_the_attachment_it_names(
    query, attachments, key, providers, invokers, call, hashed
):
    load_balance = ConsistentHashLoadBalance(URL.parse(f"consumer://h/test.Greeter{query}"))
    default = ConsistentHashLoadBalance(URL(protocol="consumer"))
    # Among this many providers, two keys go to one provider by chance too rarely to hide a wrong key.
    many = invokers(*[""] * 50)
    keyed = attrs.evolve(call, arguments=("argument",), attachments=attachments)

    assert load_balance.select(many, keyed) is default.select(many, attrs.evolve(call, arguments=(key,)))


@pytest.mark.parametrize("value", ["alice", b"\xff\x00"], ids=["text", "bytes"])
def test_calls_of_one_attachment_go_to_one_provider_whatever_their_arguments(value, providers, call):
    load_balance = ConsistentHashLoadBalance(URL.parse("consumer://h/test.Greeter?hash.attachment=session-bin"))

    chosen = {
        load_balance.select(
            providers, attrs.evolve(call, arguments=(argument,), attachments={"session-bin": value})
        ).url.host
        for argument in range(50)
    }

    assert len(chosen) == 1


@pytest.fixture
def application_url():
    def create(query: str) -> URL:
        return URL.parse(f"consumer://h/test.Greeter{query}").replace(
            attributes={APPLICATION_SCOPE: ApplicationScope()}
        )

    return create


def test_an_overloaded_provider_is_passed_over_for_the_next_on_the_ring_until_it_is_free(
    application_url, providers, call
):
    url = application_url("?hash.balance.factor=1")
    counts = active_counts(url)
    load_balance = ConsistentHashLoadBalance(url)
    owner = load_balance.select(providers, call)
    # The next provider on the ring takes the keys of one that leaves.
    others = tuple(provider for provider in providers if provider is not owner)
    following = load_balance.select(others, call)

    with counts.counting(owner.url, call.method):
        overloaded = load_balance.select(providers, call)

    assert overloaded is following
    assert load_balance.select(providers, call) is owner


@pytest.mark.parametrize(("factor", "percent"), [("1", 100), ("1.1", 110), ("1.25", 125), ("2", 200)])
def test_no_provider_exceeds_the_balance_factor_as_calls_pile_up_on_one_key(
    factor, percent, application_url, providers, call
):
    url = application_url(f"?hash.balance.factor={factor}")
    counts = active_counts(url)
    load_balance = ConsistentHashLoadBalance(url)

    with ExitStack() as stack:
        for total in range(1, 91):
            chosen = load_balance.select(providers, call)
            stack.enter_context(counts.counting(chosen.url, call.method))
            loads = sorted(counts.get(provider.url, call.method) for provider in providers)
            # The factor times the average over the three, rounded up, in whole numbers.
            assert loads[-1] <= -(-percent * total // 300)

    # The calls leave the owner of the key only for as many as the bound asks.
    assert loads[-1] == -(-percent * 90 // 300)


def test_a_balance_factor_of_a_method_bounds_that_method_alone(application_url, providers, invocation):
    url = application_url("?greet.hash.balance.factor=1")
    counts = active_counts(url)
    load_balance = ConsistentHashLoadBalance(url)
    greet, other = invocation("greet"), invocation("other")
    owner = load_balance.select(providers, greet)

    with counts.counting(owner.url, "greet"), counts.counting(owner.url, "other"):
        assert load_balance.select(providers, greet) is not owner
        assert load_balance.select(providers, other) is owner


def test_a_balance_factor_chooses_a_provider_among_two_at_one_address_when_it_is_the_busy_one(
    application_url, providers, call
):
    # A provider that serves two protocols on one port; the ring holds the later alone.
    first = providers[0]
    pair = (first, attrs.evolve(first, url=first.url.replace(protocol="dubbo")))
    url = application_url("?hash.balance.factor=1")
    counts = active_counts(url)

    with ExitStack() as stack:
        for _ in range(5):
            stack.enter_context(counts.counting(pair[1].url, call.method))

        assert ConsistentHashLoadBalance(url).select(pair, call) is pair[1]


def test_a_balance_factor_needs_the_application_that_keeps_the_counts():
    with pytest.raises(RuntimeError, match="belongs to no application"):
        ConsistentHashLoadBalance(URL.parse("consumer://h/test.Greeter?hash.balance.factor=1"))
