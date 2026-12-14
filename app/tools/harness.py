"""Bounded task runner. Plans may suggest actions, but only the broker dispatches."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass

from app.tools.capability import Action, CapabilityBroker, CapabilityDenied, Outcome, Principal
from app.tools.policy import TurnBudget
from app.tools.router import ToolOrchestrator, ToolRouter


@dataclass(frozen=True)
class Limits:
    seconds: float = 12
    calls: int = 3
    units: int = 6

    def __post_init__(self):
        if not 0 < self.seconds <= 60 or type(self.calls) is not int or not 1 <= self.calls <= 5:
            raise ValueError("invalid_harness_budget")
        if type(self.units) is not int or not 1 <= self.units <= 100:
            raise ValueError("invalid_resource_budget")


_DEFAULT_LIMITS = Limits()


class Harness:
    def __init__(self, broker: CapabilityBroker) -> None:
        self.broker = broker
        executor = broker.executor
        self.orchestrator = ToolOrchestrator(
            executor.config,
            broker.registry,
            ToolRouter(executor.config, broker.registry),
            executor,
            executor.policy,
        )

    def plan(
        self,
        principal: Principal,
        goals: Sequence[tuple[str, dict]],
        *,
        limits: Limits = _DEFAULT_LIMITS,
    ) -> Task:
        if not goals or len(goals) > limits.calls:
            raise CapabilityDenied("plan_size_exceeds_budget")
        allowed = self.broker.registry.names()
        actions = []
        for goal, data in goals:
            if not isinstance(goal, str) or not goal.strip() or len(goal) > 512:
                raise CapabilityDenied("invalid_goal")
            name = self.orchestrator.select_capability(goal, allowed)
            if name is None:
                raise CapabilityDenied("goal_has_no_capability")
            actions.append(self.broker.plan(principal, name, data))
        if sum(self.broker.units(action.name) for action in actions) > limits.units:
            raise CapabilityDenied("resource_budget_exceeded")
        return Task(self.broker, principal, tuple(actions), limits)


class Task:
    def __init__(
        self,
        broker: CapabilityBroker,
        principal: Principal,
        actions: tuple[Action, ...],
        limits: Limits,
    ):
        self.broker, self.principal, self.actions, self.limits = broker, principal, actions, limits
        self._deadline = broker.clock() + limits.seconds
        self._budget = TurnBudget(max_calls=limits.calls, max_execution_time=limits.seconds)
        self._pause = False
        self._worker: asyncio.Task | None = None
        self._used = 0
        self._confirmed: list[Outcome] = []
        self.state = "awaiting_authorization"
        self.reason = ""

    def summary(self) -> dict:
        return {
            "state": self.state,
            "reason": self.reason,
            "planned": len(self.actions),
            "confirmed": len(self._confirmed),
            "resource_units": self._used,
        }

    def pause(self) -> None:
        if self.state in ("awaiting_authorization", "running"):
            self._pause = True
            if self._worker is None:
                self.state = "paused"

    def cancel(self) -> None:
        if self.state in ("awaiting_authorization", "running", "paused"):
            if self._worker is not None:
                self._worker.cancel()
            else:
                self.state, self.reason = "cancelled", "cancelled_before_dispatch"

    async def run(self, grants: dict[str, str]) -> dict:
        if self.state != "awaiting_authorization" or self._worker is not None:
            raise CapabilityDenied("task_not_runnable")
        self._worker = asyncio.current_task()
        self.state = "running"
        try:
            for action in self.actions[len(self._confirmed) :]:
                if self._pause:
                    self.state = "paused"
                    break
                if self.broker.clock() >= self._deadline or self._budget.timed_out():
                    self.state, self.reason = "failed", "deadline"
                    break
                token = grants.get(action.id)
                if not token:
                    self.state = "awaiting_authorization"
                    break
                units = self.broker.units(action.name)
                if self._used + units > self.limits.units:
                    self.state, self.reason = "failed", "resource_budget_exceeded"
                    break
                self._used += units
                outcome = await self.broker.execute(
                    self.principal,
                    action,
                    token=token,
                    deadline=self._deadline,
                    budget=self._budget,
                )
                if outcome.status != "confirmed":
                    self.state, self.reason = outcome.status, outcome.reason
                    break
                self._confirmed.append(outcome)
            else:
                self.state = "confirmed"
        except asyncio.CancelledError:
            self.state, self.reason = "cancelled", "check_action_receipt"
            raise
        except (CapabilityDenied, KeyError):
            self.state, self.reason = "failed", "capability_unavailable"
        finally:
            self._worker = None
        return self.summary()

    def resume(self) -> None:
        if self.state != "paused" or self._worker is not None:
            raise CapabilityDenied("task_not_paused")
        self._pause = False
        self.state = "awaiting_authorization"
