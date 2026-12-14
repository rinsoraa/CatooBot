"""An external rollback witness shared by the three candidate receipt stores."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol
from uuid import uuid4

KEY = "core:integrated:receipt_witness:v1"
AUTHORITY_KEY = "core:integrated:receipt_witness:v2"
DESKTOP_LIMIT = 2048
CAPABILITY_LIMIT = 2048


class WitnessAuthority(Protocol):
    """Trusted, authenticated and bounded host adapter. Never supplied by plugins."""

    def head(self, installation: str) -> dict | None: ...

    def append(
        self, installation: str, expected: dict, updated: dict, intent: str
    ) -> dict | None: ...


@dataclass(frozen=True)
class LedgerGuard:
    path: Path | None = None
    installation: str = ""
    authority: WitnessAuthority | None = None
    require_authority: bool = False
    # One-install bootstrap proof from the operator. The daemon cannot mint it.
    bootstrap_chain: str | None = None

    def _read(self) -> dict | None:
        try:
            if self.require_authority:
                data = (
                    self.authority.head(self.installation) if self.authority is not None else None
                )
            else:
                data = json.loads(self.path.read_bytes()) if self.path is not None else None
        except Exception:
            return None
        expected = (
            {"epoch", "sequence", "chain"} if self.require_authority else {"epoch", "sequence"}
        )
        if (
            not isinstance(data, dict)
            or set(data) != expected
            or not isinstance(data["epoch"], str)
            or re.fullmatch(r"[0-9a-f]{32}", data["epoch"]) is None
            or type(data["sequence"]) is not int
            or data["sequence"] < 0
            or self.require_authority
            and (
                not isinstance(data["chain"], str)
                or re.fullmatch(r"[0-9a-f]{64}", data["chain"]) is None
            )
        ):
            return None
        return data

    @property
    def _key(self) -> str:
        return AUTHORITY_KEY if self.require_authority else KEY

    def _database(self, conn) -> dict | None:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (self._key,)).fetchone()
        try:
            return json.loads(row[0]) if row else None
        except ValueError:
            return None

    def _stamp(self, conn, data: dict) -> None:
        if self.path is None or self.require_authority:
            raise OSError("local baseline unavailable")
        encoded = json.dumps(data, separators=(",", ":"))
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(encoded.encode())
                handle.flush()
                os.fsync(handle.fileno())
            # Witness is advanced first. Torn writes quarantine the store.
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self._store(conn, data)

    def _store(self, conn, data: dict) -> None:
        conn.execute(
            "INSERT INTO settings(key,value,updated_at) VALUES(?,?,0) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (self._key, json.dumps(data, separators=(",", ":"))),
        )

    def healthy(self, conn) -> bool:
        outside = self._read()
        return outside is not None and outside == self._database(conn)

    async def open(self, db, *, fresh_database: bool) -> bool:
        def initialize(conn):
            # Existing pre-D2-07 or restored data must be reconciled by an operator.
            if fresh_database and self._database(conn) is None:
                if self.require_authority:
                    head = self._read()
                    if head and head["sequence"] == 0 and head["chain"] == self.bootstrap_chain:
                        self._store(conn, head)
                elif self.path is not None and not self.path.exists():
                    self._stamp(conn, {"epoch": uuid4().hex, "sequence": 0})
            return self.healthy(conn)

        return await durable_write(db, initialize)

    def advance(self, conn, *, ledger: str = "synthetic", intent: str = "") -> bool:
        outside = self._read()
        if outside is None or outside != self._database(conn):
            return False
        if self.require_authority:
            authority = self.authority
            if authority is None:
                return False
            if ledger not in {"qq", "desktop", "capability"} or not re.fullmatch(
                r"[0-9a-f]{64}", intent
            ):
                return False
            updated = {**outside, "sequence": outside["sequence"] + 1}
            updated["chain"] = sha256(
                json.dumps(
                    [
                        self.installation,
                        outside["epoch"],
                        outside["chain"],
                        updated["sequence"],
                        ledger,
                        intent,
                        uuid4().hex,
                    ],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            try:
                ack = authority.append(self.installation, outside, updated, f"{ledger}:{intent}")
            except Exception:
                return False
            if ack != updated:
                return False
            self._store(conn, updated)
            return True
        try:
            self._stamp(conn, {**outside, "sequence": outside["sequence"] + 1})
        except OSError:
            return False
        return True

    async def reconcile(self, db) -> dict:
        def inspect(conn):
            local, outside = self._database(conn), self._read()
            state = (
                "authority_unavailable"
                if outside is None
                else "receipt_history_missing"
                if local is None
                else "reference_conflict"
                if local != outside
                else "current"
            )
            return {
                "mode": "authority_required" if self.require_authority else "local_fixture",
                "state": state,
                "local_sequence": local.get("sequence") if isinstance(local, dict) else None,
                "authority_sequence": outside["sequence"] if outside else None,
                "automatic_replay": False,
            }

        return await db.run_in_transaction(inspect)

    async def status(self, db, *, qq_limit: int) -> dict:
        def measure(conn):
            def capacity(count, limit):
                return {
                    "used": count,
                    "limit": limit,
                    "state": "full"
                    if count >= limit
                    else "critical"
                    if count * 20 >= limit * 19
                    else "warning"
                    if count * 5 >= limit * 4
                    else "ok",
                }

            qq = conn.execute(
                "SELECT COUNT(*) FROM settings WHERE key >= ? AND key < ?",
                ("conversation:d2:delivery:v1:", "conversation:d2:delivery:v1;"),
            ).fetchone()[0]
            desktop = conn.execute("SELECT COUNT(*) FROM desktop_operations").fetchone()[0]
            actions = conn.execute("SELECT COUNT(*) FROM capability_actions").fetchone()[0]
            return {
                "recovery": "current" if self.healthy(conn) else "quarantined",
                "qq_delivery": capacity(qq, qq_limit),
                "desktop": capacity(desktop, DESKTOP_LIMIT),
                "capability": capacity(actions, CAPABILITY_LIMIT),
            }

        return await db.run_in_transaction(measure)


async def durable_write(db, callback):
    """Keep the database lock until the worker transaction really settles."""
    task = asyncio.create_task(db.run_in_transaction(callback, immediate=True))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(task)
        finally:
            raise
