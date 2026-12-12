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

"""The attachments of a Triple call, which travel as header fields."""

import binascii
import logging
import re
from collections.abc import Mapping

from multidict import MultiDict

from dubbo.transport.http.headers import HttpHeader, field_text
from dubbo.utils.json import dump_json, load_json

from .headers import TripleHeader, decode_binary, encode_binary, percent_decode, percent_encode
from .streams import Headers

__all__ = ["attachment_headers", "split_headers"]

_logger = logging.getLogger(__name__)

# Fields the call itself uses, and those HTTP/2 and HTTP/3 forbid (RFC 9113 section 8.2.2); every other field is
# an attachment.
_RESERVED = frozenset(
    {*HttpHeader, *TripleHeader, b"connection", b"keep-alive", b"proxy-connection", b"transfer-encoding", b"upgrade"}
)
_RESERVED_PREFIXES = (b":", b"grpc-")
_ATTACHMENT_KEY = re.compile(r"[0-9a-z_.-]+")
_BINARY_SUFFIX = "-bin"
# The keys of attachments already warned about, and how many are remembered.
_skipped: set[str] = set()
_MAX_SKIPPED = 1024


def split_headers(headers: Headers) -> tuple[dict[bytes, bytes], MultiDict[str | bytes]]:
    """Split a field section into the fields the call uses and its attachments, keeping every value of a key.

    An attachment whose key ends with ``-bin`` is bytes, decoded from base64,
    with each of comma-joined values taken apart; a value that is not valid
    base64 is dropped. Attachment keys regain the case that
    ``tri-header-convert`` records.
    """
    fields: dict[bytes, bytes] = {}
    attachments: MultiDict[str | bytes] = MultiDict()
    for name, value in headers:
        # Fields of HTTP, gRPC and Triple, which the call itself uses.
        if name in _RESERVED or name.startswith(_RESERVED_PREFIXES):
            if name == HttpHeader.CONTENT_TYPE and name in fields:
                # Content-Type is a singleton. Never choose one of conflicting values.
                fields[name] = b""
            else:
                fields[name] = value
            continue

        key = name.decode("latin-1")
        if not key.endswith(_BINARY_SUFFIX):
            attachments.add(key, field_text(value))
            continue

        # A proxy may join repeated -bin fields with commas, which base64 never holds.
        for part in value.split(b","):
            encoded = part.strip()
            try:
                attachments.add(key, decode_binary(encoded))
            except binascii.Error:
                continue

    converted = fields.get(TripleHeader.HEADER_CONVERT)
    if converted is not None:
        _restore_case(attachments, converted)

    return fields, attachments


def attachment_headers(attachments: Mapping[str, str | bytes]) -> list[tuple[bytes, bytes]]:
    """Return the fields that carry ``attachments``, recording upper-case keys in ``tri-header-convert``.

    Each value of a key is a field of its own. A key ending with ``-bin``
    takes bytes, sent as base64 without padding; every other key takes
    printable ASCII text. An attachment that cannot be a field is left out,
    with a warning the first time its key is: a key that is no field name or
    differs from another only in case, or a value that does not suit its key.

    Raises:
        ValueError: A key is reserved.
    """
    headers: list[tuple[bytes, bytes]] = []
    # Each key that had upper-case letters, by its lower-case field name.
    converted: dict[str, str] = {}
    for key, value in attachments.items():
        name = key.lower()
        encoded = name.encode("ascii", "replace")
        # A field the call itself uses.
        if encoded in _RESERVED or encoded.startswith(_RESERVED_PREFIXES):
            raise ValueError(f"attachment key {key!r} is reserved")

        # What no field can carry is left out.
        if not _ATTACHMENT_KEY.fullmatch(name):
            _skip(key, "its key is not a field name")
            continue
        if name.endswith(_BINARY_SUFFIX):
            if not isinstance(value, bytes):
                _skip(key, f"a key ending with {_BINARY_SUFFIX!r} takes bytes")
                continue
            data = encode_binary(value)
        elif isinstance(value, str) and value.isascii() and value.isprintable() and value == value.strip(" "):
            data = value.encode("ascii")
        else:
            _skip(key, "its value is not printable ASCII text without a space at either end")
            continue
        # Two keys that differ in case only would arrive as one field.
        if name != key:
            if name in attachments or converted.get(name, key) != key:
                _skip(key, "another key differs from it only in case")
                continue
            converted[name] = key

        headers.append((encoded, data))

    if converted:
        headers.append((TripleHeader.HEADER_CONVERT, percent_encode(dump_json(converted))))

    return headers


def _skip(key: str, reason: str) -> None:
    # Warns once for each key, of a bounded number of keys.
    if key not in _skipped and len(_skipped) < _MAX_SKIPPED:
        _skipped.add(key)
        _logger.warning("Cannot send the attachment %r as a header, %s; leaving it out", key, reason)


def _restore_case(attachments: MultiDict[str | bytes], converted: bytes) -> None:
    try:
        keys = load_json(percent_decode(converted))
    except ValueError:
        return

    if isinstance(keys, dict):
        for name, key in keys.items():
            # It restores the case of a key alone, so that it cannot rename one into another.
            if isinstance(key, str) and key.lower() == name and name in attachments:
                attachments.extend((key, value) for value in attachments.popall(name))
