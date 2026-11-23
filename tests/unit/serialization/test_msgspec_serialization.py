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

import dataclasses
from typing import Any, NamedTuple, TypedDict

import attrs
import msgspec
import pydantic
import pytest

from dubbo.serialization.json import JsonSerialization
from dubbo.serialization.msgpack import MsgpackSerialization
from dubbo.url import URL

# The formats msgspec writes, each with the function that writes the plain Python data a peer of another language
# sends for a value.
_FORMATS = {
    "json": (JsonSerialization, msgspec.json.encode),
    "msgpack": (MsgpackSerialization, msgspec.msgpack.encode),
}


@dataclasses.dataclass
class Item:
    sku: str
    count: int = 1
    tags: list[str] = dataclasses.field(default_factory=list)
    note: str | None = None


@dataclasses.dataclass(slots=True)
class Slotted:
    sku: str
    count: int = 1


@dataclasses.dataclass(frozen=True)
class Point:
    x: int
    y: int = 0


@attrs.define
class Part:
    sku: str
    count: int = 1
    tags: list[str] = attrs.field(factory=list)


class Gadget(pydantic.BaseModel):
    sku: str
    count: int = 1


@attrs.define
class Crate:
    items: list[Item]
    owner: Point | None = None


class Order(pydantic.BaseModel):
    items: list[Item]
    total: int = 0


class Label(msgspec.Struct):
    text: str
    size: int = 12


@dataclasses.dataclass
class Basket:
    items: list[Item]
    by_sku: dict[str, Item] = dataclasses.field(default_factory=dict)
    pair: tuple[Item, int] | None = None
    best: Item | None = None


class Coordinates(NamedTuple):
    origin: Point
    label: str = ""


class Shipment(TypedDict, total=False):
    item: Item
    count: int


@dataclasses.dataclass
class Envelope:
    shipment: Shipment
    path: Coordinates
    label: Label | None = None


def _codec(serialization: type, *types: Any):
    return serialization(URL(protocol="tri")).codec(types)


# A type, a value of it, the plain Python data a peer sends with the defaults left out, and the value that data means.
_CASES: dict[str, tuple[Any, Any, Any, Any]] = {
    "dataclass": (Item, Item("a", 2, ["x"], "n"), {"sku": "a"}, Item("a")),
    "slots-dataclass": (Slotted, Slotted("a", 2), {"sku": "a"}, Slotted("a")),
    "frozen-dataclass": (Point, Point(1, 2), {"x": 1}, Point(1)),
    "attrs-class": (Part, Part("a", 2, ["x"]), {"sku": "a"}, Part("a")),
    "pydantic-model": (Gadget, Gadget(sku="a", count=2), {"sku": "a"}, Gadget(sku="a")),
    "msgspec-struct": (Label, Label("a", 3), {"text": "a"}, Label("a")),
    "list-of-dataclasses": (
        list[Item],
        [Item("a", 2), Item("b")],
        [{"sku": "a", "count": 2}, {"sku": "b"}],
        [Item("a", 2), Item("b")],
    ),
    "dict-of-lists-of-dataclasses": (
        dict[str, list[Item]],
        {"k": [Item("a", 2)], "none": []},
        {"k": [{"sku": "a"}], "none": []},
        {"k": [Item("a")], "none": []},
    ),
    "frozenset-of-frozen-dataclasses": (
        frozenset[Point],
        frozenset({Point(1, 2)}),
        [{"x": 1}, {"x": 2, "y": 3}],
        frozenset({Point(1), Point(2, 3)}),
    ),
    "optional-dataclass": (Item | None, Item("a", 2), {"sku": "a"}, Item("a")),
    "optional-dataclass-as-none": (Item | None, None, None, None),
    # A union holds one member of each shape: msgspec tells an object from an array.
    "union-of-dataclass-and-named-tuple": (
        Item | Coordinates,
        Coordinates(Point(1, 2), "o"),
        [{"x": 1}],
        Coordinates(Point(1)),
    ),
    "union-of-dataclass-and-named-tuple-as-dataclass": (Item | Coordinates, Item("a", 2), {"sku": "a"}, Item("a")),
    "union-of-list-and-dict-of-dataclasses": (
        list[Item] | dict[str, Item],
        {"k": Item("a", 2)},
        {"k": {"sku": "a"}},
        {"k": Item("a")},
    ),
    "tuple-of-dataclass-and-int": (tuple[Item, int], (Item("a", 2), 5), [{"sku": "a"}, 5], (Item("a"), 5)),
    "dataclass-holding-containers-of-dataclasses": (
        Basket,
        Basket([Item("a", 2)], {"k": Item("b")}, (Item("c"), 1), Item("d", 4)),
        {"items": [{"sku": "a"}], "by_sku": {"k": {"sku": "b"}}, "pair": [{"sku": "c"}, 1], "best": {"sku": "d"}},
        Basket([Item("a")], {"k": Item("b")}, (Item("c"), 1), Item("d")),
    ),
    "typed-dict-and-named-tuple-of-dataclasses": (
        Envelope,
        Envelope({"item": Item("a", 2), "count": 1}, Coordinates(Point(1, 2), "o"), Label("l", 4)),
        {"shipment": {"item": {"sku": "a"}}, "path": [{"x": 1}], "label": {"text": "l"}},
        Envelope({"item": Item("a")}, Coordinates(Point(1)), Label("l")),
    ),
    "dataclasses-within-an-attrs-class": (
        Crate,
        Crate([Item("a", 2)], Point(1, 2)),
        {"items": [{"sku": "a"}], "owner": {"x": 1}},
        Crate([Item("a")], Point(1)),
    ),
    "dataclasses-within-a-pydantic-model": (
        Order,
        Order(items=[Item("a", 2)], total=3),
        {"items": [{"sku": "a"}]},
        Order(items=[Item("a")]),
    ),
    "dataclasses-within-a-list-of-dataclasses": (
        list[Basket],
        [Basket([Item("a", 2)])],
        [{"items": [{"sku": "a"}]}],
        [Basket([Item("a")])],
    ),
}


@pytest.mark.parametrize("fmt", _FORMATS)
@pytest.mark.parametrize(("annotation", "value", "wire", "meant"), _CASES.values(), ids=_CASES.keys())
def test_a_value_decodes_as_it_was_encoded(fmt: str, annotation: Any, value: Any, wire: Any, meant: Any) -> None:
    codec = _codec(_FORMATS[fmt][0], annotation)

    assert codec.decode(codec.encode((value,))) == (value,)


@pytest.mark.parametrize("fmt", _FORMATS)
@pytest.mark.parametrize(("annotation", "value", "wire", "meant"), _CASES.values(), ids=_CASES.keys())
def test_a_value_decoded_without_its_defaults_encodes_with_every_field(
    fmt: str, annotation: Any, value: Any, wire: Any, meant: Any
) -> None:
    serialization, write = _FORMATS[fmt]
    codec = _codec(serialization, annotation)

    decoded = codec.decode(write(wire))

    assert decoded == (meant,)
    # A field the peer left out is written, as it is for the value built here.
    assert codec.encode(decoded) == codec.encode((meant,))
