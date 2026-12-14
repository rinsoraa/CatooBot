"""QQ 社交动作执行服务（V35-06：主页赞 / 空间发动态 / 撤回）。

把「单次授权确认门」和「OneBot 实际调用 + social_actions 落账」接起来：

* 无有效授权（consume 失败）→ 不调 ``call_api``、不落执行行（零外发）；
* 归属/参数不一致 → ``qq.confirmation_mismatch``，零外发；
* 超时/断连 → ``status=unknown``、``retry_count=0``，绝不自动重试；
* 结果核验诚实：send_like 回执只有 retcode、无法反查「我赞了谁」→ 标 ``unverified``；
  发动态得 ``tid``、撤回得 ``success`` 服务端回执，但「内容可见 / 已消失」的回读依赖未注册的
  ``get_qzone_feeds`` / ``get_qzone_msg_list`` → 回读部分如实标 UNVERIFIED，不假成功。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from app.character.turn import TurnOrigin
from app.core.exceptions import (
    AdapterDisconnected,
    AdapterNotConnected,
    ApiTimeoutError,
    OneBotApiError,
)
from app.integrations.qq_social.confirmation import (
    CODE_NOT_USER_TURN,
    SocialActionConfirmation,
    SocialActionConfirmationStore,
)

_LIKE_ARGS = lambda target: {"user_id": str(target), "times": 1}  # noqa: E731
_QZONE_POST_ARGS = lambda content, images, ugc_right, target_uins: {  # noqa: E731
    "content": str(content),
    "images": list(images or []),
    "ugc_right": int(ugc_right),
    "target_uins": [str(u) for u in (target_uins or [])],
}
_QZONE_DELETE_ARGS = lambda tid: {"tid": str(tid)}  # noqa: E731


class SocialActionService:
    """主页赞/空间的单次授权执行服务。"""

    def __init__(
        self,
        *,
        api: Any,
        database: Any,
        clock: Callable[[], float] = time.time,
        ttl_seconds: float = 60.0,
        max_pending: int = 32,
    ) -> None:
        self._api = api
        self._db = database
        self._clock = clock
        self.store = SocialActionConfirmationStore(
            ttl_seconds=ttl_seconds, max_pending=max_pending, clock=clock
        )

    # --------------------------------------------------------------- 授权

    def request_like(
        self,
        *,
        target_user_id: str | int,
        scope_key: str,
        actor_user_id: str | int,
        turn_origin: TurnOrigin,
    ) -> dict[str, Any]:
        """请求一次主页赞的授权（只建 PENDING 确认，不执行）。"""
        if not turn_origin.is_user:
            return {"ok": False, "code": CODE_NOT_USER_TURN, "message": "只有用户回合能请求赞"}
        args = _LIKE_ARGS(target_user_id)
        confirmation = self.store.create(
            scope_key=str(scope_key),
            actor_user_id=str(actor_user_id),
            action="send_like",
            arguments=args,
            summary=f"给 {target_user_id} 主页点赞",
        )
        return {
            "ok": True,
            "confirmation_id": confirmation.confirmation_id,
            "expires_at": confirmation.expires_at,
        }

    # --------------------------------------------------------------- 执行

    async def execute_like(
        self,
        *,
        confirmation_id: str,
        target_user_id: str | int,
        scope_key: str,
        actor_user_id: str | int,
        turn_origin: TurnOrigin,
    ) -> dict[str, Any]:
        """消费一条赞授权并执行（consume 失败 → 零外发、不落账）。"""
        args = _LIKE_ARGS(target_user_id)
        outcome = self.store.consume(
            confirmation_id,
            scope_key=str(scope_key),
            actor_user_id=str(actor_user_id),
            arguments=args,
            turn_origin=turn_origin,
        )
        if not outcome.ok or outcome.confirmation is None:
            return {"ok": False, "code": outcome.code, "message": outcome.message}
        return await self._run(
            outcome.confirmation,
            call=lambda: self._api.send_like(int(target_user_id), times=1),
            summarize_ok=lambda _result: "sent; effect unverified (send_like 无反向核验)",
        )

    # ------------------------------------------------------------ 空间发动态

    def request_qzone_post(
        self,
        *,
        content: str,
        images: list[str] | None = None,
        ugc_right: int = 1,
        target_uins: list[int | str] | None = None,
        scope_key: str,
        actor_user_id: str | int,
        turn_origin: TurnOrigin,
    ) -> dict[str, Any]:
        """请求一次空间发动态的授权（只建 PENDING 确认，不执行）。"""
        if not turn_origin.is_user:
            return {"ok": False, "code": CODE_NOT_USER_TURN, "message": "只有用户回合能发动态"}
        args = _QZONE_POST_ARGS(content, images, ugc_right, target_uins)
        confirmation = self.store.create(
            scope_key=str(scope_key),
            actor_user_id=str(actor_user_id),
            action="send_qzone_msg",
            arguments=args,
            summary=f"发 QQ 空间动态（{len(images or [])} 图 / 权限 {ugc_right}）",
        )
        return {
            "ok": True,
            "confirmation_id": confirmation.confirmation_id,
            "expires_at": confirmation.expires_at,
        }

    async def execute_qzone_post(
        self,
        *,
        confirmation_id: str,
        content: str,
        images: list[str] | None = None,
        ugc_right: int = 1,
        target_uins: list[int | str] | None = None,
        scope_key: str,
        actor_user_id: str | int,
        turn_origin: TurnOrigin,
    ) -> dict[str, Any]:
        """消费一条发动态授权并执行（consume 失败 → 零外发、不落账）。"""
        args = _QZONE_POST_ARGS(content, images, ugc_right, target_uins)
        outcome = self.store.consume(
            confirmation_id,
            scope_key=str(scope_key),
            actor_user_id=str(actor_user_id),
            arguments=args,
            turn_origin=turn_origin,
        )
        if not outcome.ok or outcome.confirmation is None:
            return {"ok": False, "code": outcome.code, "message": outcome.message}
        return await self._run(
            outcome.confirmation,
            call=lambda: self._api.send_qzone_msg(
                str(content), images=images, ugc_right=int(ugc_right), target_uins=target_uins
            ),
            summarize_ok=lambda result: (
                f"posted; tid={result.get('tid') or 'unknown'}; "
                "内容可见无法自动核（get_qzone_feeds 未注册，owner 手动确认）"
            ),
        )

    # ------------------------------------------------------------ 空间撤回

    def request_qzone_delete(
        self,
        *,
        tid: str,
        scope_key: str,
        actor_user_id: str | int,
        turn_origin: TurnOrigin,
    ) -> dict[str, Any]:
        """请求一次空间撤回的授权（只建 PENDING 确认，不执行）。"""
        if not turn_origin.is_user:
            return {"ok": False, "code": CODE_NOT_USER_TURN, "message": "只有用户回合能撤动态"}
        args = _QZONE_DELETE_ARGS(tid)
        confirmation = self.store.create(
            scope_key=str(scope_key),
            actor_user_id=str(actor_user_id),
            action="delete_qzone_msg",
            arguments=args,
            summary=f"撤回 QQ 空间动态 tid={tid}",
        )
        return {
            "ok": True,
            "confirmation_id": confirmation.confirmation_id,
            "expires_at": confirmation.expires_at,
        }

    async def execute_qzone_delete(
        self,
        *,
        confirmation_id: str,
        tid: str,
        scope_key: str,
        actor_user_id: str | int,
        turn_origin: TurnOrigin,
    ) -> dict[str, Any]:
        """消费一条撤回授权并执行（consume 失败 → 零外发、不落账）。"""
        args = _QZONE_DELETE_ARGS(tid)
        outcome = self.store.consume(
            confirmation_id,
            scope_key=str(scope_key),
            actor_user_id=str(actor_user_id),
            arguments=args,
            turn_origin=turn_origin,
        )
        if not outcome.ok or outcome.confirmation is None:
            return {"ok": False, "code": outcome.code, "message": outcome.message}
        return await self._run(
            outcome.confirmation,
            call=lambda: self._api.delete_qzone_msg(str(tid)),
            summarize_ok=lambda _result: (
                "deleted; server acked success; "
                "已消失无法自动核（get_qzone_msg_list 未注册，owner 手动确认）"
            ),
        )

    # ------------------------------------------------------------- 弱反查

    async def get_profile_like(self) -> list[dict[str, Any]]:
        """读取「谁赞了我」——弱参考，不是 send_like 的反向核验。"""
        return await self._api.get_profile_like()

    # --------------------------------------------------------------- 执行体

    async def _run(
        self,
        confirmation: SocialActionConfirmation,
        *,
        call: Callable[[], Any],
        summarize_ok: Callable[[Any], str],
    ) -> dict[str, Any]:
        """执行一次已消费的动作：调 OneBot API、落 social_actions、返回结果。

        超时/断连 → ``unknown`` + ``retry_count=0``（绝不自动重试）；未知异常按 unknown，
        不猜。``executed`` = 本次调用已无错发出（含服务端回执），≠「效果已核验」——
        效果能否回读由各动作的 ``summarize_ok`` 如实标注。
        """
        status = "ok"
        error_type = ""
        result_summary = ""
        try:
            result = await call()
            result_summary = summarize_ok(result)
        except ApiTimeoutError:
            status = "timeout"
            error_type = "timeout"
            result_summary = ""
        except OneBotApiError as exc:
            status = "failed"
            error_type = "api_error"
            result_summary = str(exc)[:200]
        except AdapterDisconnected:
            # 断连：可能已送达但结果不可知，一等答案是 unknown，绝不重试。
            status = "unknown"
            error_type = "disconnected"
            result_summary = ""
        except AdapterNotConnected:
            status = "failed"
            error_type = "not_connected"
            result_summary = ""
        except Exception as exc:  # noqa: BLE001 - 未知异常按 unknown，不猜
            status = "unknown"
            error_type = "unexpected"
            result_summary = str(exc)[:200]

        await self._record(
            confirmation, status=status, error_type=error_type, result_summary=result_summary
        )
        return {
            "ok": True,
            "status": status,
            "confirmation_id": confirmation.confirmation_id,
            # executed = 本次调用已无错发出；≠「效果已核验」（回读/反查另说）。
            "executed": status == "ok" and error_type == "",
            "note": result_summary,
        }

    # --------------------------------------------------------------- 落账

    async def _record(
        self,
        confirmation: SocialActionConfirmation,
        *,
        status: str,
        error_type: str,
        result_summary: str,
    ) -> None:
        group_id = ""
        if str(confirmation.scope_key).startswith("group:"):
            group_id = str(confirmation.scope_key).split(":", 1)[1]
        await self._db.execute(
            """INSERT INTO social_actions
               (confirmation_id, action, user_id, group_id, arguments_hash,
                status, error_type, retry_count, result_summary, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                confirmation.confirmation_id,
                confirmation.action,
                confirmation.actor_user_id,
                group_id,
                confirmation.arguments_hash,
                status,
                error_type,
                0,
                result_summary,
                int(self._clock()),
            ),
        )
