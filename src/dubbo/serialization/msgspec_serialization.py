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


"""What the ``json`` and ``msgpack`` serializations share: msgspec, with the classes it does not know converted by the installed models."""

from collections.abc import Callable, Iterator, Sequence
from typing import Any, ClassVar, TypeVar

import msgspec
from msgspec import inspect

from dubbo.url import URL

from .base import Codec, Serialization
from .models import Models

__all__ = ["MsgspecSerialization", "with_own_defaults"]

D = TypeVar("D")

# What msgspec raises for a value of a known type it still cannot write: an integer too large for MessagePack, a
# value that holds itself, a lone surrogate in a string.
_UNWRITABLE = (msgspec.EncodeError, OverflowError, RecursionError, UnicodeEncodeError)


class MsgspecSerialization(Serialization):
    """A format msgspec writes and validates, such as JSON, whose subclass names msgspec's encoder and decoder of it.

    A message of one value is that value, and of any other number of values
    an array of them in order. Decoding validates each value against its
    type, with the constraints of its ``Annotated`` metadata that msgspec
    knows, raising `msgspec.ValidationError`, a `ValueError`.

    Attributes:
        models: The installed models, which convert the classes msgspec does
            not know.
    """

    shared = True
    encoder: ClassVar[Callable[..., Any]]
    decoder: ClassVar[Callable[..., Any]]

    def __init__(self, url: URL) -> None:
        self.models = Models(url)

    def codec(self, types: Sequence[Any]) -> Codec[tuple[Any, ...]]:
        """Return the codec of one value of each of ``types``.

        Raises:
            TypeError: msgspec cannot carry a type, or no installed model, or
                more than one, converts a class within one.
        """
        models = self.models
        models.prepare(types)
        write = self.encoder(enc_hook=models.encode).encode
        single = len(types) == 1
        annotation = types[0] if single else tuple.__class_getitem__(tuple(types))
        read = with_own_defaults(self.decoder(annotation, dec_hook=models.decode).decode, annotation)

        def encode(values: tuple[Any, ...]) -> bytes:
            try:
                return write(values[0] if single else values)
            except _UNWRITABLE as error:
                raise TypeError(f"cannot encode the value: {error}") from error

        def decode(data: bytes) -> tuple[Any, ...]:
            try:
                value = read(data)
            except RecursionError:
                raise ValueError("the data is nested too deeply") from None
            return (value,) if single else value

        return Codec(encode=encode, decode=decode)


def with_own_defaults(read: Callable[[D], Any], annotation: Any) -> Callable[[D], Any]:
    """Return ``read``, with which msgspec decodes ``annotation``, made to complete the dataclasses it returns.

    This works around a defect of msgspec 0.21 to 0.23: it decodes a
    dataclass without writing into the instance the default of an omitted
    field that the class keeps as an attribute, so the field reads as the
    default, yet is left out when msgspec encodes the instance again. The
    returned function sets each such field, at any depth. It is ``read``
    itself when ``annotation`` holds no such dataclass. Remove it once
    msgspec writes these defaults.
    """
    # 1. Every type within the annotation, and those whose values hold a dataclass to complete.
    whole = inspect.type_info(annotation)
    nodes: dict[int, inspect.Type] = {}
    _collect(whole, nodes)
    holding = {key for key, node in nodes.items() if _class_defaults(node)}
    # A type may hold itself, so the set grows until it is stable.
    while grown := {
        key for key, node in nodes.items() if key not in holding and any(id(part) in holding for part in _parts(node))
    }:
        holding |= grown
    if id(whole) not in holding:
        return read

    # 2. The function that completes the values of each, which reaches those of its parts by key.
    complete: dict[int, Callable[[Any], None]] = dict.fromkeys(holding, _nothing)
    for key in holding:
        complete[key] = _completer(nodes[key], complete)
    complete_whole = complete[id(whole)]

    def read_whole(data: D) -> Any:
        value = read(data)
        complete_whole(value)
        return value

    return read_whole


def _nothing(value: Any) -> None:
    """Stand for the function of a type until it is made."""


def _collect(node: inspect.Type, nodes: dict[int, inspect.Type]) -> None:
    if id(node) not in nodes:
        nodes[id(node)] = node
        for part in _parts(node):
            _collect(part, nodes)


def _parts(node: inspect.Type) -> Iterator[inspect.Type]:
    """Yield the types of the values a value of ``node`` holds; those of mapping keys are left out."""
    if isinstance(node, _FIELDED):
        for field in node.fields:
            yield field.type
    elif isinstance(node, inspect.UnionType):
        yield from node.types
    elif isinstance(node, inspect.TupleType):
        yield from node.item_types
    elif isinstance(node, inspect.DictType):
        yield node.value_type
    elif isinstance(node, _ITEMIZED):
        yield node.item_type


def _class_defaults(node: inspect.Type) -> list[tuple[str, Any]]:
    """Return the fields of a dataclass ``node`` whose default is an attribute of its class, each with that default."""
    if not isinstance(node, inspect.DataclassType):
        return []
    return [
        (field.name, field.default)
        for field in node.fields
        if field.default is not msgspec.NODEFAULT and getattr(node.cls, field.name, msgspec.NODEFAULT) is field.default
    ]


def _completer(node: inspect.Type, complete: dict[int, Callable[[Any], None]]) -> Callable[[Any], None]:
    """Return the function that completes a value of ``node``, a type that holds a dataclass to complete."""
    if isinstance(node, _FIELDED):
        defaults = _class_defaults(node)
        fields = [(field.name, id(field.type)) for field in node.fields if id(field.type) in complete]
        keyed = isinstance(node, inspect.TypedDictType)

        def complete_fields(value: Any) -> None:
            if defaults:
                own = vars(value)
                for name, default in defaults:
                    own.setdefault(name, default)
            for name, key in fields:
                # A TypedDict may lack the key.
                part = value.get(name) if keyed else getattr(value, name)
                if part is not None:
                    complete[key](part)

        return complete_fields

    if isinstance(node, inspect.UnionType):
        # msgspec lets a union hold one type of each shape, so the class of a value names its member.
        members = [(_runtime_class(member), id(member)) for member in node.types if id(member) in complete]

        def complete_member(value: Any) -> None:
            for cls, key in members:
                if isinstance(value, cls):
                    complete[key](value)
                    return

        return complete_member

    if isinstance(node, inspect.TupleType):
        positions = [(index, id(item)) for index, item in enumerate(node.item_types) if id(item) in complete]

        def complete_positions(value: Any) -> None:
            for index, key in positions:
                complete[key](value[index])

        return complete_positions

    if isinstance(node, inspect.DictType):
        value_key = id(node.value_type)

        def complete_values(value: Any) -> None:
            complete_one = complete[value_key]
            for item in value.values():
                complete_one(item)

        return complete_values

    assert isinstance(node, _ITEMIZED)
    item_key = id(node.item_type)

    def complete_items(value: Any) -> None:
        complete_one = complete[item_key]
        for item in value:
            complete_one(item)

    return complete_items


def _runtime_class(node: inspect.Type) -> type | tuple[type, ...]:
    """Return what the values msgspec decodes as ``node`` are instances of."""
    if isinstance(node, (inspect.DataclassType, inspect.StructType, inspect.NamedTupleType)):
        return node.cls
    if isinstance(node, (inspect.TypedDictType, inspect.DictType)):
        return dict
    return (list, tuple, set, frozenset)


# The types whose values hold one value for each field, and those that hold items of one type.
_FIELDED = (inspect.DataclassType, inspect.StructType, inspect.TypedDictType, inspect.NamedTupleType)
_ITEMIZED = (inspect.ListType, inspect.SetType, inspect.FrozenSetType, inspect.VarTupleType)
