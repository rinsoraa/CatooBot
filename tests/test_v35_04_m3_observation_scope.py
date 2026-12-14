"""V35-04 M3：social observation 的受众与指纹，让日志面与 DB 面可交叉。

背景（为什么这几条断言必须存在）：

* Life §12（2026-11-03）定死了受众口径：``derived ⊆ audience = source``，
  ``audience_scope`` 形如 ``group:<group_id>``，**话题名不是受众**。
* M2 双面门原来停在“日志面有命中、DB 面无可交叉字段”。Chief 的裁定是最小改动：
  在 ``social_observations.detail`` 里**纯追加** ``scope_hash`` / ``audience_scope`` /
  ``topic_label``，不动表结构、不做迁移。

所以本文件守三件事：

1. **单一真值**：``scope_hash`` 只在 ``GroupObserver._model_decision`` 里算一次，
   日志行与 DB 行引用同一个字符串。两侧各算一次就会在 prompt 组装改动时静默错位，
   而错位正是“可交叉”唯一要防的失效模式。
2. **不伪造**：规则回退（没有模型调用、没有 prompt）落 ``""``，与“交叉失败”区分开。
3. **纯追加**：``detail`` 原有的 ``scores`` / ``response_goal`` 一个不少。
"""

from __future__ import annotations

import json
import logging
import re

from app.ai.models import AIResponse
from app.config.settings import SocialConfig
from app.social.models import GroupMessage
from app.social.observer import GroupObserver, audience_scope_for

SCOPE_HASH_RE = re.compile(r"scope_hash=([0-9a-f]{16})")


def msg(group: str, mid: str, user: str, content: str) -> GroupMessage:
    return GroupMessage(
        message_id=mid,
        group_id=group,
        user_id=user,
        nickname=f"用户{user}",
        timestamp=0.0,
        content=content,
        is_bot_message=False,
    )


class FakeEngine:
    """只替换 engine.chat()：日志行发生在调用模型之前，返回值不影响它。"""

    def __init__(self, response=None, error=None) -> None:
        self.enabled = True
        self._response = response
        self._error = error
        self.last_request = None

    async def chat(self, request):
        self.last_request = request
        if self._error is not None:
            raise self._error
        return self._response


class FakeRelevance:
    def __init__(self, scores) -> None:
        self._scores = scores

    async def evaluate(self, *, messages, topic, interests, activity_text, focus):
        return self._scores


def _observer_call_records(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "CatooBot.Social" and "observer call purpose=social_observer" in r.getMessage()
    ]


def _bot_and_social(tmp_path):
    from tests.conftest import FakeAdapter, make_bot

    bot = make_bot(tmp_path, FakeAdapter())
    return bot, bot.social


async def _detail_of_single_row(bot) -> dict:
    row = await bot.database.fetchone(
        "SELECT detail FROM social_observations ORDER BY created_at DESC LIMIT 1"
    )
    assert row is not None, "观察记录没有落库"
    return json.loads(row["detail"])


class TestScopeHashSingleSource:
    async def test_db_hash_equals_logged_hash(self, tmp_path, caplog) -> None:
        """核心断言：日志行里的 hash 与落库的 hash 逐字符相等（同一份输入指纹）。"""
        engine = FakeEngine(
            response=AIResponse(
                content=(
                    '{"decision":"observe","reason_code":"topic_interest",'
                    '"confidence":0.4,"topic":"一起打游戏"}'
                )
            )
        )
        observer = GroupObserver(config=SocialConfig(), engine=engine)
        batch = [msg("g-m3", "1", "u1", "今晚开黑吗"), msg("g-m3", "2", "u2", "来来来")]

        with caplog.at_level(logging.INFO, logger="CatooBot.Social"):
            decision = await observer.observe(
                group_id="g-m3",
                batch=batch,
                recent_context=[],
                character_block="（角色块）",
                topic="一起打游戏",
            )

        records = _observer_call_records(caplog)
        assert len(records) == 1, f"期望恰好一条观察者日志行，实际 {len(records)}"
        match = SCOPE_HASH_RE.search(records[0].getMessage())
        assert match is not None, records[0].getMessage()
        logged_hash = match.group(1)

        assert decision.scope_hash == logged_hash
        assert len(logged_hash) == 16

        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()
        await social._record_observation("g-m3", batch, decision, "一起打游戏")  # noqa: SLF001
        detail = await _detail_of_single_row(bot)

        assert detail["scope_hash"] == logged_hash, "DB 面的哈希与日志行不一致 → 不可交叉"
        await bot.database.close()

    async def test_audience_is_the_group_not_the_topic(self, tmp_path) -> None:
        """Life §12：``audience_scope`` 必须是 ``group:<id>``，话题名不得混进来。"""
        engine = FakeEngine(
            response=AIResponse(content='{"decision":"ignore","reason_code":"no_relevance"}')
        )
        observer = GroupObserver(config=SocialConfig(), engine=engine)
        topic = "聊周末去哪玩"
        decision = await observer.observe(
            group_id="100001",
            batch=[msg("100001", "1", "u1", "周末去哪")],
            recent_context=[],
            character_block="",
            topic=topic,
        )
        assert decision.audience_scope == "group:100001"
        assert decision.audience_scope != topic
        assert decision.audience_scope == audience_scope_for(100001)

        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()
        await social._record_observation(
            "100001", [msg("100001", "1", "u1", "周末去哪")], decision, topic
        )  # noqa: SLF001
        detail = await _detail_of_single_row(bot)

        assert detail["audience_scope"] == "group:100001"
        assert detail["topic_label"] == topic[:40]
        await bot.database.close()


class TestRulePathDoesNotFake:
    async def test_rule_fallback_records_empty_hash_and_real_audience(self, tmp_path) -> None:
        """没有模型调用 → 没有可交叉的日志行，落空串；受众仍然照实写。"""
        from app.social.models import RelevanceScores

        observer = GroupObserver(
            config=SocialConfig(), relevance=FakeRelevance(RelevanceScores(topic_relevance=0.2))
        )
        batch = [msg("g-rule", "1", "u1", "随便聊聊")]
        decision = await observer.observe(
            group_id="g-rule",
            batch=batch,
            recent_context=[],
            character_block="",
            topic="闲聊",
        )
        assert decision.scope_hash == ""
        assert decision.audience_scope == "group:g-rule"
        # 空白必须带具名原因（Life §12.7 / R-ABSENT-REASON）：没有 prompt 才留空。
        assert decision.scope_hash_absent_reason == "rule_fallback_no_prompt"

        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()
        await social._record_observation("g-rule", batch, decision, "闲聊")  # noqa: SLF001
        detail = await _detail_of_single_row(bot)
        assert detail["scope_hash"] == ""
        assert detail["scope_hash_absent_reason"] == "rule_fallback_no_prompt"
        assert detail["audience_scope"] == "group:g-rule"
        await bot.database.close()


class TestFailedModelCallKeepsLogRowPaired:
    """模型失败/输出不可解析时：日志行已经写出去了，DB 行必须能与之配对。

    否则会出现“日志有一行、DB 没有对应行”的错配，而 M2 交叉的正是这两面。
    这类行的 ``scope_hash_absent_reason`` 必须为空 —— 指纹不是缺失，是来自失败的那次调用。
    """

    async def _run(self, tmp_path, caplog, engine):
        observer = GroupObserver(config=SocialConfig(), engine=engine)
        batch = [msg("g-fb", "1", "u1", "在吗")]
        with caplog.at_level(logging.INFO, logger="CatooBot.Social"):
            decision = await observer.observe(
                group_id="g-fb",
                batch=batch,
                recent_context=[],
                character_block="（角色块）",
                topic="闲聊",
            )
        records = _observer_call_records(caplog)
        assert len(records) == 1, "失败路径也必须已经写出日志行"
        logged_hash = SCOPE_HASH_RE.search(records[0].getMessage()).group(1)
        return decision, logged_hash, batch

    async def test_ai_error_fallback_carries_the_logged_hash(self, tmp_path, caplog) -> None:
        from app.ai.errors import AIError

        engine = FakeEngine(error=AIError("provider down"))
        decision, logged_hash, batch = await self._run(tmp_path, caplog, engine)
        assert decision.scope_hash == logged_hash, "日志行与 DB 行配不上 → 交叉会误报缺行"
        assert decision.scope_hash_absent_reason == ""

        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()
        await social._record_observation("g-fb", batch, decision, "闲聊")  # noqa: SLF001
        detail = await _detail_of_single_row(bot)
        assert detail["scope_hash"] == logged_hash
        assert detail["scope_hash_absent_reason"] == ""
        await bot.database.close()

    async def test_unparsed_output_fallback_carries_the_logged_hash(self, tmp_path, caplog) -> None:
        engine = FakeEngine(response=AIResponse(content="抱歉，我判断不了"))
        decision, logged_hash, batch = await self._run(tmp_path, caplog, engine)
        assert decision.scope_hash == logged_hash
        assert decision.scope_hash_absent_reason == ""

        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()
        await social._record_observation("g-fb", batch, decision, "闲聊")  # noqa: SLF001
        detail = await _detail_of_single_row(bot)
        assert detail["scope_hash"] == logged_hash
        await bot.database.close()


class TestObserveEndToEnd:
    async def test_one_observe_call_produces_both_faces(self, tmp_path, caplog) -> None:
        """一次真实的 ``_observe``：同一个 ``scope_hash`` 必须同时出现在日志行与 DB 行。

        这是 M2 复跑（m2-gate-v4）所依赖的链路本身，不是它的替代：
        断言的是“产品代码把同一个值送到两面”，而不是“两面各自能算出一个值”。
        """
        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()
        # 只替换 engine.chat()：真观察者、真 config、真 logger，唯一被替换的是模型调用。
        social.observer._engine = FakeEngine(  # noqa: SLF001 - 测试替身
            response=AIResponse(
                content=(
                    '{"decision":"observe","reason_code":"topic_interest",'
                    '"confidence":0.3,"topic":"开黑"}'
                )
            )
        )
        batch = [msg("g-e2e", "1", "u1", "今晚开黑吗")]

        with caplog.at_level(logging.INFO, logger="CatooBot.Social"):
            decision = await social._observe("g-e2e", batch)  # noqa: SLF001

        records = _observer_call_records(caplog)
        assert len(records) == 1, "一次观察应当恰好一条日志行"
        match = SCOPE_HASH_RE.search(records[0].getMessage())
        assert match is not None, records[0].getMessage()
        logged_hash = match.group(1)

        detail = await _detail_of_single_row(bot)
        assert decision.scope_hash == logged_hash
        assert detail["scope_hash"] == logged_hash, "日志面与 DB 面无法交叉 → M2 第三条不可能过"
        assert detail["audience_scope"] == "group:g-e2e"
        await bot.database.close()


class TestUnpersistedRowsStayPairable:
    """不变式（Chief 2026-11-03）：两面同指纹，或两面同标无指纹 + 具名原因。

    “没有 DB 行”本身必须带着同一个指纹进日志，否则读日志的人会把那一行当成漏行。
    """

    async def test_no_database_logs_the_same_hash_and_says_so(self, tmp_path, caplog) -> None:
        from app.social.models import ParticipationDecision, RelevanceScores

        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()
        social._db = None  # noqa: SLF001 - 模拟“没有数据库”的组装
        decision = ParticipationDecision(
            decision="observe",
            reason_code="topic_interest",
            scores=RelevanceScores(),
            scope_hash="0123456789abcdef",
            audience_scope="group:g-nodb",
        )
        with caplog.at_level(logging.WARNING, logger="CatooBot.Social"):
            await social._record_observation(
                "g-nodb", [msg("g-nodb", "1", "u1", "在吗")], decision, "闲聊"
            )  # noqa: SLF001

        messages = [r.getMessage() for r in caplog.records]
        assert any("not persisted" in m for m in messages), messages
        assert any("0123456789abcdef" in m for m in messages), "未落库日志必须带同一个指纹"
        assert any("group:g-nodb" in m for m in messages)
        await bot.database.close()

    async def test_write_failure_logs_the_same_hash(self, tmp_path, caplog) -> None:
        from app.social.models import ParticipationDecision, RelevanceScores

        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()

        async def boom(*args, **kwargs):
            raise RuntimeError("disk full")

        bot.database.execute = boom  # 实例属性遮蔽，模拟写入失败
        decision = ParticipationDecision(
            decision="observe",
            reason_code="topic_interest",
            scores=RelevanceScores(),
            scope_hash="fedcba9876543210",
            audience_scope="group:g-fail",
        )
        with caplog.at_level(logging.WARNING, logger="CatooBot.Social"):
            await social._record_observation(
                "g-fail", [msg("g-fail", "1", "u1", "在吗")], decision, "闲聊"
            )  # noqa: SLF001

        failed = [r for r in caplog.records if "failed to record observation" in r.getMessage()]
        assert len(failed) == 1, [r.getMessage() for r in caplog.records]
        assert "fedcba9876543210" in failed[0].getMessage()
        assert failed[0].exc_info is not None, "写入失败必须保留异常栈"
        await bot.database.close()


class TestDetailIsPureAddition:
    async def test_old_keys_survive(self, tmp_path) -> None:
        """所谓“纯追加”：``scores`` / ``response_goal`` 一个不少，只多四个键。"""
        from app.social.models import ParticipationDecision, RelevanceScores

        bot, social = _bot_and_social(tmp_path)
        await bot.database.connect()
        await social._record_observation(  # noqa: SLF001
            "g5",
            [msg("g5", "1", "a", "你好")],
            ParticipationDecision(
                decision="ignore",
                reason_code="no_relevance",
                scores=RelevanceScores(),
                response_goal="",
            ),
            "闲聊",
        )
        detail = await _detail_of_single_row(bot)
        assert set(detail) == {
            "scores",
            "response_goal",
            "scope_hash",
            "scope_hash_absent_reason",
            "audience_scope",
            "topic_label",
        }
        assert set(detail["scores"]) == {
            "topic_relevance",
            "character_relevance",
            "conversation_relevance",
            "social_fit",
            "contribution_value",
        }
        await bot.database.close()
