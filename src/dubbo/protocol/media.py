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

"""Triple media names and capabilities published with a provider."""

import re
from collections.abc import Mapping

from dubbo.constants import TRI_CONTENT_TYPES_KEY, TRI_HTTP1_PORT_KEY, TRI_SERIALIZATIONS_KEY
from dubbo.exceptions import RpcError

PROTO = "application/grpc+proto"
JSON = "application/grpc+json"
HTTP_PROTO = "application/proto"
HTTP_JSON = "application/json"
WRAPPER = "application/triple+wrapper"
HESSIAN2 = "application/triple+hessian2"
CUSTOM = "application/vnd.triple."
WRAPPERS = (WRAPPER, HESSIAN2)
_TYPES = (PROTO, JSON, HTTP_PROTO, HTTP_JSON, *WRAPPERS)
_VENDOR = re.compile(r"application/vnd\.triple\.[a-z][a-z0-9-]{0,47}")
_CHARSET = re.compile(r'charset[ \t]*=[ \t]*(?:utf-?8|"utf-?8")')
_INNER = re.compile(r'serialization[ \t]*=[ \t]*(?:hessian[24]|"hessian[24]")')
_KEYS = (TRI_CONTENT_TYPES_KEY, TRI_CONTENT_TYPES_KEY + ".h1", TRI_CONTENT_TYPES_KEY + ".h2", TRI_SERIALIZATIONS_KEY)
_SUFFIXES = tuple("." + k for k in _KEYS)


class IncompatibleMedia(RpcError):
    """No compatible format. Do not retry with a different encoding."""


def parse_media(value: str) -> str | None:
    """Return the canonical type or None for an unsupported media name or parameter."""
    if value in _TYPES:
        return value
    if not value.isascii():
        return None
    name, sep, option = value.lower().partition(";")
    name = name.strip(" \t")
    if sep:
        parameter = _INNER if name == WRAPPER else _CHARSET
        if name not in (JSON, HTTP_JSON, WRAPPER) or not parameter.fullmatch(option.strip(" \t")):
            return None
    if name == "application/grpc":
        return PROTO
    if name in _TYPES or _VENDOR.fullmatch(name):
        return name
    return None


def media_type(value: str) -> str:
    """Normalize a configured Content-Type or raise ValueError."""
    result = parse_media(value) if isinstance(value, str) else None
    if result is None:
        raise ValueError("unsupported Triple content type")
    return result


def media_types(values: tuple[str, ...]) -> tuple[str, ...]:
    """Normalize one nonempty restriction on provider formats."""
    if not values or isinstance(values, str):
        raise ValueError("content_types must be a nonempty collection")
    return tuple(sorted({media_type(value) for value in values}))


def media_header(name: str) -> bytes:
    """Return the field value, including the Wrapper's object serialization."""
    return (name + "; serialization=hessian2" if name == WRAPPER else name).encode("ascii")


def is_http(name: str) -> bool:
    """Whether this type travels in a plain unary HTTP body."""
    return name in (HTTP_PROTO, HTTP_JSON) or name.startswith(CUSTOM)


def accepts(value: str, expected: str) -> bool:
    """Honor the most specific range in Accept, including a zero quality exclusion."""
    rank, allowed = -1, False
    for item in value.lower().split(","):
        name, *params = (part.strip() for part in item.split(";"))
        priority = {expected: 2, "application/*": 1, "*/*": 0}.get(name, -1)
        if priority <= rank:
            continue
        rank = priority
        q = next((p.partition("=")[2] for p in params if p.partition("=")[0].strip() == "q"), "1")
        try:
            allowed = 0 < float(q) <= 1
        except ValueError:
            allowed = False
    return allowed


def is_capability(key: str) -> bool:
    """Whether a service or method publishes this key as a Triple capability."""
    return key in _KEYS or key == TRI_HTTP1_PORT_KEY or key.endswith(_SUFFIXES)


def advertise(methods: Mapping[str, set[str]]) -> dict[str, str]:
    """Publish the union and only the methods with narrower media sets."""
    result: dict[str, str] = {}

    def publish(prefix: str, names: set[str]) -> None:
        key = prefix + TRI_CONTENT_TYPES_KEY
        result[key] = result[key + ".h2"] = ",".join(sorted(names))
        http = sorted(name for name in names if is_http(name))
        if http:
            result[key + ".h1"] = ",".join(http)
        if any(name in names for name in WRAPPERS):
            result[prefix + TRI_SERIALIZATIONS_KEY] = "hessian2"

    if methods:
        union = set.union(*methods.values())
        publish("", union)
        for method, types in methods.items():
            if types != union:
                publish(method + ".", types)
    return result


def http1_port(port: str) -> int:
    """Validate a decimal HTTP/1.1 endpoint port without accepting a host or path."""
    if not re.fullmatch("[1-9][0-9]{0,4}", port) or int(port) > 65535:
        raise ValueError("invalid Triple HTTP/1.1 port")
    return int(port)


def supports(params: Mapping[str, str], method: str, expected: str, h1: bool, *, direct: bool = False) -> bool:
    """Intersect service, HTTP version and the first matching spelling of the method."""
    if h1 and not is_http(expected):
        return False
    if h1 and TRI_HTTP1_PORT_KEY in params:
        try:
            http1_port(params[TRI_HTTP1_PORT_KEY])
        except ValueError:
            return False
    declared = False

    def includes(values: str) -> bool:
        if expected in WRAPPERS:
            return any(value.strip().lower() == expected for value in values.split(","))
        return any(parse_media(value) == expected for value in values.split(","))

    def hessian(values: str) -> bool:
        return any(v.strip().lower() in ("hessian2", "hessian4") for v in values.split(","))

    for prefix in ("", method + ".", method[:1].swapcase() + method[1:] + "."):
        key = prefix + TRI_CONTENT_TYPES_KEY
        all_types = params.get(key)
        selected = params.get(key + (".h1" if h1 else ".h2"))
        other = params.get(key + (".h2" if h1 else ".h1"))
        inner = params.get(prefix + TRI_SERIALIZATIONS_KEY)
        if all_types is not None or selected is not None or other is not None:
            declared = True
            if all_types is not None and not includes(all_types):
                return False
            if selected is None:
                if h1 or other is not None:
                    return False
            elif not includes(selected):
                return False
        elif inner is None:
            continue
        if expected in WRAPPERS and inner is not None and not hessian(inner):
            return False
        if prefix:
            break
    if not declared:
        return direct or (not h1 and expected == PROTO)
    return expected not in WRAPPERS or hessian(params.get(TRI_SERIALIZATIONS_KEY, ""))
