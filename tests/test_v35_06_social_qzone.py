"""V35-06：空间动态发布与撤回的单次授权、失败和恢复边界。

离线、确定性，不接真实 QQ、不碰生产数据。
"""

from __future__ import annotations

from app.character.turn import TurnOrigin
from app.core.exceptions import (
    AdapterDisconnected,
    ApiTimeoutError,
    OneBotApiError,
)
from app.integrations.qq_social.confirmation import (
    CODE_INVALID,
    CODE_MISMATCH,
    CODE_NOT_USER_TURN,
)
from app.integrations.qq_social.service import SocialActionService


class FakeQzoneApi:
    def __init__(self, exc: Exception | None = None, tid: str = "tid_abc123") -> None:
        self.post_calls: list[dict] = []
        self.delete_calls: list[dict] = []
        self.exc = exc
        self.tid = tid

    async def send_qzone_msg(self, content, images=None, ugc_right=1, target_uins=None):
        self.post_calls.append(
            {
                "content": content,
                "images": images,
                "ugc_right": ugc_right,
                "target_uins": target_uins,
            }
        )
        if self.exc is not None:
            raise self.exc
        return {"tid": self.tid}

    async def delete_qzone_msg(self, tid):
        self.delete_calls.append({"tid": tid})
        if self.exc is not None:
            raise self.exc
        return {"success": True}

    async def send_like(self, user_id, times=1):
        return {"retcode": 0}

    async def get_profile_like(self):
        return []


class FakeDb:
    def __init__(self) -> None:
        self.executions: list[tuple] = []

    async def execute(self, sql: str, params: tuple = ()) -> None:
        if "INSERT INTO social_actions" in sql:
            self.executions.append(params)


def _service(api: FakeQzoneApi, db: FakeDb) -> SocialActionService:
    return SocialActionService(api=api, database=db, ttl_seconds=60.0, max_pending=32)


# ------------------------------------------------------------- 授权需用户回合


def test_request_qzone_post_requires_user_turn() -> None:
    svc = _service(FakeQzoneApi(), FakeDb())
    result = svc.request_qzone_post(
        content="hi",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.BACKGROUND,
    )
    assert result["ok"] is False and result["code"] == CODE_NOT_USER_TURN


def test_request_qzone_delete_requires_user_turn() -> None:
    svc = _service(FakeQzoneApi(), FakeDb())
    result = svc.request_qzone_delete(
        tid="tid_1", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.BACKGROUND
    )
    assert result["ok"] is False and result["code"] == CODE_NOT_USER_TURN


# ------------------------------------------------------------- 无授权零外发


async def test_post_without_confirmation_never_calls_api() -> None:
    api, db = FakeQzoneApi(), FakeDb()
    svc = _service(api, db)
    result = await svc.execute_qzone_post(
        confirmation_id="cfm_nope",
        content="hi",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is False and result["code"] == CODE_INVALID
    assert api.post_calls == [] and db.executions == []


async def test_delete_without_confirmation_never_calls_api() -> None:
    api, db = FakeQzoneApi(), FakeDb()
    svc = _service(api, db)
    result = await svc.execute_qzone_delete(
        confirmation_id="cfm_nope",
        tid="tid_1",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is False and result["code"] == CODE_INVALID
    assert api.delete_calls == [] and db.executions == []


# ------------------------------------------------------------- 错对象 / 改参数


async def test_post_changed_content_is_mismatch_zero_effect() -> None:
    api, db = FakeQzoneApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_qzone_post(
        content="原话", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.USER
    )
    result = await svc.execute_qzone_post(
        confirmation_id=granted["confirmation_id"],
        content="改了",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is False and result["code"] == CODE_MISMATCH
    assert api.post_calls == [] and db.executions == []


async def test_delete_changed_tid_is_mismatch_zero_effect() -> None:
    api, db = FakeQzoneApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_qzone_delete(
        tid="tid_1", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.USER
    )
    result = await svc.execute_qzone_delete(
        confirmation_id=granted["confirmation_id"],
        tid="tid_OTHER",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is False and result["code"] == CODE_MISMATCH
    assert api.delete_calls == [] and db.executions == []


async def test_post_wrong_actor_is_mismatch_zero_effect() -> None:
    api, db = FakeQzoneApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_qzone_post(
        content="hi", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.USER
    )
    result = await svc.execute_qzone_post(
        confirmation_id=granted["confirmation_id"],
        content="hi",
        scope_key="private:222",
        actor_user_id="333",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is False and result["code"] == CODE_MISMATCH
    assert api.post_calls == [] and db.executions == []


# ------------------------------------------------------------- 单次消费


async def test_post_consumes_confirmation_once() -> None:
    api, db = FakeQzoneApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_qzone_post(
        content="hi", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.USER
    )
    first = await svc.execute_qzone_post(
        confirmation_id=granted["confirmation_id"],
        content="hi",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert first["ok"] is True and first["status"] == "ok"
    assert api.post_calls == [
        {"content": "hi", "images": None, "ugc_right": 1, "target_uins": None}
    ]
    second = await svc.execute_qzone_post(
        confirmation_id=granted["confirmation_id"],
        content="hi",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert second["ok"] is False and second["code"] == CODE_INVALID
    assert len(api.post_calls) == 1 and len(db.executions) == 1


# ------------------------------------------------------------- 结果核验诚实


async def test_post_ok_marks_executed_with_tid_receipt() -> None:
    api, db = FakeQzoneApi(tid="tid_abc123"), FakeDb()
    svc = _service(api, db)
    granted = svc.request_qzone_post(
        content="今天天气不错",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    result = await svc.execute_qzone_post(
        confirmation_id=granted["confirmation_id"],
        content="今天天气不错",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "ok"
    assert result["executed"] is True and "verified" not in result
    assert "posted; tid=tid_abc123" in result["note"], "发动态回执 = tid，note 须带 tid"
    # 回读「内容可见」依赖未注册的 get_qzone_feeds → note 如实标注
    assert "get_qzone_feeds 未注册" in result["note"]
    row = db.executions[0]
    assert row[1] == "send_qzone_msg" and row[5] == "ok" and row[7] == 0


async def test_delete_ok_marks_executed_with_server_ack() -> None:
    api, db = FakeQzoneApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_qzone_delete(
        tid="tid_1", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.USER
    )
    result = await svc.execute_qzone_delete(
        confirmation_id=granted["confirmation_id"],
        tid="tid_1",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "ok"
    assert result["executed"] is True and "verified" not in result
    assert "deleted" in result["note"]
    assert "get_qzone_msg_list 未注册" in result["note"], (
        "撤回「已消失」回读依赖未注册的 get_qzone_msg_list"
    )
    row = db.executions[0]
    assert row[1] == "delete_qzone_msg" and row[5] == "ok" and row[7] == 0


# ------------------------------------------------------------- 超时 / 断连 / API 错


async def test_post_timeout_is_recorded_unknown_no_retry() -> None:
    api, db = FakeQzoneApi(exc=ApiTimeoutError("send_qzone_msg timed out")), FakeDb()
    svc = _service(api, db)
    granted = svc.request_qzone_post(
        content="hi", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.USER
    )
    result = await svc.execute_qzone_post(
        confirmation_id=granted["confirmation_id"],
        content="hi",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "timeout"
    row = db.executions[0]
    assert row[5] == "timeout" and row[6] == "timeout" and row[7] == 0, "超时绝不自动重试"


async def test_post_disconnect_is_unknown_not_failed() -> None:
    api, db = FakeQzoneApi(exc=AdapterDisconnected("connection dropped")), FakeDb()
    svc = _service(api, db)
    granted = svc.request_qzone_post(
        content="hi", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.USER
    )
    result = await svc.execute_qzone_post(
        confirmation_id=granted["confirmation_id"],
        content="hi",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "unknown"
    assert db.executions[0][5] == "unknown" and db.executions[0][7] == 0


async def test_delete_api_error_is_failed_not_retried() -> None:
    api, db = (
        FakeQzoneApi(exc=OneBotApiError("delete_qzone_msg", -1, "failed", "blocked")),
        FakeDb(),
    )
    svc = _service(api, db)
    granted = svc.request_qzone_delete(
        tid="tid_1", scope_key="private:222", actor_user_id="222", turn_origin=TurnOrigin.USER
    )
    result = await svc.execute_qzone_delete(
        confirmation_id=granted["confirmation_id"],
        tid="tid_1",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "failed"
    assert db.executions[0][5] == "failed" and db.executions[0][7] == 0


# ------------------------------------------------------------- 迁移 + 落账


async def test_qzone_actions_record_into_social_actions_table(tmp_path) -> None:
    from app.config.settings import DatabaseConfig
    from app.database.database import Database

    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 's.db'}"))
    await db.connect()
    try:
        api = FakeQzoneApi(tid="tid_xyz")
        svc = SocialActionService(api=api, database=db)
        granted = svc.request_qzone_post(
            content="记录一条",
            images=["http://x/1.png"],
            ugc_right=4,
            scope_key="group:999",
            actor_user_id="222",
            turn_origin=TurnOrigin.USER,
        )
        result = await svc.execute_qzone_post(
            confirmation_id=granted["confirmation_id"],
            content="记录一条",
            images=["http://x/1.png"],
            ugc_right=4,
            scope_key="group:999",
            actor_user_id="222",
            turn_origin=TurnOrigin.USER,
        )
        assert result["ok"] is True and result["status"] == "ok"

        rows = await db.fetchall("SELECT * FROM social_actions")
        assert len(rows) == 1
        row = rows[0]
        assert row["action"] == "send_qzone_msg"
        assert row["confirmation_id"] == granted["confirmation_id"]
        assert row["user_id"] == "222" and row["group_id"] == "999"
        assert row["status"] == "ok" and row["retry_count"] == 0
        assert "tid=tid_xyz" in row["result_summary"]
    finally:
        await db.close()
