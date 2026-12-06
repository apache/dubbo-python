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

import logging

import anyio
import pytest

from dubbo.cluster.rule import ParamMatch, RuleWatch, StringMatch, entries, glob, rule_key
from dubbo.config_center import ConfigCenter
from dubbo.extension import ApplicationScope, extensions
from dubbo.url import APPLICATION_SCOPE, URL


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("tri://h:1/com.example.Users?version=1&group=a", "com.example.Users:1:a"),
        ("tri://h:1/com.example.Users", "com.example.Users::"),
        ("dubbo://h:1/shop/com.example.Users?interface=com.example.Users", "com.example.Users::"),
    ],
)
def test_the_rules_of_a_service_are_keyed_by_its_interface(url, key):
    assert rule_key(URL.parse(url)) == key


async def test_a_configuration_center_that_cannot_be_reached_is_tried_again_in_the_background(config_store):
    refusals = [OSError("refused")]
    create = config_store.create

    def connecting(url: URL):
        center = create(url)

        class Refusing(type(center)):
            __slots__ = ()

            async def __aenter__(self):
                if refusals:
                    raise refusals.pop()
                return await super().__aenter__()

        center.__class__ = Refusing
        return center

    extensions.register(ConfigCenter, "refusing", connecting)
    config_store.put("k", "value: 1")

    with anyio.fail_after(60):
        async with ApplicationScope() as scope:
            url = URL(protocol="refusing", attributes={APPLICATION_SCOPE: scope})
            async with RuleWatch(url, lambda rule: rule["value"]) as watch:
                await watch.follow("k")
                while not watch.rules:
                    await anyio.sleep(1)

    assert (watch.rules, refusals) == ({"k": 1}, [])


async def test_a_rule_that_applies_and_one_removed_are_logged(config_store, caplog):
    config_store.put("k", "value: 1")

    with caplog.at_level(logging.INFO), anyio.fail_after(5):
        async with ApplicationScope() as scope:
            url = URL(protocol="memory", attributes={APPLICATION_SCOPE: scope})
            async with RuleWatch(url, lambda rule: rule["value"]) as watch:
                await watch.follow("k")
                while not watch.rules:
                    await anyio.sleep(0.01)
                config_store.put("k", None)
                while watch.rules:
                    await anyio.sleep(0.01)

    assert caplog.messages == ["The rule k applies", "The rule k is removed"]


@pytest.mark.parametrize(
    ("test", "value", "matches"),
    [
        ({"exact": "a"}, "a", True),
        ({"exact": "a"}, "ab", False),
        ({"exact": "a"}, None, False),
        ({"prefix": "ab"}, "abc", True),
        ({"prefix": "ab"}, "a", False),
        # The whole value must match the regex.
        ({"regex": "a.c"}, "abc", True),
        ({"regex": "a.c"}, "abcd", False),
        ({"wildcard": "*"}, "anything", True),
        ({"wildcard": "*"}, None, False),
        ({"wildcard": "b"}, "b", True),
        ({"wildcard": "b"}, "c", False),
        ({"empty": "true"}, None, True),
        ({"empty": "true"}, "", True),
        ({"empty": "true"}, "a", False),
        ({"noempty": "true"}, "a", True),
        ({"noempty": "true"}, "", False),
        ({"noempty": "true"}, None, False),
        # The first test that is set and applies decides.
        ({"exact": "a", "prefix": "b"}, "a", True),
        ({"exact": "a", "empty": "true"}, None, True),
        ({}, "a", False),
    ],
    ids=repr,
)
def test_a_string_match_tests_a_value_by_the_first_test_it_sets(test, value, matches):
    assert StringMatch.from_rule(test, "service").matches(value) is matches


def test_a_string_match_with_a_regex_that_does_not_compile_is_refused():
    with pytest.raises(ValueError, match="service has an invalid regex"):
        StringMatch.from_rule({"regex": "("}, "service")


@pytest.mark.parametrize("value", ["a", ["a"], 1], ids=["text", "list", "number"])
def test_a_match_that_is_no_mapping_is_refused(value):
    with pytest.raises(ValueError, match="service of a rule must be a mapping"):
        StringMatch.from_rule(value, "service")


def test_a_list_of_a_rule_must_be_a_list():
    assert entries({"configs": None}, "configs") == []
    with pytest.raises(ValueError, match="configs of a rule must be a list"):
        entries({"configs": {"a": 1}}, "configs")


@pytest.mark.parametrize(
    ("pattern", "value", "matches"),
    [
        ("*", "x", True),
        ("a*", "abc", True),
        ("*c", "abc", True),
        ("a*c", "abc", True),
        ("a*c", "ab", False),
        # The last star alone stands for any text.
        ("a*b*c", "a*b-c", True),
        ("abc", "abc", True),
        ("abc", "abd", False),
        (None, "", True),
        ("", "", True),
        (None, "a", False),
        ("a", "", False),
    ],
    ids=repr,
)
def test_a_glob_lets_its_last_star_stand_for_any_text(pattern, value, matches):
    assert glob(pattern, value) is matches


def test_a_param_match_without_a_value_matches_nothing_and_one_with_it_tests_the_parameter():
    assert not ParamMatch.from_rule({"key": "env"}).matches({"env": "prod"})

    match = ParamMatch.from_rule({"key": "env", "value": {"exact": "prod"}})

    assert (match.matches({"env": "prod"}), match.matches({"env": "dev"}), match.matches({})) == (True, False, False)
    with pytest.raises(ValueError, match="needs a key"):
        ParamMatch.from_rule({"value": {"exact": "prod"}})
