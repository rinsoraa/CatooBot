"""BehaviorScheduler: one long-running background tick for all behaviour.

A single task wakes every ``tick_seconds`` and checks activity, state decay and
initiative candidates — never one task per user (spec v0.8 §48). Counters live in
SQLite, so limits survive a restart (spec v0.8 §49). Every step is isolated: one
failing behaviour must not stop the scheduler (spec v0.8 §74).

Since v0.8 this is also the **only** scheduler in the project (spec v0.8 §34): the
persistent world, memory maintenance and agent housekeeping register
:class:`ScheduledJob` entries here instead of spawning loops of their own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

from app.behavior.models import BehaviorEvent, ScheduledJob
from app.config.settings import explicit_core_friends

if TYPE_CHECKING:
    from app.behavior.engine import CharacterBehaviorEngine
    from app.core.bot import Bot

DEFAULT_TICK_SECONDS = 30.0


class BehaviorScheduler:
    def __init__(
        self,
        bot: Bot,
        behavior: CharacterBehaviorEngine,
        tick_seconds: float = DEFAULT_TICK_SECONDS,
        logger: logging.Logger | None = None,
    ) -> None:
        self._bot = bot
        self._behavior = behavior
        self._tick_seconds = max(1.0, tick_seconds)
        self._log = logger or logging.getLogger("CatooBot.Behavior")
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()
        self._jobs: dict[str, ScheduledJob] = {}
        #: job name -> owner ("system" unless a plugin registered it). Used to
        #: release a plugin's jobs without guessing from their names (V35-08 D11).
        self._job_owner: dict[str, str] = {}
        self.ticks = 0
        self.errors = 0
        #: scope -> the rejection reason already reported at INFO; a pass that
        #: keeps being turned down for the same reason is DEBUG noise.
        self._gate_reason_seen: dict[str, str] = {}
        self._delivery_holds: set[str] = set()  # ambiguous sends require review, never replay

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="behavior-scheduler")
        self._log.info(
            "[Behavior] Scheduler started (tick=%ss, initiative=%s)",
            int(self._tick_seconds),
            "on" if self._behavior.initiative.enabled else "off",
        )

    async def stop(self) -> None:
        self._stopping.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
            self._log.info("[Behavior] Scheduler stopped")

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # ------------------------------------------------------------------ loop

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must survive anything
                self.errors += 1
                self._log.exception("[Behavior] Scheduler tick failed, continuing")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._tick_seconds)
            except TimeoutError:
                continue

    async def tick(self) -> None:
        """One behaviour pass. Never raises to the caller."""
        self.ticks += 1
        await self._safe("activity", self._behavior.tick())
        if self._behavior.initiative.enabled:
            await self._safe("initiative", self._initiative_pass())
        # Phase 7A §三十一：LifeIntent 的 bounded check 挂在**同一个** tick 上 ——
        # 不新建循环、不新建计时器；它纯规则、不调模型、不发送任何消息。
        await self._safe("life_intent", self._life_intent_pass())
        # Agent housekeeping rides the existing scheduler (spec v0.8 §103/§104):
        # timeouts and stale tasks only — no personality work here.
        agent = getattr(self._bot, "agent", None)
        if agent is not None and agent.enabled:
            await self._safe("agent_housekeeping", agent.housekeeping())
        await self._run_jobs()

    # ------------------------------------------------------------ job registry

    def register_job(self, job: ScheduledJob, *, owner: str = "system") -> None:
        """Register (or replace) a named background job on this scheduler."""
        self._jobs[job.name] = job
        self._job_owner[job.name] = owner
        self._log.info(
            "[Scheduler] Job registered: %s (every %ss, misfire=%s, owner=%s)",
            job.name,
            int(job.interval_seconds),
            job.misfire_policy,
            owner,
        )

    def unregister_job(self, name: str) -> None:
        self._jobs.pop(name, None)
        self._job_owner.pop(name, None)

    def unregister_jobs_owned_by(self, owner: str) -> list[str]:
        """Drop every job registered by ``owner``; returns the removed names."""
        removed = [name for name, current in self._job_owner.items() if current == owner]
        for name in removed:
            self._jobs.pop(name, None)
            self._job_owner.pop(name, None)
        if removed:
            self._log.info("[Scheduler] released %d job(s) owned by %s", len(removed), owner)
        return removed

    def jobs(self) -> list[ScheduledJob]:
        return list(self._jobs.values())

    def jobs_owned_by(self, owner: str) -> list[str]:
        """Job names registered by ``owner`` (verification / residual reporting)."""
        return [
            name
            for name, current in self._job_owner.items()
            if current == owner and name in self._jobs
        ]

    async def _run_jobs(self) -> None:
        now = time.time()
        day_key = self._day_key()
        for job in list(self._jobs.values()):
            # Snapshot check (V35-08 D15): the loop below awaits, so a job can be
            # unregistered — or replaced by a *different* object under the same
            # name — while an earlier job runs. Comparing identity (not the name)
            # keeps a stale snapshot entry from starting after it was released.
            if self._jobs.get(job.name) is not job:
                continue
            if not job.due(now, day_key):
                continue
            overdue = (now - job.last_run) if job.last_run else 0.0
            if job.misfire_policy == "skip" and overdue > job.interval_seconds * 2:
                # Missed windows are dropped, never stacked (spec v0.8 §33).
                job.last_run = now
                job.detail = "skipped missed window"
                self._log.info("[Scheduler] %s: missed window skipped", job.name)
                continue
            await self._safe(f"job:{job.name}", self._run_job(job, now))

    async def _run_job(self, job: ScheduledJob, now: float) -> None:
        job.last_run = now
        job.runs += 1
        job.runs_today += 1
        try:
            await job.handler()
            job.detail = "ok"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - isolated per job (spec v0.8 §74)
            job.failures += 1
            job.detail = f"{type(exc).__name__}: {exc}"[:200]
            self.errors += 1
            self._log.exception("[Scheduler] Job %s failed", job.name)

    def _day_key(self) -> str:
        return time.strftime("%Y-%m-%d")

    async def _background_budget_ok(self) -> bool:
        """Global daily cap on *background* messages (spec v0.8 §42/§105).

        Background life may happen all day; messaging someone about it is a
        separate, much smaller budget.
        """
        sandbox = getattr(self._bot, "sandbox", None)
        if sandbox is None or not getattr(sandbox, "enabled", False):
            return True
        left = await sandbox.background_budget_left()
        if left <= 0:
            self._log.info(
                "[Initiative] Daily background-message budget spent (%s)",
                self._bot.config.sandbox.max_background_messages_per_day,
            )
            return False
        return True

    async def _world_moment(self) -> tuple[str, str]:
        """A recent shareable life event — surfaced at most once (v2.0)."""
        sandbox = getattr(self._bot, "sandbox", None)
        if sandbox is None or not getattr(sandbox, "enabled", False):
            return "", ""
        try:
            return await sandbox.life_moment()
        except Exception:  # noqa: BLE001 - her life is an optional input
            self._log.debug("[Initiative] Life moment lookup failed", exc_info=True)
            return "", ""

    async def _safe(self, name: str, coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            self.errors += 1
            self._log.exception("[Behavior] %s step failed", name)

    # ------------------------------------------------------------ initiative

    async def _life_intent_pass(self) -> None:
        """Phase 7A：跑一次 LifeIntent check（纯规则；执行层 NONE）。

        §四十八：事件只是 state update —— 这里**不会**因此调模型或发 QQ。
        """
        service = getattr(self._bot, "initiative", None)
        if service is None or not getattr(service, "enabled", False):
            return
        out = await service.check(trigger="scheduled")
        created = list(out.get("created") or ())
        suppressed = list(out.get("suppressed") or ())
        if created or suppressed:
            self._log.info(
                "[World.Initiative] check action=%s created=%d suppressed=%d reason=%s",
                out.get("action", ""),
                len(created),
                len(suppressed),
                out.get("reason", ""),
            )
        else:
            self._log.debug(
                "[World.Initiative] check action=%s reason=%s candidates=%s",
                out.get("action", ""),
                out.get("reason", ""),
                out.get("candidate_count", 0),
            )
        await self._proposal_pass(created)

    async def _proposal_pass(self, intent_ids: list[Any]) -> None:
        """Phase 7C §四/§十一：把**新产生的意图**变成只读提案（执行层 NONE）。

        入参是 7A ``check()`` 给的那串 **intent_id**（它的公开契约是 id 列表），
        所以这里先把 id 换成意图本体再交给提案层 —— 提案层只认对象，不认 id。
        只处理"这次 check 真的新建的意图"（已经挂着的老意图由指纹去重兜住，不重复提案）；
        整段失败只是没有提案 —— 绝不反过来影响意图层或任何任务链。
        """
        if not intent_ids:
            return
        service = getattr(self._bot, "proposals", None)
        if service is None or not getattr(service, "enabled", False):
            return
        intents = await self._resolve_intents(intent_ids)
        if not intents:
            return
        try:
            out = await service.propose_open_intents(intents)
        except Exception:  # noqa: BLE001 - 提案失败不拖垮调度（更不影响任务/活动）
            self._log.exception("[TaskProposal] 提案生成失败（忽略）")
            return
        created = list(out.get("created") or [])
        if created or out.get("merged"):
            self._log.info(
                "[TaskProposal] pass action=%s created=%d merged=%d skipped=%d",
                out.get("action", ""),
                len(created),
                len(out.get("merged") or ()),
                len(out.get("skipped") or ()),
            )
        else:
            self._log.debug(
                "[TaskProposal] pass action=%s skipped=%s",
                out.get("action", ""),
                out.get("skipped", []),
            )
        await self._agent_plan_pass(created)

    async def _agent_plan_pass(self, proposals: list[Any]) -> None:
        """Phase 7D §四：把**新建的 LIFE 提案**变成 AgentPlan（只规划，绝不建 Task）。

        USER 计划在 QQ 入口同建；这里只走 LIFE 那条腿。失败只是没有计划。
        """
        if not proposals:
            return
        plans = getattr(self._bot, "agent_plans", None)
        if plans is None or not callable(getattr(plans, "plan_open_life_proposals", None)):
            return
        try:
            out = await plans.plan_open_life_proposals(proposals)
        except Exception:  # noqa: BLE001 - 计划失败不拖垮调度
            self._log.exception("[AgentPlan] LIFE 规划 pass 失败（忽略）")
            return
        planned = list(out.get("planned") or ())
        if planned:
            self._log.info(
                "[AgentPlan] pass action=%s planned=%d skipped=%d",
                out.get("action", ""),
                len(planned),
                len(out.get("skipped") or ()),
            )
        else:
            self._log.debug(
                "[AgentPlan] pass action=%s skipped=%s",
                out.get("action", ""),
                out.get("skipped", []),
            )

    async def _resolve_intents(self, items: list[Any]) -> list[Any]:
        """intent_id / LifeIntent 混着给都能用（**查不到就跳过，绝不猜**）。"""
        initiative = getattr(self._bot, "initiative", None)
        created = tuple(getattr(initiative, "last_created", ()) or ())
        by_id = {str(getattr(item, "intent_id", "") or ""): item for item in created}
        store = getattr(initiative, "store", None)
        getter = getattr(store, "get", None)
        out: list[Any] = []
        for item in items:
            if not isinstance(item, str):
                out.append(item)  # 已经是对象（测试与直接调用方）
                continue
            found = by_id.get(str(item))
            if found is None and callable(getter):
                try:
                    found = await getter(str(item))
                except Exception:  # noqa: BLE001 - 只读回查失败就当这条不存在
                    found = None
            if found is not None:
                out.append(found)
        return out

    async def _initiative_pass(self) -> None:
        if self._bot.character is None:
            return
        if not await self._background_budget_ok():
            return
        moment_text, moment_event = await self._world_moment()
        self._last_moment_event = moment_event
        relationships = await self._bot.relationships.all()
        for relationship in relationships:
            scope_key = f"private:{relationship.user_id}"
            try:
                is_core = self._is_core_friend(relationship.user_id)
                user_enabled = await self._user_initiative_enabled(relationship.user_id)
                candidates = await self._behavior.initiative.build_candidates(
                    scope_key=scope_key,
                    user_id=relationship.user_id,
                    last_seen=relationship.last_seen,
                    relationship_stage=relationship.stage,
                    world_moment=moment_text,
                    is_core=is_core,
                )
                if not candidates:
                    continue
                for candidate in candidates:
                    await self._behavior.initiative.mark_candidate(scope_key, candidate.reason)
                    gate = await self._behavior.initiative.evaluate(
                        candidate,
                        relationship_stage=relationship.stage,
                        user_enabled=user_enabled,
                        last_seen=relationship.last_seen,
                        is_core=is_core,
                    )
                    if not gate.allowed:
                        changed = self._gate_reason_seen.get(scope_key) != gate.reason
                        self._gate_reason_seen[scope_key] = gate.reason
                        self._log.log(
                            logging.INFO if changed else logging.DEBUG,
                            "[Initiative] Gate rejected: %s (scope=%s)%s",
                            gate.reason,
                            scope_key,
                            "" if changed else " — unchanged, see the first line",
                        )
                        await self._behavior.initiative.mark_skipped(
                            scope_key, gate.reason, gate.detail
                        )
                        continue
                    self._gate_reason_seen.pop(scope_key, None)
                    if await self._send_initiative(scope_key, relationship.user_id, candidate):
                        break  # one proactive message per user per pass
            except Exception:  # noqa: BLE001 - one user must not stop the pass
                self._log.exception("[Initiative] Failed for scope %s", scope_key)

    @staticmethod
    def delivery_hold_key(scope_key: str) -> str:
        return "initiative_delivery_hold:v1:" + scope_key

    async def _hold_transaction(self, callback):
        # Shield the DB-owned task, so cancellation cannot release its transaction lock early.
        task = asyncio.create_task(self._bot.database.run_in_transaction(callback, immediate=True))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(task)
            finally:
                raise

    async def _claim_delivery_hold(self, scope_key: str) -> str | None:
        token = uuid.uuid4().hex
        key = self.delivery_hold_key(scope_key)
        value = json.dumps({"version": 1, "token": token, "state": "REVIEW_REQUIRED"})

        def claim(conn):
            # Absence, corrupt data and old UNKNOWN all block; startup never enrolls.
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if row is None:
                return None
            try:
                grant = json.loads(row[0])
            except (ValueError, TypeError):
                return None
            if (
                not isinstance(grant, dict)
                or grant.get("state") != "ARMED"
                or type(grant.get("version")) is not int
                or grant.get("version") != 1
                or not isinstance(grant.get("token"), str)
                or len(grant["token"]) != 32
                or any(c not in "0123456789abcdef" for c in grant["token"])
            ):
                return None
            conn.execute(
                "UPDATE settings SET value=?,updated_at=? WHERE key=?",
                (value, int(time.time()), key),
            )
            return token

        try:
            return await self._hold_transaction(claim)
        except Exception:  # noqa: BLE001 - absent/unavailable durability never permits a send
            self._log.exception("[Initiative] durable safety latch unavailable; blocked")
            return None

    async def authorize_delivery_scope(
        self,
        scope_key: str,
        *,
        reason: str,
        producers_quiesced: bool = False,
    ) -> bool:
        """Owner-only initial enrollment after reviewing pre-C1 UNKNOWN. No startup caller."""
        from app.continuity.scope import ContinuityScope

        user_id = scope_key.removeprefix("private:")
        if (
            self.running
            or not producers_quiesced
            or not reason.strip()
            or ContinuityScope.resolve(scope_key, user_id, is_group=False) is None
        ):
            return False
        key = self.delivery_hold_key(scope_key)
        value = json.dumps(
            {
                "version": 1,
                "token": uuid.uuid4().hex,
                "state": "ARMED",
                "owner_reason": reason[:400],
            }
        )

        def enroll(conn):
            if conn.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
                return False
            conn.execute(
                "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)",
                (key, value, int(time.time())),
            )
            return True

        try:
            allowed = await self._hold_transaction(enroll)
        except Exception:  # noqa: BLE001
            return False
        if allowed:
            self._delivery_holds.discard(scope_key)
        return bool(allowed)

    async def review_delivery_hold(
        self,
        scope_key: str,
        *,
        expected_token: str,
        reason: str,
        producers_quiesced: bool = False,
    ) -> bool:
        """Explicit owner operation, never called by startup. Stop ALL producers first.

        Authorizes only future candidates, never replays a stored outgoing message.
        Tokens contain no message bodies; corrupt entries require offline owner review.
        """
        if self.running or not producers_quiesced or not expected_token or not reason.strip():
            return False
        key = self.delivery_hold_key(scope_key)

        def release(conn):
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if row is None:
                return False
            try:
                state = json.loads(row[0])
            except (ValueError, TypeError):
                return False
            if (
                not isinstance(state, dict)
                or state.get("token") != expected_token
                or state.get("state") != "REVIEW_REQUIRED"
            ):
                return False
            audit = json.dumps(
                {
                    "reviewed_token": expected_token,
                    "reason": reason[:400],
                    "future_only": True,
                    "reviewed_at": int(time.time()),
                }
            )
            conn.execute(
                "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value=excluded.value,updated_at=excluded.updated_at",
                (key + ":last_review", audit, int(time.time())),
            )
            grant = json.dumps(
                {
                    "version": 1,
                    "token": uuid.uuid4().hex,
                    "state": "ARMED",
                    "owner_reason": reason[:400],
                }
            )
            conn.execute(
                "UPDATE settings SET value=?,updated_at=? WHERE key=? AND value=?",
                (grant, int(time.time()), key, row[0]),
            )
            return True

        try:
            released = await self._hold_transaction(release)
        except Exception:  # noqa: BLE001 - unknown release cannot authorize local sending
            return False
        if released:
            self._delivery_holds.discard(scope_key)
        return bool(released)

    async def _send_initiative(self, scope_key: str, user_id: str, candidate) -> bool:
        if scope_key in self._delivery_holds:
            return False
        from app.continuity.scope import ContinuityScope

        if ContinuityScope.resolve(scope_key, user_id, is_group=False) is None:
            return False
        self._delivery_holds.add(scope_key)
        if await self._claim_delivery_hold(scope_key) is None:
            return False
        bot = self._bot
        message = await bot.character.compose_initiative(
            session_id=scope_key,
            user_id=user_id,
            reason=candidate.reason,
            topic=candidate.topic,
        )
        if not message:
            self._log.info("[Initiative] Empty generation, skipped (scope=%s)", scope_key)
            await self._behavior.initiative.mark_skipped(scope_key, "empty_generation")
            return False

        plan = bot.response_planner.plan_reply(
            message,
            state=await bot.character.states.load(),
            relationship=await bot.relationships.get(user_id),
            time_context=self._behavior.time_context(),
        )
        target = bot.response_delivery.target_for_user(int(user_id))
        from app.conversation.models import DeliveryCancelled

        cancelled = None
        self._delivery_holds.add(scope_key)
        try:
            result = await bot.response_delivery.deliver_result(target, plan)
        except DeliveryCancelled as exc:
            result, cancelled = exc.result, exc
        # Keep the latch across cancellation/uncertain post-write outcomes. This
        # is not a retry queue: owner review is required before process restart.
        sent = result.confirmed_text
        history_ok: bool | None = True
        if sent:
            try:
                history_ok = await bot.ai.conversations.append_assistant_message(scope_key, sent)
            except Exception:  # noqa: BLE001 - a storage failure is not send failure
                history_ok = False
                self._log.exception("[Initiative] sent history UNKNOWN; scope held for review")
        if result.any_confirmed:
            try:
                await bot.behavior.initiative.record_sent(
                    scope_key, sent, reason=candidate.reason, user_id=user_id, topic=candidate.topic
                )
                if result.complete and sent:
                    await self._mark_moment_surfaced(candidate)
            except Exception:  # noqa: BLE001 - ACKed history is retained independently
                history_ok = False
                self._log.exception("[Initiative] confirmed-send bookkeeping UNKNOWN")
        # Intentionally retain even clean success: no ambiguous delete/commit window.
        # Explicit quiesced owner review is the ONLY release (conservative per-attempt gate).
        if history_ok is False:
            self._log.warning("[Initiative] history/bookkeeping UNKNOWN; durable hold retained")
        if cancelled is not None:
            raise cancelled
        if not result.any_confirmed:
            self._log.info("[Initiative] no confirmed delivery to %s", scope_key)
            return False
        self._log.info("[Initiative] confirmed output to %s (status=%s)", scope_key, result.status)
        return True

    async def _mark_moment_surfaced(self, candidate) -> None:
        """A life moment that became a message is never mentioned twice."""
        if getattr(candidate, "reason", "") != "life_event":
            return
        event_id = getattr(self, "_last_moment_event", "")
        if not event_id:
            return
        sandbox = getattr(self._bot, "sandbox", None)
        if sandbox is None or not getattr(sandbox, "enabled", False):
            return
        try:
            await sandbox.note_moment_surfaced(event_id)
        except Exception:  # noqa: BLE001
            self._log.debug("[Initiative] Marking moment surfaced failed", exc_info=True)

    async def _user_initiative_enabled(self, user_id: str) -> bool:
        try:
            row = await self._bot.database.fetchone(
                "SELECT initiative_enabled FROM user_profiles WHERE user_id = ?", (str(user_id),)
            )
        except Exception:  # noqa: BLE001
            return True
        if row is None:
            return True
        return bool(row["initiative_enabled"])

    def _is_core_friend(self, user_id: str) -> bool:
        """Configured core friend? (the same explicit mapping the sandbox uses)."""
        checker = getattr(self._bot, "is_core_friend", None)
        if callable(checker):
            return bool(checker(user_id))
        config = getattr(self._bot, "config", None)
        sandbox_cfg = getattr(config, "sandbox", None)
        if sandbox_cfg is None:
            return False
        return str(user_id) in explicit_core_friends(sandbox_cfg)

    # ---------------------------------------------------------------- audit

    async def snapshot(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "ticks": self.ticks,
            "errors": self.errors,
            "tick_seconds": self._tick_seconds,
            "started_at": getattr(self, "_started_at", None),
        }

    async def record_manual(self, action: str, detail: str = "") -> None:
        await self._behavior.log_event(
            BehaviorEvent(
                type=f"manual_{action}",
                reason="webui",
                detail=detail,
                created_at=int(time.time()),
                status="done",
            )
        )
