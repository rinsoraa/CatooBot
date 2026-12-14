"""D2 restart fence. The existing transport sender remains the ACK authority."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from hashlib import sha256

from app.conversation.models import DeliveryCancelled, DeliveryResult
from app.database.database import Database

Send = Callable[[], Awaitable[DeliveryResult]]
_PREFIX = "conversation:d2:delivery:v1:"
_END_PREFIX = "conversation:d2:delivery:v1;"


class Delivery:
    def __init__(
        self, database: Database, logger: logging.Logger, *, max_receipts: int = 20000, guard=None
    ) -> None:
        if max_receipts < 1:
            raise ValueError("delivery_max_receipts must be positive")
        self.database = database
        self.log = logger
        self.max_receipts = max_receipts
        self.guard = guard

    @property
    def requires_receipt(self) -> bool:
        return bool(self.guard is not None and self.guard.require_authority)

    async def seen(self, key: str) -> bool:
        row = await self.database.fetchone("SELECT 1 FROM settings WHERE key = ?", (_PREFIX + key,))
        return row is not None

    async def status(self, key: str) -> dict | None:
        return await self.database.get_setting_json(_PREFIX + key)

    async def replay_block(self, key: str | None) -> str:
        if key is None:
            return "unstable_transport_id" if self.requires_receipt else ""
        try:
            if self.requires_receipt and not await self.database.run_in_transaction(
                self.guard.healthy
            ):
                return "receipt_recovery_quarantined"
            return "durable_duplicate" if await self.seen(key) else ""
        except Exception:
            self.log.exception("[D2] could not establish delivery replay eligibility")
            return "delivery_fence_unavailable"

    async def _write(self, operation):
        task = asyncio.create_task(self.database.run_in_transaction(operation, immediate=True))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The DB retains its lock until the transaction settles. If cancelled
            # before physical send, the reserved UNKNOWN row remains conservative.
            try:
                await asyncio.shield(task)
            except Exception:
                self.log.exception("[D2] cancelled receipt transaction failed")
            raise

    async def send(
        self,
        keys: Sequence[str],
        sender: Send,
        *,
        is_current: Callable[[], bool],
    ) -> DeliveryResult:
        if not keys or not is_current():
            return DeliveryResult(reason="unstable_transport_id" if not keys else "stale")
        keys = tuple(_PREFIX + key for key in dict.fromkeys(keys))

        def reserve(conn):
            if self.requires_receipt and not self.guard.healthy(conn):
                return "receipt_recovery_quarantined"
            for key in keys:
                if conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone():
                    return "duplicate_delivery_blocked"
            existing = conn.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM settings WHERE key >= ? AND key < ? LIMIT ?)",
                (_PREFIX, _END_PREFIX, self.max_receipts),
            ).fetchone()[0]
            if existing + len(keys) > self.max_receipts:
                return "delivery_fence_capacity"
            if self.guard is not None and not self.guard.advance(
                conn,
                ledger="qq",
                intent=sha256(json.dumps(sorted(keys)).encode()).hexdigest(),
            ):
                return "receipt_recovery_quarantined"
            conn.executemany(
                "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)",
                (
                    (key, '{"status":"unknown","confirmed_count":0}', int(time.time()))
                    for key in keys
                ),
            )
            return ""

        try:
            blocked = await self._write(reserve)
        except Exception:
            self.log.exception("[D2] delivery fence unavailable")
            return DeliveryResult(reason="delivery_fence_unavailable")
        if blocked:
            return DeliveryResult(reason=blocked)

        cancellation = None
        try:
            result = await sender() if is_current() else DeliveryResult(reason="stale")
        except DeliveryCancelled as exc:
            result, cancellation = exc.result, exc
        except asyncio.CancelledError as exc:
            result = DeliveryResult("unknown", reason="cancelled", uncertain=True)
            cancellation = DeliveryCancelled(result)
            cancellation.__cause__ = exc
        except Exception:
            self.log.exception("[D2] protected sender failed")
            result = DeliveryResult("unknown", reason="sender_exception", uncertain=True)
        if not isinstance(result, DeliveryResult):
            result = DeliveryResult("unknown", reason="sender_did_not_confirm", uncertain=True)

        status = (
            "unknown"
            if result.uncertain or result.status == "unknown"
            else "delivered"
            if result.complete
            else "partial"
            if result.any_confirmed
            else "not_sent"
        )

        def finish(conn):
            receipt = json.dumps({"status": status, "confirmed_count": len(result.items)})
            conn.executemany(
                "UPDATE settings SET value = ?, updated_at = ? WHERE key = ?",
                ((receipt, int(time.time()), key) for key in keys),
            )

        try:
            await self._write(finish)
        except Exception:
            # The pre-send row stays UNKNOWN and blocks replay after restart.
            self.log.exception("[D2] delivery receipt persistence failed")
        except asyncio.CancelledError as exc:
            cancellation = cancellation or DeliveryCancelled(result)
            cancellation.__cause__ = exc
        if cancellation is not None:
            raise cancellation
        return result
