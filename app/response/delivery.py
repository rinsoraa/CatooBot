"""Message delivery: send a planned reply with delays, never blocking others.

Delivery is the only place that sleeps before sending, so the QQ reply path
gains 'natural rhythm' without any of it leaking into the character logic.
The sleep function is injectable so tests can assert the planned delays
without waiting.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Protocol

from app.behavior.models import ResponsePlan
from app.conversation.models import ConfirmedDelivery, DeliveryCancelled, DeliveryResult
from app.message.event import MessageEvent
from app.message.message import Message
from app.utils.narrator import narrate


class _SendAPI(Protocol):
    async def send_group_msg(self, group_id: int, message: str | Message, /) -> int: ...
    async def send_private_msg(self, user_id: int, message: str | Message, /) -> int: ...


class _SendMetrics(Protocol):
    def inc(self, name: str, /) -> None: ...


class DeliveryHost(Protocol):
    @property
    def api(self) -> _SendAPI: ...

    @property
    def metrics(self) -> _SendMetrics: ...


@dataclass
class DeliveryTarget:
    """Where a message goes: a private user or a group."""

    user_id: int | None = None
    group_id: int | None = None

    @property
    def is_group(self) -> bool:
        return self.group_id is not None

    @classmethod
    def from_event(cls, event: MessageEvent) -> DeliveryTarget:
        if event.is_group and event.group_id is not None:
            return cls(group_id=event.group_id)
        return cls(user_id=event.user_id)


SleepFn = Callable[[float], Awaitable[None]]


class MessageDelivery:
    def __init__(
        self,
        bot: DeliveryHost,
        logger: logging.Logger | None = None,
        sleep: SleepFn | None = None,
    ) -> None:
        self._bot = bot
        self._log = logger or logging.getLogger("CatooBot.Response")
        self._sleep: SleepFn = sleep or asyncio.sleep
        #: last real message_id sent per target key (group:<id> / user:<id>).
        #: Used by the social engine to detect "reply to the bot".
        self.last_sent_ids: dict[str, int] = {}

    async def deliver(
        self,
        target: DeliveryTarget,
        plan: ResponsePlan,
        *,
        is_current: Callable[[], bool] | None = None,
    ) -> list[str]:
        """Legacy projection; the existing sender remains the only send pipeline."""
        result = await self.deliver_result(target, plan, is_current=is_current)
        return list(result.confirmed_texts)

    async def deliver_result(
        self,
        target: DeliveryTarget,
        plan: ResponsePlan,
        *,
        is_current: Callable[[], bool] | None = None,
        attachment_allowed: Callable[[Any], Awaitable[bool]] | None = None,
        delivery_guard=None,
    ) -> DeliveryResult:
        """Record each physical ACK before proceeding; never retry an uncertain send."""
        from app.message.splitter import split_message

        confirmed: list[ConfirmedDelivery] = []
        sending = False
        counted = False

        def result(reason: str, *, uncertain: bool = False) -> DeliveryResult:
            status = (
                "unknown"
                if uncertain
                else "delivered"
                if reason == "complete"
                else reason
                if reason in ("stale", "cancelled", "not_sent")
                else "partial"
                if confirmed
                else reason
            )
            return DeliveryResult(status, tuple(confirmed), reason, uncertain)

        def stale() -> bool:
            return is_current is not None and not is_current()

        def record(item: ConfirmedDelivery) -> None:
            nonlocal counted
            confirmed.append(item)  # no await between returned ACK and the evidence
            key = f"group:{target.group_id}" if target.is_group else f"user:{target.user_id}"
            if item.message_id is not None:
                self.last_sent_ids[key] = item.message_id
            try:
                if not counted:
                    self._bot.metrics.inc("replies_sent")
                    counted = True
                if item.kind == "text":
                    narrate().reply(item.text)
            except Exception:  # noqa: BLE001 - observability must never erase an ACK
                self._log.exception("[Response] delivery observation failed")

        if plan.is_empty:
            return result("not_sent")
        if target.user_id is None and target.group_id is None:
            return result("failed")
        try:
            if stale():
                return result("stale")
            if plan.delay > 0:
                await self._sleep(plan.delay)
            for index, step in enumerate(plan.sequence_steps()):
                if stale():
                    return result("stale")
                if step.type == "pause":
                    if step.duration > 0:
                        await self._sleep(step.duration)
                    continue
                if step.type == "text":
                    for part in split_message(step.text, 2000):
                        async with (
                            delivery_guard() if delivery_guard else nullcontext(True)
                        ) as allowed:
                            if not allowed:
                                return result("culture_authorization_changed")
                            if stale():
                                return result("stale")
                            sending = True
                            message_id = await self._send_one(target, part)
                            sending = False
                        if not self._confirmed_id(message_id):
                            return result("unconfirmed_ack", uncertain=True)
                        record(ConfirmedDelivery("text", part, int(message_id), step_index=index))
                elif step.type == "sticker" and step.attachment is not None:
                    async with delivery_guard() if delivery_guard else nullcontext(True) as allowed:
                        if not allowed:
                            return result("culture_authorization_changed")
                        if attachment_allowed is not None and not await attachment_allowed(
                            step.attachment
                        ):
                            return result("attachment_withheld" if confirmed else "not_sent")
                        if stale():
                            return result("stale")
                        media = getattr(self._bot, "media", None)
                        if media is None:
                            return result("failed")
                        message = media.build_message(step.attachment)
                        if not len(message):
                            return result("failed")
                        sending = True
                        if target.group_id is not None:
                            message_id = await self._bot.api.send_group_msg(
                                target.group_id, message
                            )
                        elif target.user_id is not None:
                            message_id = await self._bot.api.send_private_msg(
                                target.user_id, message
                            )
                        else:
                            return result("failed")
                        sending = False
                    if not self._confirmed_id(message_id):
                        return result("unconfirmed_ack", uncertain=True)
                    record(
                        ConfirmedDelivery(
                            "attachment",
                            message_id=int(message_id),
                            attachment=step.attachment,
                            step_index=index,
                        )
                    )
            return result("complete" if confirmed else "not_sent")
        except asyncio.CancelledError as exc:
            raise DeliveryCancelled(result("cancelled", uncertain=sending)) from exc
        except Exception:  # noqa: BLE001 - submission may have succeeded; do not retry
            self._log.exception("[Response] delivery stopped; unacknowledged suffix is unknown")
            return result("send_exception" if sending else "failed", uncertain=sending)

    @staticmethod
    def _confirmed_id(value: Any) -> bool:
        # OneBot ids may be signed. 0/-1 remain the legacy unavailable sentinels.
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value not in (0, -1)
            and getattr(value, "confirmed", True)
        )

    async def _send_attachment(self, target: DeliveryTarget, attachment: Any) -> int:
        """Send one sticker / native face via the MediaRuntime sender (v1.1 §32)."""
        media = getattr(self._bot, "media", None)
        if media is None:
            return -1
        message = media.build_message(attachment)
        if not len(message):
            return -1
        if target.is_group and target.group_id is not None:
            return await self._bot.api.send_group_msg(target.group_id, message)
        if target.user_id is not None:
            return await self._bot.api.send_private_msg(target.user_id, message)
        return -1

    async def _send_one(self, target: DeliveryTarget, text: str) -> int:
        """One QQ message; over-long text still falls back to hard splitting."""
        from app.message.splitter import split_message

        last_id = -1
        for part in split_message(text, 2000):
            if target.is_group and target.group_id is not None:
                last_id = await self._bot.api.send_group_msg(target.group_id, part)
            elif target.user_id is not None:
                last_id = await self._bot.api.send_private_msg(target.user_id, part)
        return last_id  # keep optional strict ACK metadata on the int subclass

    @staticmethod
    def target_for_user(user_id: int) -> DeliveryTarget:
        return DeliveryTarget(user_id=user_id)

    def snapshot(self) -> dict[str, Any]:
        return {"sleep_injected": self._sleep is not asyncio.sleep}
