"""V35-06 片 1 主页赞：单次授权 + 负例（无授权零外发 / 错对象 / 超时不重试 / 重启不复活）。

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
    CODE_EXPIRED,
    CODE_INVALID,
    CODE_MISMATCH,
    CODE_NOT_USER_TURN,
    SocialActionConfirmationStore,
)
from app.integrations.qq_social.service import SocialActionService


class FakeApi:
    def __init__(self, exc: Exception | None = None) -> None:
        self.like_calls: list[dict] = []
        self.exc = exc

    async def send_like(self, user_id: int, times: int = 1) -> dict:
        self.like_calls.append({"user_id": user_id, "times": times})
        if self.exc is not None:
            raise self.exc
        return {"retcode": 0}

    async def get_profile_like(self) -> list:
        return []


class FakeDb:
    def __init__(self) -> None:
        self.executions: list[tuple] = []

    async def execute(self, sql: str, params: tuple = ()) -> None:
        if "INSERT INTO social_actions" in sql:
            self.executions.append(params)


def _service(api: FakeApi, db: FakeDb) -> SocialActionService:
    return SocialActionService(api=api, database=db, ttl_seconds=60.0, max_pending=32)


# ------------------------------------------------------------- 授权


def test_request_requires_user_turn() -> None:
    api, db = FakeApi(), FakeDb()
    svc = _service(api, db)
    result = svc.request_like(
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.BACKGROUND,
    )
    assert result["ok"] is False and result["code"] == CODE_NOT_USER_TURN


# ------------------------------------------------------------- 无授权零外发


async def test_execute_without_confirmation_never_calls_api() -> None:
    api, db = FakeApi(), FakeDb()
    svc = _service(api, db)
    result = await svc.execute_like(
        confirmation_id="cfm_does_not_exist",
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is False and result["code"] == CODE_INVALID
    assert api.like_calls == [], "无授权绝不调 call_api"
    assert db.executions == [], "无授权绝不落执行行"


# ------------------------------------------------------------- 错对象拒绝


async def test_wrong_target_is_mismatch_zero_effect() -> None:
    api, db = FakeApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_like(
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    # 拿赞 111 的授权去赞 999 → mismatch，零外发
    result = await svc.execute_like(
        confirmation_id=granted["confirmation_id"],
        target_user_id="999",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is False and result["code"] == CODE_MISMATCH
    assert api.like_calls == [] and db.executions == []


async def test_wrong_actor_is_mismatch_zero_effect() -> None:
    api, db = FakeApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_like(
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    result = await svc.execute_like(
        confirmation_id=granted["confirmation_id"],
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="333",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is False and result["code"] == CODE_MISMATCH
    assert api.like_calls == [] and db.executions == []


# ------------------------------------------------------------- 单次消费


async def test_execute_consumes_confirmation_once() -> None:
    api, db = FakeApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_like(
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    first = await svc.execute_like(
        confirmation_id=granted["confirmation_id"],
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert first["ok"] is True and first["status"] == "ok"
    assert api.like_calls == [{"user_id": 111, "times": 1}]
    # 再用同一 id → 一次性，已 CONSUMED → invalid
    second = await svc.execute_like(
        confirmation_id=granted["confirmation_id"],
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert second["ok"] is False and second["code"] == CODE_INVALID
    assert len(api.like_calls) == 1 and len(db.executions) == 1


# ------------------------------------------------------------- 超时/断连不重试


async def test_timeout_is_recorded_unknown_no_retry() -> None:
    api, db = FakeApi(exc=ApiTimeoutError("send_like timed out")), FakeDb()
    svc = _service(api, db)
    granted = svc.request_like(
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    result = await svc.execute_like(
        confirmation_id=granted["confirmation_id"],
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "timeout"
    assert len(db.executions) == 1
    row = db.executions[0]
    # Stored columns include identifiers, status, reason and result summary.
    assert row[5] == "timeout" and row[6] == "timeout" and row[7] == 0, (
        "超时绝不自动重试（retry_count=0）"
    )


async def test_disconnect_is_unknown_not_failed() -> None:
    api, db = FakeApi(exc=AdapterDisconnected("connection dropped")), FakeDb()
    svc = _service(api, db)
    granted = svc.request_like(
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    result = await svc.execute_like(
        confirmation_id=granted["confirmation_id"],
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "unknown"
    assert db.executions[0][5] == "unknown" and db.executions[0][7] == 0


async def test_api_error_is_failed_not_retried() -> None:
    api, db = FakeApi(exc=OneBotApiError("send_like", -1, "failed", "blocked")), FakeDb()
    svc = _service(api, db)
    granted = svc.request_like(
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    result = await svc.execute_like(
        confirmation_id=granted["confirmation_id"],
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "failed"
    assert db.executions[0][5] == "failed" and db.executions[0][7] == 0


# ------------------------------------------------------------- 结果核验弱


async def test_send_like_ok_marks_effect_unverified() -> None:
    api, db = FakeApi(), FakeDb()
    svc = _service(api, db)
    granted = svc.request_like(
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    result = await svc.execute_like(
        confirmation_id=granted["confirmation_id"],
        target_user_id="111",
        scope_key="private:222",
        actor_user_id="222",
        turn_origin=TurnOrigin.USER,
    )
    assert result["ok"] is True and result["status"] == "ok"
    # 字段名锁死为 executed（已无错发出），而非 verified（会误读成效果已核验）。
    assert result["executed"] is True and "verified" not in result
    assert "unverified" in result["note"], "send_like 无法反向核验生效，不得假成功"
    assert db.executions[0][8].startswith("sent; effect unverified")


# ------------------------------------------------------------- 重启不复活


def test_restart_loses_pending_confirmations() -> None:
    store1 = SocialActionConfirmationStore(ttl_seconds=60.0, max_pending=32)
    store1.create(
        scope_key="private:222",
        actor_user_id="222",
        action="send_like",
        arguments={"user_id": "111", "times": 1},
    )
    assert len(store1.pending()) == 1
    # 重启 = 新建 store：旧授权全部失效
    store2 = SocialActionConfirmationStore(ttl_seconds=60.0, max_pending=32)
    assert store2.snapshot()["pending"] == [] and store2.snapshot()["total"] == 0


def test_expired_confirmation_rejects() -> None:
    now = [0.0]
    store = SocialActionConfirmationStore(ttl_seconds=1.0, max_pending=32, clock=lambda: now[0])
    item = store.create(
        scope_key="private:222",
        actor_user_id="222",
        action="send_like",
        arguments={"user_id": "111", "times": 1},
    )
    now[0] = 100.0  # 越过 TTL
    outcome = store.consume(
        item.confirmation_id,
        scope_key="private:222",
        actor_user_id="222",
        arguments={"user_id": "111", "times": 1},
        turn_origin=TurnOrigin.USER,
    )
    assert outcome.ok is False and outcome.code == CODE_EXPIRED


# ------------------------------------------------------------- 迁移 + 落账


async def test_social_actions_migration_creates_table_and_records(tmp_path) -> None:
    from app.config.settings import DatabaseConfig
    from app.database.database import Database

    db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 's.db'}"))
    await db.connect()
    try:
        # migration 38 建 social_actions 表
        table = await db.fetchone(
            "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name='social_actions'"
        )
        assert table is not None and table["n"] == 1

        api = FakeApi()
        svc = SocialActionService(api=api, database=db)
        granted = svc.request_like(
            target_user_id="111",
            scope_key="group:999",
            actor_user_id="222",
            turn_origin=TurnOrigin.USER,
        )
        result = await svc.execute_like(
            confirmation_id=granted["confirmation_id"],
            target_user_id="111",
            scope_key="group:999",
            actor_user_id="222",
            turn_origin=TurnOrigin.USER,
        )
        assert result["ok"] is True and result["status"] == "ok"

        rows = await db.fetchall("SELECT * FROM social_actions")
        assert len(rows) == 1
        row = rows[0]
        assert row["action"] == "send_like"
        assert row["confirmation_id"] == granted["confirmation_id"]
        assert row["user_id"] == "222" and row["group_id"] == "999"
        assert row["status"] == "ok" and row["retry_count"] == 0
    finally:
        await db.close()
