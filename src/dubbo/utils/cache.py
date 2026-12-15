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

"""Local snapshots of discovery results, kept until replaced."""

import hashlib
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Self

import anyio
import attrs

from dubbo.constants import CHECK_KEY, FILE_CACHE_KEY, FILE_KEY
from dubbo.url import URL

from .converters import boolean
from .json import dump_json

__all__ = ["Snapshot"]

_logger = logging.getLogger(__name__)

# Snapshots a file keeps, those saved last.
_MAX_ENTRIES = 1000


@attrs.define(frozen=True)
class Snapshot:
    """One value in a local SQLite file, isolated by center, operation and lookup arguments.

    Attributes:
        path: The file, created private to the user with its directory.
        key: What tells the value from the others in the file.
    """

    path: Path
    key: str

    @classmethod
    def from_center(cls, center: URL, operation: str, *args: object) -> Self | None:
        """Return the snapshot of a lookup in ``center``, or None when its caching is off.

        The ``file`` of ``center`` names the file,
        ``~/.cache/dubbo/discovery.db`` when ``file-cache`` enables one
        without naming it.
        """
        file = center.parameters.get(FILE_KEY)
        if not center.get_parameter(FILE_CACHE_KEY, boolean, bool(file)):
            return None
        path = Path(file).expanduser() if file else Path.home() / ".cache" / "dubbo" / "discovery.db"
        # Include the center's credentials in the digest only, never in the stored key.
        excluded = {FILE_KEY, FILE_CACHE_KEY, CHECK_KEY}
        identity = center.replace(parameters={k: v for k, v in center.parameters.items() if k not in excluded})
        key = dump_json([identity.render_as_string(hide_secrets=False), operation, *args])
        return cls(path, hashlib.sha256(key.encode()).hexdigest())

    async def read(self) -> str | None:
        """Return the snapshot, or None when there is none to read."""
        return await anyio.to_thread.run_sync(self._read)

    async def write(self, value: str | None) -> None:
        """Replace this lookup's previous result, removing it when there is no cacheable result."""
        await anyio.to_thread.run_sync(self._write, value)

    def _read(self) -> str | None:
        try:
            if not self.path.is_file():
                return None
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db:
                # Older releases store expiring rows in dubbo_snapshot. Never reinterpret those as permanent.
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dubbo_snapshot_v2'"
                ).fetchone():
                    return None
                row = db.execute("SELECT value FROM dubbo_snapshot_v2 WHERE key=?", (self.key,)).fetchone()
            if row is not None and isinstance(row[0], str):
                return row[0]
        except (OSError, sqlite3.Error, TypeError, ValueError):
            _logger.warning("Cannot read discovery cache %s, ignoring it", self.path)
        return None

    def _write(self, value: str | None) -> None:
        try:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.path.touch(mode=0o600, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS dubbo_snapshot_v2 (key TEXT PRIMARY KEY, value TEXT, saved REAL)"
                )
                db.execute("DELETE FROM dubbo_snapshot_v2 WHERE key=?", (self.key,))
                if value is not None:
                    db.execute(
                        "INSERT INTO dubbo_snapshot_v2 (key, value, saved) VALUES(?, ?, ?)",
                        (self.key, value, time.time()),
                    )
                    # The snapshots of lookups made no more, such as of a revision an application has left, go
                    # once the file is full.
                    db.execute(
                        "DELETE FROM dubbo_snapshot_v2 WHERE key NOT IN "
                        "(SELECT key FROM dubbo_snapshot_v2 ORDER BY saved DESC LIMIT ?)",
                        (_MAX_ENTRIES,),
                    )
        except (OSError, sqlite3.Error):
            _logger.warning("Cannot write discovery cache %s, continuing without it", self.path)
