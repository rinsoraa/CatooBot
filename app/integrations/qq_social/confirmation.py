"""QQ 社交动作（主页赞 / 空间）的单次授权确认门。

复用 :mod:`app.integrations.minecraft.confirmation` 的同一套语义，但动作名换成
QQ 动作、错误码前缀换成 ``qq.*``、绑定 ``(scope_key, actor_user_id, action,
arguments_hash)``：

* **确认只回答「有没有用户授权」**，执行由 ``SocialActionService`` 调 OneBot API；
* **绑定**：错用户 / 错会话 / 改过的参数都不能拿同一个 ``confirmation_id`` 执行；
* **一次性**：PENDING → CONSUMED，再用同一个 id 就是 ``confirmation_invalid``；
* **只活在内存里**：TTL + 有界 + 重启全部失效，绝不让旧授权复活（§三十六）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from app.character.turn import TurnOrigin

log = logging.getLogger("CatooBot.QQSocial.Confirmation")

PENDING = "PENDING"
CONFIRMED = "CONFIRMED"
EXPIRED = "EXPIRED"
CANCELLED = "CANCELLED"
CONSUMED = "CONSUMED"

#: QQ 社交动作的错误码（区别于 minecraft.*）
CODE_REQUIRED = "qq.confirmation_required"
CODE_INVALID = "qq.confirmation_invalid"
CODE_EXPIRED = "qq.confirmation_expired"
CODE_MISMATCH = "qq.confirmation_mismatch"
CODE_NOT_USER_TURN = "qq.confirmation_not_user_turn"

#: 片 1 支持的动作（后续片 2 加 send_qzone_msg / delete_qzone_msg）
SOCIAL_ACTIONS = ("send_like", "send_qzone_msg", "delete_qzone_msg")


def arguments_hash(arguments: Mapping[str, Any] | None) -> str:
    """参数指纹：确认的是**哪个具体动作**必须不可变。"""
    blob = json.dumps(dict(arguments or {}), ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


@dataclass
class SocialActionConfirmation:
    """一条待确认/已确认的 QQ 社交动作授权。"""

    confirmation_id: str
    scope_key: str
    actor_user_id: str
    action: str
    arguments_hash: str
    arguments: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    expires_at: float = 0.0
    status: str = PENDING
    summary: str = ""

    @property
    def pending(self) -> bool:
        return self.status == PENDING

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SocialActionOutcome:
    """消费结果：``ok`` 为真时 ``confirmation`` 有效且已置 CONSUMED。"""

    ok: bool
    confirmation: SocialActionConfirmation | None = None
    code: str = ""
    message: str = ""


class SocialActionConfirmationStore:
    """有界、TTL、内存态的确认存储（重启即全部失效）。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = 60.0,
        max_pending: int = 32,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self.max_pending = int(max_pending)
        self._clock = clock
        self._items: dict[str, SocialActionConfirmation] = {}

    # --------------------------------------------------------------- 写

    def create(
        self,
        *,
        scope_key: str,
        actor_user_id: str,
        action: str,
        arguments: Mapping[str, Any] | None = None,
        summary: str = "",
    ) -> SocialActionConfirmation:
        self.sweep()
        digest = arguments_hash(arguments)
        existing = self.find_pending(
            scope_key=scope_key,
            actor_user_id=actor_user_id,
            action=action,
            arguments=arguments,
        )
        if existing is not None:
            return existing
        now = self._clock()
        confirmation = SocialActionConfirmation(
            confirmation_id=f"cfm_{secrets.token_hex(6)}",
            scope_key=str(scope_key),
            actor_user_id=str(actor_user_id),
            action=action,
            arguments_hash=digest,
            arguments=dict(arguments or {}),
            created_at=now,
            expires_at=now + self.ttl_seconds,
            summary=summary or action,
        )
        self._items[confirmation.confirmation_id] = confirmation
        self._trim()
        log.info(
            "[QQSocial] created id=%s action=%s actor=%s scope=%s ttl=%ss",
            confirmation.confirmation_id,
            action,
            actor_user_id,
            scope_key,
            int(self.ttl_seconds),
        )
        return confirmation

    def cancel(self, confirmation_id: str) -> bool:
        item = self._items.get(confirmation_id)
        if item is None or item.status != PENDING:
            return False
        item.status = CANCELLED
        return True

    def expire(self, confirmation_id: str) -> bool:
        item = self._items.get(confirmation_id)
        if item is None or item.status != PENDING:
            return False
        item.status = EXPIRED
        return True

    # --------------------------------------------------------------- 读

    def get(self, confirmation_id: str) -> SocialActionConfirmation | None:
        self.sweep()
        return self._items.get(str(confirmation_id))

    def pending(self) -> list[SocialActionConfirmation]:
        self.sweep()
        return sorted(
            (i for i in self._items.values() if i.status == PENDING),
            key=lambda i: i.created_at,
        )

    def find_pending(
        self,
        *,
        scope_key: str,
        actor_user_id: str,
        action: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> SocialActionConfirmation | None:
        self.sweep()
        digest = arguments_hash(arguments)
        for item in self._items.values():
            if (
                item.status == PENDING
                and item.scope_key == str(scope_key)
                and item.actor_user_id == str(actor_user_id)
                and item.action == action
                and item.arguments_hash == digest
            ):
                return item
        return None

    # ------------------------------------------------------------- 消费

    def consume(
        self,
        confirmation_id: str,
        *,
        scope_key: str,
        actor_user_id: str,
        arguments: Mapping[str, Any] | None,
        turn_origin: TurnOrigin,
    ) -> SocialActionOutcome:
        """用一条确认换一次执行许可（顺序：来源 → 存在/状态 → 归属 → 参数 → CONSUMED）。"""
        self.sweep()
        if not turn_origin.is_user:
            return SocialActionOutcome(
                ok=False, code=CODE_NOT_USER_TURN, message="只有用户回合的确认有效"
            )
        item = self._items.get(str(confirmation_id))
        if item is None:
            return SocialActionOutcome(ok=False, code=CODE_INVALID, message="确认不存在或已失效")
        if item.status == EXPIRED:
            return SocialActionOutcome(
                ok=False, code=CODE_EXPIRED, message="确认已过期，请重新发起"
            )
        if item.status != PENDING:
            return SocialActionOutcome(ok=False, code=CODE_INVALID, message="确认已使用或已取消")
        if item.scope_key != str(scope_key) or item.actor_user_id != str(actor_user_id):
            log.info(
                "[QQSocial] rejected id=%s reason=hijack actor=%s/%s scope=%s/%s",
                item.confirmation_id,
                item.actor_user_id,
                actor_user_id,
                item.scope_key,
                scope_key,
            )
            return SocialActionOutcome(
                ok=False, code=CODE_MISMATCH, message="这条确认不属于当前用户或会话"
            )
        if item.arguments_hash != arguments_hash(arguments):
            log.info(
                "[QQSocial] rejected id=%s reason=arguments_changed action=%s",
                item.confirmation_id,
                item.action,
            )
            return SocialActionOutcome(
                ok=False, code=CODE_MISMATCH, message="动作参数与用户确认时不一致"
            )
        item.status = CONSUMED
        log.info(
            "[QQSocial] consumed id=%s action=%s actor=%s",
            item.confirmation_id,
            item.action,
            item.actor_user_id,
        )
        return SocialActionOutcome(ok=True, confirmation=item)

    # ------------------------------------------------------------- 维护

    def sweep(self) -> int:
        now = self._clock()
        expired = 0
        for item in self._items.values():
            if item.status == PENDING and item.expires_at <= now:
                item.status = EXPIRED
                expired += 1
        return expired

    def _trim(self) -> None:
        if len(self._items) <= self.max_pending:
            return
        ordered = sorted(self._items.values(), key=lambda i: i.created_at)
        for item in ordered[: len(self._items) - self.max_pending]:
            if item.status == PENDING:
                item.status = CANCELLED
            self._items.pop(item.confirmation_id, None)

    def snapshot(self) -> dict[str, Any]:
        return {
            "ttl_seconds": self.ttl_seconds,
            "max_pending": self.max_pending,
            "pending": [i.to_dict() for i in self.pending()],
            "total": len(self._items),
        }
