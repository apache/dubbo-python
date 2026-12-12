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

"""Expiring local snapshots of discovery results."""

import hashlib
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import anyio
import attrs

from dubbo.constants import CHECK_KEY, FILE_CACHE_KEY, FILE_CACHE_TTL_KEY, FILE_KEY
from dubbo.url import URL

from .converters import boolean, positive_milliseconds
from .json import dump_json

__all__ = ["Snapshot"]

_logger = logging.getLogger(__name__)


@attrs.define(frozen=True)
class Snapshot:
    """One value in a local SQLite file, isolated by center, operation and lookup arguments."""

    path: Path
    key: str
    ttl: float

    @classmethod
    def for_center(cls, center: URL, operation: str, *args: object) -> "Snapshot | None":
        """Return the snapshot of a lookup, or None when caching is off."""
        file = center.parameters.get(FILE_KEY)
        if not center.get_parameter(FILE_CACHE_KEY, boolean, bool(file)):
            return None
        path = Path(file).expanduser() if file else Path.home() / ".cache" / "dubbo" / "discovery.db"
        ttl = center.get_parameter(FILE_CACHE_TTL_KEY, positive_milliseconds, 30.0)
        # Include the center's credentials in the digest only, never in the stored key.
        excluded = {FILE_KEY, FILE_CACHE_KEY, FILE_CACHE_TTL_KEY, CHECK_KEY}
        identity = center.replace(parameters={k: v for k, v in center.parameters.items() if k not in excluded})
        key = dump_json([identity.render_as_string(hide_secrets=False), operation, *args])
        return cls(path, hashlib.sha256(key.encode()).hexdigest(), ttl)

    async def read(self) -> tuple[str, float] | None:
        """Return the snapshot and its remaining lifetime in seconds, if still fresh."""
        return await anyio.to_thread.run_sync(self._read)

    async def write(self, value: str | None) -> None:
        """Replace this lookup's previous result, removing it when there is no cacheable result."""
        await anyio.to_thread.run_sync(self._write, value)

    def _read(self) -> tuple[str, float] | None:
        try:
            if not self.path.is_file():
                return None
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db:
                row = db.execute("SELECT value, saved, expires FROM dubbo_snapshot WHERE key=?", (self.key,)).fetchone()
            if row is not None:
                value, saved, expires = row
                now = time.time()
                remaining = min(expires, saved + self.ttl) - now
                if saved <= now and remaining > 0 and isinstance(value, str):
                    return value, remaining
        except (OSError, sqlite3.Error, TypeError, ValueError):
            _logger.warning("Cannot read discovery cache %s, ignoring it", self.path)
        return None

    def _write(self, value: str | None) -> None:
        try:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.path.touch(mode=0o600, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS dubbo_snapshot "
                    "(key TEXT PRIMARY KEY, value TEXT, saved REAL, expires REAL)"
                )
                now = time.time()
                db.execute("DELETE FROM dubbo_snapshot WHERE key=? OR expires<=?", (self.key, now))
                if value is not None:
                    db.execute("INSERT INTO dubbo_snapshot VALUES(?, ?, ?, ?)", (self.key, value, now, now + self.ttl))
        except (OSError, sqlite3.Error):
            _logger.warning("Cannot write discovery cache %s, continuing without it", self.path)
