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

from dubbo.protocol.triple.rest.router import Found, RestRouter, RouteEntry, WrongMethod


def _endpoint(path: str, *methods: str, group: str = "", version: str = "") -> RouteEntry:
    return RouteEntry(path=path, methods=frozenset(methods or ("GET",)), group=group, version=version, target=path)


def _find(router: RestRouter, path: str, method: str = "GET", group: str | None = None, version: str | None = None):
    found = router.find(method, path, group, version)
    assert isinstance(found, Found)
    return found.endpoint.target, found.variables


def test_text_beats_a_segment_variable_beats_the_rest_whatever_the_order() -> None:
    router = RestRouter(
        [_endpoint("/files/{rest:path}"), _endpoint("/users/{id}"), _endpoint("/users/me"), _endpoint("/{a}/{b}")]
    )

    assert _find(router, "/users/me") == ("/users/me", {})
    assert _find(router, "/users/42") == ("/users/{id}", {"id": "42"})
    assert _find(router, "/files/a/b.txt") == ("/files/{rest:path}", {"rest": "a/b.txt"})
    assert _find(router, "/files/x") == ("/files/{rest:path}", {"rest": "x"})
    assert _find(router, "/teams/7") == ("/{a}/{b}", {"a": "teams", "b": "7"})


def test_a_text_match_that_lacks_the_method_falls_back_to_a_template() -> None:
    router = RestRouter([_endpoint("/users/me", "GET"), _endpoint("/users/{id}", "DELETE")])

    assert _find(router, "/users/me", "DELETE") == ("/users/{id}", {"id": "me"})


def test_a_path_routed_for_other_methods_is_not_allowed() -> None:
    router = RestRouter([_endpoint("/users/{id}", "GET", "PUT")])

    assert router.find("POST", "/users/1", None, None) == WrongMethod(frozenset({"GET", "PUT"}))
    assert router.find("GET", "/teams/1", None, None) is None


def test_a_trailing_slash_and_empty_segments_are_handled() -> None:
    router = RestRouter([_endpoint("/"), _endpoint("/users"), _endpoint("/users/{id}")])

    assert _find(router, "/")[0] == "/"
    assert _find(router, "/users/")[0] == "/users"
    assert router.find("GET", "/users//x", None, None) is None


@pytest.mark.parametrize(
    ("group", "version", "chosen"),
    [
        (None, None, ("", "")),
        ("", "", ("", "")),
        ("g", "2.0.0", ("g", "2.0.0")),
        ("g", "1.0.0", ("g", "1.0.0")),
        ("g", "3.0.0", None),
        ("g", None, None),
        ("other", "2.0.0", None),
        (None, "2.0.0", None),
    ],
)
def test_only_the_group_and_version_a_request_names_serve_it(group, version, chosen) -> None:
    router = RestRouter(
        [
            _endpoint("/users", group="", version=""),
            _endpoint("/users", group="g", version="2.0.0"),
            _endpoint("/users", group="g", version="1.0.0"),
        ]
    )

    found = router.find("GET", "/users", group, version)

    assert (None if found is None else (found.endpoint.group, found.endpoint.version)) == chosen


def test_a_path_that_one_service_alone_is_on_is_found_whatever_its_group_and_version() -> None:
    router = RestRouter(
        [
            _endpoint("/users", "GET", group="g", version="1.0.0"),
            _endpoint("/users/{id}", "POST", group="g", version="1.0.0"),
            _endpoint("/orders/new", group="g", version="1.0.0"),
            _endpoint("/orders/{id}", group="g", version="2.0.0"),
        ]
    )

    assert router.find("GET", "/users", None, None) is None
    assert isinstance(router.find_alone("GET", "/users"), Found)
    assert router.find_alone("GET", "/users/7") == WrongMethod(frozenset({"POST"}))
    assert isinstance(router.find_alone("GET", "/orders/7"), Found)
    # Two services have templates that match the path.
    assert router.find_alone("GET", "/orders/new") is None
    assert router.find_alone("GET", "/missing") is None


def test_a_trailing_slash_does_not_hide_the_one_service_a_path_is_on() -> None:
    router = RestRouter([_endpoint("/users/{id}", group="g", version="1.0.0")])

    found = router.find_alone("GET", "/users/7/")

    assert isinstance(found, Found)
    assert (found.endpoint.group, found.variables) == ("g", {"id": "7"})


def test_a_template_of_another_group_gives_way_to_a_wider_one_of_the_request_group() -> None:
    router = RestRouter([_endpoint("/users/me", group="admin"), _endpoint("/users/{id}", "GET", "POST")])

    assert _find(router, "/users/me")[0] == "/users/{id}"
    assert router.find("DELETE", "/users/me", None, None) == WrongMethod(frozenset({"GET", "POST"}))


@pytest.mark.parametrize(
    ("first", "second"),
    [("/users/{id}", "/users/{name}"), ("/users", "/users/"), ("/a/{p:path}", "/a/{q:path}")],
)
def test_two_endpoints_of_the_same_shape_method_and_service_conflict(first, second) -> None:
    with pytest.raises(ValueError, match="routed twice"):
        RestRouter([_endpoint(first.rstrip("/") or "/"), _endpoint(second.rstrip("/") or "/")])

    RestRouter([_endpoint(first, "GET"), _endpoint(second.rstrip("/") or "/", "POST")])
    RestRouter([_endpoint(first, group="a"), _endpoint(second.rstrip("/") or "/", group="b")])


def test_an_encoded_slash_stays_within_its_segment() -> None:
    router = RestRouter([_endpoint("/files/a/b"), _endpoint("/files/{name}")])

    found = router.find("GET", "/files/a%2Fb", None, None)

    assert isinstance(found, Found)
    assert (found.endpoint.path, found.variables) == ("/files/{name}", {"name": "a/b"})


def test_endpoints_that_conflict_keep_the_first_when_not_unique() -> None:
    first, second = _endpoint("/users/{id}"), _endpoint("/users/{name}")

    router = RestRouter([first, second], unique=False)

    assert _find(router, "/users/1")[0] == "/users/{id}"


def test_case_folding_matches_literals_only_and_detects_collisions():
    router = RestRouter([_endpoint("/Files/{ID}/Data")], case_sensitive=False)
    assert _find(router, "/FILES/aBc/DATA") == ("/Files/{ID}/Data", {"ID": "aBc"})
    with pytest.raises(ValueError, match="routed twice"):
        RestRouter([_endpoint("/Files/{id}"), _endpoint("/files/{name}")], case_sensitive=False)


def test_json_suffix_is_a_fallback_and_strict_slashes_keep_the_root():
    router = RestRouter(
        [_endpoint("/"), _endpoint("/doc"), _endpoint("/doc.json"), _endpoint("/image"), _endpoint("/users/{id}")],
        trailing_slash=False,
        suffix=True,
    )
    assert _find(router, "/")[0] == "/"
    assert _find(router, "/doc.json")[0] == "/doc.json"
    assert _find(router, "/image.json")[0] == "/image"
    assert _find(router, "/users/Zo%C3%AB.json")[1] == {"id": "Zoë.json"}
    assert router.find_alone("GET", "/doc/") is None
    assert router.find("GET", "/image.xml", None, None) is None


def test_a_verb_is_what_follows_the_last_colon_of_the_last_segment() -> None:
    router = RestRouter([_endpoint("/tasks/{id}:cancel", "POST"), _endpoint("/message:send", "POST")])

    assert _find(router, "/tasks/7:cancel", "POST") == ("/tasks/{id}:cancel", {"id": "7"})
    assert _find(router, "/tasks/a:b:cancel", "POST") == ("/tasks/{id}:cancel", {"id": "a:b"})
    assert _find(router, "/message:send", "POST") == ("/message:send", {})
    assert router.find("POST", "/tasks/:cancel", None, None) is None
    assert router.find("POST", "/tasks:cancel/7", None, None) is None


def test_a_path_whose_verb_no_template_has_is_matched_whole() -> None:
    router = RestRouter([_endpoint("/tasks/{id}:cancel", "POST"), _endpoint("/tasks/{id}", "POST")])

    assert _find(router, "/tasks/7:cancel", "POST")[0] == "/tasks/{id}:cancel"
    assert _find(router, "/tasks/7:start", "POST") == ("/tasks/{id}", {"id": "7:start"})
    assert _find(router, "/tasks/7", "POST") == ("/tasks/{id}", {"id": "7"})


def test_an_encoded_colon_starts_no_verb() -> None:
    router = RestRouter([_endpoint("/tasks/{id}:cancel"), _endpoint("/tasks/{id}")])

    assert _find(router, "/tasks/7%3Acancel") == ("/tasks/{id}", {"id": "7:cancel"})
    assert _find(router, "/tasks/a%3Ab:cancel") == ("/tasks/{id}:cancel", {"id": "a:b"})


def test_a_verb_template_that_lacks_the_method_gives_way_to_one_without_a_verb() -> None:
    router = RestRouter([_endpoint("/tasks/{id}:cancel", "POST"), _endpoint("/tasks/{id}", "GET")])

    assert _find(router, "/tasks/7:cancel", "GET") == ("/tasks/{id}", {"id": "7:cancel"})
    assert router.find("DELETE", "/tasks/7:cancel", None, None) == WrongMethod(frozenset({"GET", "POST"}))


def test_a_variable_with_a_pattern_takes_its_segments_as_one_value() -> None:
    router = RestRouter([_endpoint("/v1/{name=projects/*/topics/*}"), _endpoint("/v1/{parent=projects/*}/topics:list")])

    assert _find(router, "/v1/projects/p1/topics/t1") == (
        "/v1/{name=projects/*/topics/*}",
        {"name": "projects/p1/topics/t1"},
    )
    assert _find(router, "/v1/projects/p1/topics:list")[1] == {"parent": "projects/p1"}
    assert router.find("GET", "/v1/folders/p1/topics/t1", None, None) is None


def test_an_encoded_slash_stays_encoded_in_a_value_of_several_segments_alone() -> None:
    router = RestRouter([_endpoint("/a/{name=x/*}:run"), _endpoint("/b/{name=*}"), _endpoint("/c/{name:path}")])

    # As sent, in either case, and beside what is decoded.
    assert _find(router, "/a/x/p%2Fq%2fr%20s:run")[1] == {"name": "x/p%2Fq%2fr s"}
    assert _find(router, "/a/x/%C3%A9%252F:run")[1] == {"name": "x/\u00e9%2F"}
    assert _find(router, "/b/p%2Fq")[1] == {"name": "p/q"}
    assert _find(router, "/c/x/p%2Fq")[1] == {"name": "x/p/q"}


def test_a_double_wildcard_takes_the_rest_of_the_path_or_none() -> None:
    router = RestRouter([_endpoint("/files/{name=**}"), _endpoint("/all/**"), _endpoint("/some/{rest:path}")])

    assert _find(router, "/files/a/b") == ("/files/{name=**}", {"name": "a/b"})
    assert _find(router, "/files") == ("/files/{name=**}", {"name": ""})
    assert _find(router, "/files/") == ("/files/{name=**}", {"name": ""})
    assert _find(router, "/all/x/y") == ("/all/**", {})
    assert _find(router, "/files/a//b")[1] == {"name": "a//b"}
    assert _find(router, "/some/x")[1] == {"rest": "x"}
    assert router.find("GET", "/some", None, None) is None


def test_a_double_wildcard_takes_no_rest_that_starts_with_a_slash() -> None:
    router = RestRouter([_endpoint("/files/{name=**}:watch"), _endpoint("/all/{name=**}")])

    assert _find(router, "/files/extra:watch")[1] == {"name": "extra"}
    assert _find(router, "/files:watch")[1] == {"name": ""}
    assert router.find("GET", "/files//extra:watch", None, None) is None
    assert router.find("GET", "/all//extra", None, None) is None


def test_the_text_of_a_template_matches_however_either_is_encoded() -> None:
    router = RestRouter(
        [_endpoint("/rooms%3Aarchive/{name}:watch"), _endpoint("/caf\u00e9/a%2Fb"), _endpoint("/%2A/x")]
    )

    assert _find(router, "/rooms%3Aarchive/7:watch")[1] == {"name": "7"}
    assert _find(router, "/rooms:archive/7:watch")[1] == {"name": "7"}
    assert _find(router, "/caf%C3%A9/a%2fb")[0] == "/caf\u00e9/a%2Fb"
    assert router.find("GET", "/rooms%253Aarchive/7:watch", None, None) is None
    assert router.find("GET", "/y/x", None, None) is None
    with pytest.raises(ValueError, match="routed twice"):
        RestRouter([_endpoint("/rooms%3Aarchive/x"), _endpoint("/rooms:archive/x")])


def test_a_wildcard_outside_a_variable_takes_any_one_segment() -> None:
    router = RestRouter([_endpoint("/v1/*/items/{id}")])

    assert _find(router, "/v1/shop/items/7") == ("/v1/*/items/{id}", {"id": "7"})
    assert router.find("GET", "/v1/items/7", None, None) is None
    assert router.find("GET", "/v1//items/7", None, None) is None


def test_text_beats_one_segment_beats_a_rest_of_one_or_more_beats_any_rest() -> None:
    router = RestRouter([_endpoint("/a/**"), _endpoint("/a/{rest:path}"), _endpoint("/a/*"), _endpoint("/a/b")])

    assert _find(router, "/a/b")[0] == "/a/b"
    assert _find(router, "/a/c")[0] == "/a/*"
    assert _find(router, "/a/c/d")[0] == "/a/{rest:path}"
    assert _find(router, "/a")[0] == "/a/**"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("/a/{x=b/*}", "/a/b/{y}"),
        ("/a/*", "/a/{x}"),
        ("/a/**", "/a/{x=**}"),
        ("/a/{x}:run", "/a/{y=*}:run"),
    ],
)
def test_templates_that_match_the_same_paths_conflict_however_they_are_written(first, second) -> None:
    with pytest.raises(ValueError, match="routed twice"):
        RestRouter([_endpoint(first), _endpoint(second)])


def test_a_verb_sets_templates_apart() -> None:
    router = RestRouter([_endpoint("/a/{x}:run"), _endpoint("/a/{x}:stop"), _endpoint("/a/{x}")])

    assert [_find(router, path)[0] for path in ("/a/1:run", "/a/1:stop", "/a/1")] == [
        "/a/{x}:run",
        "/a/{x}:stop",
        "/a/{x}",
    ]


def test_an_endpoint_of_every_method_gives_way_to_one_that_names_the_method() -> None:
    router = RestRouter([_endpoint("/pages/{name}", "*"), _endpoint("/pages/{id}", "GET")])

    assert _find(router, "/pages/x", "GET")[0] == "/pages/{id}"
    assert _find(router, "/pages/x", "DELETE")[0] == "/pages/{name}"
    assert _find(router, "/pages/x", "PURGE")[0] == "/pages/{name}"
    with pytest.raises(ValueError, match="routed twice"):
        RestRouter([_endpoint("/pages/{name}", "*"), _endpoint("/pages/{id}", "*")])


def test_the_matching_options_apply_to_a_path_with_a_verb() -> None:
    router = RestRouter([_endpoint("/Tasks/{id}:Cancel")], case_sensitive=False, suffix=True)

    assert _find(router, "/tasks/7:CANCEL")[1] == {"id": "7"}
    assert _find(router, "/tasks/7:cancel/")[1] == {"id": "7"}
    assert _find(router, "/tasks/7:cancel.json")[1] == {"id": "7"}
