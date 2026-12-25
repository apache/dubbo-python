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

"""How plain HTTP reaches the methods of a service: the routes they are served on."""

import enum
import functools
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, TypedDict, TypeVar, Unpack
from urllib.parse import unquote

import attrs

__all__ = [
    "HttpRoute",
    "PathTemplate",
    "PathVariable",
    "SegmentKind",
    "delete",
    "get",
    "patch",
    "path_template",
    "post",
    "put",
    "route",
]

T = TypeVar("T")
# The attribute of a decorated method that holds its routes, a tuple of HttpRoute, or of a class that holds its path
# prefix.
HTTP_ATTRIBUTE = "__dubbo_http__"

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
# A "/" outside the braces of a variable, which separates the segments of a path template.
_SEPARATOR = re.compile(r"/(?![^{}]*\})")
# A variable of a path template: its name, a field path, then nothing, ":path", or "=" and the pattern it matches.
_VARIABLE = re.compile(rf"\{{({_NAME}(?:\.{_NAME})*)(?:(:path)|=([^{{}}]*))?\}}")
_FIELD = re.compile(_NAME)
# An encoded "/" of a request path.
_ENCODED_SLASH = re.compile(r"(%2[Ff])")
# A method name is an HTTP token, RFC 9110 section 9.
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# The method of a route that takes every HTTP method.
ANY_METHOD = "*"


class SegmentKind(enum.Enum):
    """What one segment of a path template matches.

    Attributes:
        LITERAL: The segment's own text.
        ONE: Any one segment, as ``*`` and ``{name}`` do.
        REST: The rest of the path, one segment or more, as ``{name:path}``
            does.
        ANY: The rest of the path, no segment or more, as ``**`` does.
    """

    LITERAL = "literal"
    ONE = "*"
    REST = "path"
    ANY = "**"


@attrs.define(frozen=True)
class PathVariable:
    """A variable of a path template, and the segments of a path it takes.

    Attributes:
        name: The name of the parameter that takes it, or the path of a
            field of a protobuf message, such as ``book.id``.
        start: The index of its first segment.
        stop: The index after its last segment; ``None`` when it takes the
            rest of the path.
        pattern: Whether the template gives it a pattern, as in
            ``{name=shelves/*}``; its value then keeps an encoded ``/`` as
            sent, ``%2F`` or ``%2f``, unless the pattern is one segment.
    """

    name: str
    start: int
    stop: int | None
    pattern: bool


@attrs.define(frozen=True)
class PathTemplate:
    """A path template as a route matches it: its segments, with the patterns of its variables among them.

    Attributes:
        segments: What each segment matches, with the text of a literal one,
            percent-decoded.
        variables: The variables, in order.
        verb: The text after the ``:`` that ends the last segment,
            percent-decoded, as ``cancel`` in ``/tasks/{id}:cancel``; empty
            when there is none.
    """

    segments: tuple[tuple[SegmentKind, str], ...]
    variables: tuple[PathVariable, ...]
    verb: str
    # The name and the segment of each variable, when each is of one segment.
    _singles: tuple[tuple[str, int], ...] | None = attrs.field(init=False, eq=False, repr=False)

    def __attrs_post_init__(self) -> None:
        singles = None
        if all(variable.stop == variable.start + 1 for variable in self.variables):
            singles = tuple((variable.name, variable.start) for variable in self.variables)
        object.__setattr__(self, "_singles", singles)

    def capture(self, segments: Sequence[str], path: str) -> dict[str, str]:
        """Return the value of each variable by name, from the percent-decoded ``segments`` the template matches.

        ``path`` is the request path they come from, as sent.
        """
        if self._singles is not None:
            return {name: segments[index] for name, index in self._singles}
        values = {}
        for variable in self.variables:
            start, stop = variable.start, variable.stop
            if stop == start + 1:
                values[variable.name] = segments[start]
            elif variable.pattern:
                kept = _keeping_slashes(segments, path) if "%2" in path else segments
                values[variable.name] = "/".join(kept[start:stop])
            else:
                values[variable.name] = "/".join(segments[start:stop])
        return values


def _keeping_slashes(segments: Sequence[str], path: str) -> list[str]:
    """Return ``segments`` with each ``/`` within one encoded as ``path``, the path they come from, has it."""
    kept = []
    for segment, sent in zip(segments, path[1:].split("/"), strict=False):
        # Every second part is an encoded "/", which stays as it is.
        parts = _ENCODED_SLASH.split(sent)
        text = "".join(part if index % 2 else unquote(part) for index, part in enumerate(parts))
        # The last segment is matched without its verb, and an encoded "/" is three characters, not one.
        kept.append(text[: len(segment) + 2 * segment.count("/")])
    return kept


@functools.cache
def path_template(path: str) -> PathTemplate:
    """Return the path template ``path`` as a route matches it; each template is read once.

    Raises:
        ValueError: ``path`` does not start with ``/``, ends with ``/`` or
            has an empty segment; a segment is not text, ``*``, ``**`` or
            one ``{variable}``; a variable repeats; ``**`` or
            ``{name:path}`` is not last; or a ``:verb`` is empty or follows
            no segment.
    """
    if not path.startswith("/"):
        raise ValueError(f"route path {path!r} must start with '/'")
    if path == "/":
        return PathTemplate((), (), "")
    if path.endswith("/"):
        raise ValueError(f"route path {path!r} must not end with '/'")

    # 1. A ":" after the variable of the last segment, or in its text, starts the verb.
    parts = _SEPARATOR.split(path[1:])
    verb = ""
    _, colon, tail = parts[-1][parts[-1].rfind("}") + 1 :].rpartition(":")
    if colon:
        verb = tail
        parts[-1] = parts[-1][: -len(verb) - 1]
        if not verb or "{" in verb or not parts[-1]:
            raise ValueError(f"route path {path!r} must end its last segment with ':' and a verb, or have no ':' there")

    # 2. Each part is one segment, or a variable of the segments its pattern names.
    segments: list[tuple[SegmentKind, str]] = []
    variables: list[PathVariable] = []
    for part in parts:
        match = _VARIABLE.fullmatch(part)
        if match is None:
            if not part or "{" in part or "}" in part:
                raise ValueError(
                    f"route path {path!r} has a segment that is not text, '*', '**' or one {{variable}}: {part!r}"
                )
            segments.append(_segment(part))
            continue
        name, rest, pattern = match.groups()
        if any(variable.name == name for variable in variables):
            raise ValueError(f"route path {path!r} takes {{{name}}} more than once")
        start = len(segments)
        if rest:
            segments.append((SegmentKind.REST, ""))
        elif pattern is None:
            segments.append((SegmentKind.ONE, ""))
        else:
            if "" in pattern.split("/"):
                raise ValueError(f"route path {path!r} gives {{{name}}} a pattern with an empty segment")
            segments.extend(_segment(text) for text in pattern.split("/"))
        open_ended = segments[-1][0] in (SegmentKind.REST, SegmentKind.ANY)
        variables.append(PathVariable(name, start, None if open_ended else len(segments), pattern is not None))

    # 3. What takes the rest of the path is last.
    for kind, _ in segments[:-1]:
        if kind in (SegmentKind.REST, SegmentKind.ANY):
            raise ValueError(f"route path {path!r} may take '**' or {{name:path}} only as its last segment")
    return PathTemplate(tuple(segments), tuple(variables), unquote(verb))


def _segment(text: str) -> tuple[SegmentKind, str]:
    """Return what the segment ``text`` of a path template matches: one segment for ``*``, the rest for ``**``, else its text."""
    if text == "*":
        return SegmentKind.ONE, ""
    if text == "**":
        return SegmentKind.ANY, ""
    return SegmentKind.LITERAL, unquote(text)


def _methods(value: Iterable[str]) -> frozenset[str]:
    """Return the HTTP method names of ``value``, upper-case, checking each is an HTTP token."""
    if isinstance(value, str):
        raise TypeError(f"HTTP methods are a collection of names, such as ['GET'], not the string {value!r}")

    methods = frozenset(method.upper() for method in value)
    if not methods:
        raise ValueError("a route needs at least one HTTP method")
    if invalid := sorted(method for method in methods if not _TOKEN.fullmatch(method)):
        raise ValueError(f"{invalid} are not HTTP method names")
    if ANY_METHOD in methods and len(methods) > 1:
        raise ValueError("'*' takes every HTTP method, so a route names it alone")
    return methods


def _status_code(_: object, __: object, value: int) -> None:
    if not 200 <= value <= 599:
        raise ValueError(f"the status of a response that returns the value must be from 200 to 599, not {value}")


def _path(_: object, __: object, value: str) -> None:
    path_template(value)


def _body(_: object, __: object, value: str | None) -> None:
    if value is not None and value != "*" and not _FIELD.fullmatch(value):
        raise ValueError(f"body must be '*', a field name or None, not {value!r}")


def _response_body(_: object, __: object, value: str | None) -> None:
    if value is not None and not _FIELD.fullmatch(value):
        raise ValueError(f"response_body must be a field name or None, not {value!r}")


# The status of an additional response: a code, a range such as 4XX, or the default of every other status.
_RESPONSE_STATUS = re.compile(r"[1-5][0-9][0-9]|[1-5]XX|default")


def _responses(value: Mapping[int | str, Mapping[str, Any]] | None) -> Mapping[str, Mapping[str, Any]] | None:
    """Return ``value`` by the keys an OpenAPI responses object takes, such as ``404``, ``4XX`` and ``default``."""
    if value is None:
        return None

    responses = {}
    for status, response in value.items():
        key = str(status).upper() if str(status).lower() != "default" else "default"
        if not _RESPONSE_STATUS.fullmatch(key):
            raise ValueError(
                f"a response is for a status from 100 to 599, a range such as 4XX, or default, not {status!r}"
            )
        if not isinstance(response, Mapping):
            raise TypeError(f"the response of {status!r} must be a mapping, as an OpenAPI response object is")
        responses[key] = response
    return responses


@attrs.define(frozen=True, kw_only=True)
class HttpRoute:
    """The HTTP route of a method, and how documentation describes it.

    Attributes:
        path: The path template, in the syntax of ``google.api.http``:
            segments of text; ``*`` for any one segment; ``{name}`` for one
            segment that the parameter ``name`` takes; ``{name=shelves/*}``
            for the segments of its pattern, which ``name`` takes joined by
            ``/``, one encoded within a segment staying as sent; as the last
            segment, ``**`` or ``{name=**}`` for the rest of the path, empty
            or not, and ``{name:path}`` for a rest of one segment or more;
            and after the last segment, ``:verb``, as in
            ``/tasks/{id}:cancel``. For a method whose one parameter is a
            protobuf message, ``{name}`` is a field of the message and
            ``{name.inner}`` a field of a field.
        methods: The HTTP methods, upper-case, such as ``GET``, or ``*``
            alone for every method.
        status_code: The status of a response that returns the value, from
            200 to 599; a server-streaming method answers 200.
        body: For a method whose one parameter is a protobuf message, what
            of it the body holds, as in ``google.api.http``: ``*``, the
            default, for the whole message; a field name for that field,
            the fields outside it and the path coming from the query; or
            ``None`` for no body, every field outside the path coming from
            the query. Any other method takes ``*`` alone.
        response_body: For a method that returns a protobuf message, the
            field of it the response holds, or each event of a stream;
            ``None``, the default, for the whole message.
        summary: A short summary of the operation; ``None`` takes the first
            line of the method's docstring.
        description: What the operation does; ``None`` takes the rest of the
            method's docstring.
        tags: Groups the operation is listed under; empty for the interface
            of its service.
        deprecated: Whether the operation is deprecated, as a method marked
            with ``warnings.deprecated`` also is.
        operation_id: The unique name of the operation; ``None`` for
            ``{interface}.{method}``.
        include_in_schema: Whether documentation lists the operation. A
            route left out is still served.
        responses: Further responses the operation may answer with, by
            status, such as ``404``, ``4XX`` or ``default``, each an OpenAPI
            response object whose ``model``, a type, gives the schema of its
            JSON; one of 422, 4XX or default replaces the automatic 422 of
            invalid input.
        openapi_extra: Members merged into the OpenAPI operation object of
            the route, over those made for it.
    """

    path: str = attrs.field(validator=_path)
    methods: frozenset[str] = attrs.field(converter=_methods)
    status_code: int = attrs.field(default=200, validator=_status_code)
    body: str | None = attrs.field(default="*", validator=_body)
    response_body: str | None = attrs.field(default=None, validator=_response_body)
    summary: str | None = None
    description: str | None = None
    tags: tuple[str, ...] = attrs.field(default=(), converter=tuple)
    deprecated: bool = False
    operation_id: str | None = None
    include_in_schema: bool = True
    responses: Mapping[str, Mapping[str, Any]] | None = attrs.field(default=None, converter=_responses)
    openapi_extra: Mapping[str, Any] | None = None

    @property
    def variables(self) -> tuple[str, ...]:
        """The names of the parameters the path template takes, in order."""
        return tuple(variable.name for variable in path_template(self.path).variables)


def route(
    path: str,
    *,
    methods: Iterable[str] | None = None,
    status_code: int = 200,
    body: str | None = "*",
    response_body: str | None = None,
    summary: str | None = None,
    description: str | None = None,
    tags: Sequence[str] = (),
    deprecated: bool = False,
    operation_id: str | None = None,
    include_in_schema: bool = True,
    responses: Mapping[int | str, Mapping[str, Any]] | None = None,
    openapi_extra: Mapping[str, Any] | None = None,
) -> Callable[[T], T]:
    """Route plain HTTP requests on ``path`` to a contract method, or on a contract class, prefix its routes.

    On a method, ``methods`` names the HTTP methods it takes, and
    ``status_code`` the status of its responses; the method is then reached
    on this route alone, not on ``/{interface}/{method}``. A parameter named
    in the path template takes that segment; `dubbo.Path`, `dubbo.Query`,
    `dubbo.Header`, `dubbo.Cookie`, `dubbo.Body` and `dubbo.Form` in an
    ``Annotated`` type tell where another comes from, else a scalar, such as ``int``, ``str`` or an enum, comes from the
    query and any other type from the JSON body::

        @dubbo.service("com.example.UserService")
        @dubbo.route("/users")
        class UserService(typing.Protocol):
            @dubbo.get("/{id}")
            async def get_user(self, id: int, verbose: bool = False) -> User: ...

            @dubbo.route("/{id}", methods=["PUT", "PATCH"])
            async def update(self, id: int, user: User) -> User: ...

    A method whose one parameter is a protobuf message, as generated
    from a proto file, takes the fields of the message from the path, the
    query and the body as ``body`` tells, in the manner of
    ``google.api.http``; ``response_body`` picks one field of a returned
    message. The other arguments describe the operation in documentation,
    as `HttpRoute` tells.

    A path template takes the syntax of ``google.api.http``, as `HttpRoute`
    tells: ``/tasks/{id}:cancel`` routes ``POST /tasks/7:cancel`` with
    ``id`` 7, the verb being what follows the last ``:`` of the last
    segment, and ``{name=shelves/*}`` takes ``shelves/1`` whole. A route
    with a verb is matched before one without, text before ``*`` and
    ``{name}``, and those before what takes the rest of the path.

    A server-streaming method takes routes too, and answers on them with
    server-sent events, ``text/event-stream``: one event for each message
    it sends, whose ``data`` is the JSON of the message, and when it fails
    after the first, an event named ``error`` whose ``data`` is a JSON
    object of the HTTP ``status`` and the ``detail`` a unary method would
    answer with::

        @dubbo.get("/users/{id}/events")
        def watch(self, id: int) -> dubbo.ServerStream[Event]: ...

    Attachments it sets before its first message are fields of the
    response; later ones are not sent. A client-streaming or bidirectional
    method takes no route.

    A method may take several routes, one decorator each, listed from the
    top. On a class, ``path`` prefixes the route of each method, and a
    unary method without one is reached on ``{path}/{method}``. A class
    takes one route.

    Raises:
        ValueError: The path template is invalid, ``methods`` is empty,
            names no HTTP method or names another beside ``*``,
            ``status_code`` is not from 200 to 599,
            ``body`` or ``response_body`` names no field, or a response is
            for no status.
        TypeError: ``methods`` is a string, is missing on a method, or is
            given on a class with another argument than ``path``; or the
            class already has a route.
    """
    # The template is checked at decoration, so a wrong one fails where it is written.
    path_template(path)
    # Whether any argument shapes or describes an operation, which a class route cannot take.
    documented = (
        body != "*"
        or response_body is not None
        or summary is not None
        or description is not None
        or bool(tags)
        or deprecated
        or operation_id is not None
        or not include_in_schema
        or responses is not None
        or openapi_extra is not None
    )
    # The route of a method; a class route, without methods, is a bare path prefix.
    taken = None
    if methods is not None:
        taken = HttpRoute(
            path=path,
            methods=methods,
            status_code=status_code,
            body=body,
            response_body=response_body,
            summary=summary,
            description=description,
            tags=tuple(tags),
            deprecated=deprecated,
            operation_id=operation_id,
            include_in_schema=include_in_schema,
            responses=responses,
            openapi_extra=openapi_extra,
        )

    def decorate(target: T) -> T:
        if isinstance(target, type):
            # vars() leaves out a prefix inherited from a base class, which the class may replace.
            if HTTP_ATTRIBUTE in vars(target):
                raise TypeError(f"{target.__qualname__!r} already has a route")
            if taken is not None or status_code != 200 or documented:
                raise TypeError("a route on a class only prefixes the paths; give the rest on each method")
            setattr(target, HTTP_ATTRIBUTE, path)
        else:
            if taken is None:
                raise TypeError("a route on a method needs its HTTP methods, as in methods=['GET']")
            # Decorators apply from the bottom, so each goes before those applied already.
            setattr(target, HTTP_ATTRIBUTE, (taken, *getattr(target, HTTP_ATTRIBUTE, ())))
        return target

    return decorate


class _Options(TypedDict, total=False):
    """The arguments of `route` other than the path and methods, as `get`, `post`, `put`, `patch` and `delete` take them."""

    status_code: int
    body: str | None
    response_body: str | None
    summary: str | None
    description: str | None
    tags: Sequence[str]
    deprecated: bool
    operation_id: str | None
    include_in_schema: bool
    responses: Mapping[int | str, Mapping[str, Any]] | None
    openapi_extra: Mapping[str, Any] | None


def get(path: str, **options: Unpack[_Options]) -> Callable[[T], T]:
    """Route ``GET`` requests on ``path`` to a contract method, as `route` does."""
    return route(path, methods=("GET",), **options)


def post(path: str, **options: Unpack[_Options]) -> Callable[[T], T]:
    """Route ``POST`` requests on ``path`` to a contract method, as `route` does."""
    return route(path, methods=("POST",), **options)


def put(path: str, **options: Unpack[_Options]) -> Callable[[T], T]:
    """Route ``PUT`` requests on ``path`` to a contract method, as `route` does."""
    return route(path, methods=("PUT",), **options)


def patch(path: str, **options: Unpack[_Options]) -> Callable[[T], T]:
    """Route ``PATCH`` requests on ``path`` to a contract method, as `route` does."""
    return route(path, methods=("PATCH",), **options)


def delete(path: str, **options: Unpack[_Options]) -> Callable[[T], T]:
    """Route ``DELETE`` requests on ``path`` to a contract method, as `route` does."""
    return route(path, methods=("DELETE",), **options)
