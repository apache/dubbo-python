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

"""Finds the method a plain HTTP request reaches: static paths in a dict, path templates in a tree of segments."""

from collections.abc import Iterable, Iterator, Sequence
from typing import Any
from urllib.parse import unquote

import attrs

from dubbo.rpc.rest import ANY_METHOD, PathTemplate, SegmentKind, path_template

__all__ = ["Found", "RestRouter", "RouteEntry", "WrongMethod"]


@attrs.define(frozen=True, kw_only=True)
class RouteEntry:
    """A method as plain HTTP reaches it.

    Attributes:
        path: The path template.
        methods: The HTTP methods it takes, upper-case, or ``*`` alone for
            every method.
        group: The group of its service.
        version: The version of its service.
        target: What serves it.
    """

    path: str
    methods: frozenset[str]
    group: str
    version: str
    target: Any
    # The path template as it is matched.
    template: PathTemplate = attrs.field(init=False)
    # Whether it takes every HTTP method.
    any_method: bool = attrs.field(init=False)

    def __attrs_post_init__(self) -> None:
        object.__setattr__(self, "template", path_template(self.path))
        object.__setattr__(self, "any_method", ANY_METHOD in self.methods)


@attrs.define(frozen=True)
class Found:
    """The endpoint that serves a request.

    Attributes:
        endpoint: The endpoint.
        variables: The values of the variables of its template, by name.
    """

    endpoint: RouteEntry
    variables: dict[str, str]


@attrs.define(frozen=True)
class WrongMethod:
    """The path is routed, but not for the request's method.

    Attributes:
        allowed: The methods the path takes.
    """

    allowed: frozenset[str]


@attrs.define
class _Node:
    """A segment of the path templates, with the endpoints whose templates end there."""

    endpoints: list[RouteEntry] = attrs.Factory(list)
    # The children by the literal segment that leads to each.
    literals: dict[str, "_Node"] = attrs.Factory(dict)
    # The child that takes any one segment.
    variable: "_Node | None" = None
    # The endpoints that take the rest of the path, at least one segment.
    rest: list[RouteEntry] = attrs.Factory(list)
    # The endpoints that take the rest of the path, empty or starting with a segment that is not.
    any: list[RouteEntry] = attrs.Factory(list)

    @property
    def used(self) -> bool:
        """Whether a template leads here or further."""
        return bool(self.endpoints or self.literals or self.variable or self.rest or self.any)


@attrs.define
class _Table:
    """The endpoints whose templates end with the same verb, or with none."""

    # Templates of literal segments only, by their segments; the others are in the tree.
    static: dict[tuple[str, ...], list[RouteEntry]] = attrs.Factory(dict)
    root: _Node = attrs.Factory(_Node)


# The endpoints of the templates of one shape that match a path, and the segments of the path they matched.
_Candidates = Iterator[tuple[list[RouteEntry], Sequence[str]]]


class RestRouter:
    """The endpoints of a server, found by method, path, and service group and version.

    A path is matched segment by segment, each percent-decoded alone, so
    that an encoded ``/`` stays within its segment. Templates are tried
    from the most specific, whatever order the endpoints are given in: one
    with a ``:verb`` before one without; then at each segment, text before
    ``*`` and ``{name}``, before ``{name:path}``, before ``**``. The verb
    of a path is what follows the last ``:`` of its last segment, as sent:
    an encoded ``%3A`` starts none, and a path whose verb no template has
    is matched whole, the verb in its last segment. With ``suffix``, a path
    that ends with ``.json`` is tried whole, then without it. A trailing
    ``/`` is ignored. Among the endpoints of one template, one that names the
    request's method is chosen before one that takes every method.

    An endpoint serves a request only when its group and version are the
    ones the request names, the empty ones when it names none; `find_alone`
    then finds the only service on a path.

    ``unique`` false keeps the first of endpoints that would conflict.

    Raises:
        ValueError: Two endpoints take the same method on paths of the same
            shape, for the same group and version, and ``unique`` is true.
    """

    def __init__(
        self,
        endpoints: Iterable[RouteEntry],
        *,
        unique: bool = True,
        case_sensitive: bool = True,
        trailing_slash: bool = True,
        suffix: bool = False,
    ) -> None:
        self._case_sensitive = case_sensitive
        self._trailing_slash = trailing_slash
        self._suffix = suffix
        # The templates without a verb, and those of each verb.
        self._plain = _Table()
        self._verbs: dict[str, _Table] = {}
        # Whether a service has a group or a version, which a request may leave unnamed.
        self._named = False
        # The path of the endpoint that took each shape, method, group and version.
        taken: dict[tuple[tuple[str, ...], str, str, str], str] = {}
        for endpoint in endpoints:
            template = endpoint.template
            segments, verb = template.segments, template.verb
            if not case_sensitive:
                segments = tuple((kind, text.casefold()) for kind, text in segments)
                verb = verb.casefold()
            # The template with its variables unnamed and their patterns spread out: /a/{x}, /a/{y} and /a/*
            # have the same shape, as have /a/{x=b/*} and /a/b/{y}.
            shape = (*(text if kind is SegmentKind.LITERAL else f"{{{kind.value}}}" for kind, text in segments), verb)
            keys = [(shape, method, endpoint.group, endpoint.version) for method in endpoint.methods]
            conflict = next((key for key in keys if key in taken), None)
            if conflict is not None:
                if not unique:
                    continue
                raise ValueError(
                    f"{conflict[1]} {endpoint.path} is routed twice, also as {taken[conflict]}, "
                    f"with group {endpoint.group!r} and version {endpoint.version!r}"
                )
            taken.update(dict.fromkeys(keys, endpoint.path))
            self._named = self._named or bool(endpoint.group or endpoint.version)
            table = self._verbs.setdefault(verb, _Table()) if verb else self._plain
            if all(kind is SegmentKind.LITERAL for kind, _ in segments):
                table.static.setdefault(tuple(text for _, text in segments), []).append(endpoint)
            else:
                _insert(table.root, segments, endpoint)

    def find(
        self, method: str, path: str, group: str | None, version: str | None, *, any_service: bool = False
    ) -> Found | WrongMethod | None:
        """Return what serves a request on ``path``, which starts with ``/`` and is percent-encoded as sent.

        ``group`` and ``version`` are ``None`` when the request does not name
        them, and an empty one is named; ``any_service`` matches endpoints of every group and version, as
        a CORS preflight request, which carries none, needs. ``None`` means no
        endpoint of the group and version serves the path.
        """
        split = self._split(path)
        if split is None:
            return None
        segments, colon = split
        # The methods of every endpoint on the path, for a 405 when none takes the request's.
        allowed: set[str] = set()
        # Templates from the most specific; the first with an endpoint of the method wins.
        for endpoints, matched in self._candidates(segments, colon):
            found = _choose(endpoints, method, group, version, allowed, any_service)
            if found is not None:
                return Found(found, found.template.capture(matched, path))

        return WrongMethod(frozenset(allowed)) if allowed else None

    def find_alone(self, method: str, path: str) -> Found | WrongMethod | None:
        """Return what serves a request that names no group or version, on a ``path`` that one service alone is on.

        `find` is asked first, for the service of the empty group and
        version; this then finds the only service whose endpoints match
        ``path``, whatever its group and version. ``None`` means the
        path has no endpoint, or those of several services.
        """
        # Without a group or a version to leave unnamed, `find` has found what there is.
        split = self._split(path) if self._named else None
        if split is None:
            return None
        services = {
            (endpoint.group, endpoint.version) for endpoints, _ in self._candidates(*split) for endpoint in endpoints
        }
        if len(services) != 1:
            return None
        return self.find(method, path, *services.pop())

    def _split(self, path: str) -> tuple[list[str], int] | None:
        """Return the decoded segments of ``path`` and where the last has the ``:`` of a verb, -1 for none.

        ``None`` means no endpoint is on the path: the router has none, or
        does not ignore the trailing ``/`` of the path.
        """
        if not self._plain.static and not self._plain.root.used and not self._verbs:
            return None
        segments = path[1:].split("/")
        # A trailing "/" leaves an empty last segment.
        if not segments[-1]:
            if len(segments) > 1 and not self._trailing_slash:
                return None
            segments.pop()
        # The verb is looked for before decoding, so that an encoded ":" starts none.
        colon = segments[-1].rfind(":") if segments and self._verbs else -1
        if "%" in path:
            if colon > 0:
                colon = len(unquote(segments[-1][:colon]))
            segments = [unquote(segment) for segment in segments]
        return segments, colon

    def _candidates(self, segments: Sequence[str], colon: int) -> _Candidates:
        """Yield the endpoints whose templates match ``segments``, the most specific first, with the segments they matched.

        ``colon`` is where the last segment has the ``:`` of a verb, as `_split` gives it.
        """
        paths = [segments]
        # A path that ends with ".json" is then matched without it.
        if self._suffix and segments and segments[-1].lower().endswith(".json") and len(segments[-1]) > 5:
            paths.append((*segments[:-1], segments[-1][:-5]))
        for path in paths:
            # The templates of the verb of the path, matched without it, then those without a verb, which take the
            # last segment whole.
            tables = [(self._plain, path)]
            if colon > 0:
                verb = path[-1][colon + 1 :]
                table = self._verbs.get(verb if self._case_sensitive else verb.casefold())
                if table is not None:
                    tables.insert(0, (table, (*path[:-1], path[-1][:colon])))
            for table, matched in tables:
                literals = tuple(matched) if self._case_sensitive else tuple(s.casefold() for s in matched)
                static = table.static.get(literals)
                if static is not None:
                    yield static, matched
                for endpoints in _walk(table.root, matched, literals, 0):
                    yield endpoints, matched


def _insert(root: _Node, segments: Sequence[tuple[SegmentKind, str]], endpoint: RouteEntry) -> None:
    """Add ``endpoint`` to the tree of ``root`` along its template's ``segments``."""
    node = root
    for kind, text in segments:
        if kind is SegmentKind.LITERAL:
            node = node.literals.setdefault(text, _Node())
        elif kind is SegmentKind.ONE:
            if node.variable is None:
                node.variable = _Node()
            node = node.variable
        else:
            # What takes the rest of the path is the last segment.
            (node.rest if kind is SegmentKind.REST else node.any).append(endpoint)
            return
    node.endpoints.append(endpoint)


def _walk(node: _Node, segments: Sequence[str], literals: Sequence[str], index: int) -> Iterator[list[RouteEntry]]:
    """Yield the endpoints whose templates match ``segments`` from ``index``, the most specific first."""
    # The end of the path: the templates that end here, then those that take an empty rest.
    if index == len(segments):
        if node.endpoints:
            yield node.endpoints
        if node.any:
            yield node.any
        return

    # Literal before one segment before the rest; a single segment is never empty.
    child = node.literals.get(literals[index])
    if child is not None:
        yield from _walk(child, segments, literals, index + 1)
    if node.variable is not None and segments[index]:
        yield from _walk(node.variable, segments, literals, index + 1)
    if node.rest:
        yield node.rest
    # A rest that starts with an empty segment would start with "/", which google.api.http keeps from variables.
    if node.any and segments[index]:
        yield node.any


def _choose(
    endpoints: list[RouteEntry],
    method: str,
    group: str | None,
    version: str | None,
    allowed: set[str],
    any_service: bool,
) -> RouteEntry | None:
    """Return the endpoint of ``method``, ``group`` and ``version``, noting the methods the group and version take."""
    group = group or ""
    version = version or ""
    found: RouteEntry | None = None
    # The first endpoint that takes every method, which gives way to one that names the method.
    fallback: RouteEntry | None = None
    for endpoint in endpoints:
        if not any_service and (endpoint.group != group or endpoint.version != version):
            continue
        allowed |= endpoint.methods
        if found is None and method in endpoint.methods:
            found = endpoint
        elif fallback is None and endpoint.any_method:
            fallback = endpoint
    return found or fallback
