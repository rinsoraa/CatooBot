"""Trusted admission, persistent action receipts and scoped experience writes."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal
from uuid import uuid4
from weakref import WeakKeyDictionary

from app.config.settings import ToolsConfig
from app.continuity.scope import ContinuityScope
from app.core.ledger_guard import CAPABILITY_LIMIT, LedgerGuard
from app.database.database import Database
from app.memory.manager import MemoryManager
from app.tools.base import Tool
from app.tools.executor import ToolExecutor
from app.tools.models import ToolCall, ToolContext, ToolResult
from app.tools.policy import ToolPolicy, TurnBudget
from app.tools.registry import ToolRegistry
from app.tools.schema import validate_arguments

_ID = re.compile(r"[a-z][a-z0-9_-]{0,59}")
_INSTALL = re.compile(r"[a-f0-9]{32}")
_AUDIENCE = re.compile(r"(?:desktop:[a-f0-9]{32}|(?:group|private):[1-9][0-9]{0,19})")
_WINDOWS_SID = re.compile(r"S-1-[0-9]+(?:-[0-9]+){1,16}")


class CapabilityDenied(Exception):
    pass


class Principal:
    """An opaque in-process handle issued at a trusted host or transport entry point."""


@dataclass(frozen=True)
class Identity:
    kind: Literal["owner", "desktop", "qq", "plugin", "autonomous"]
    subject: str
    audience: str


class Authority:
    """Verifier passed to the Broker. Only the composition root retains issuers."""

    def __init__(self, resolve=lambda _: None) -> None:
        self.__resolve = resolve

    @classmethod
    def provision(cls) -> tuple[Authority, TrustedIssuers]:
        issued: WeakKeyDictionary[Principal, Identity] = WeakKeyDictionary()
        return cls(issued.get), TrustedIssuers(issued)

    def identity(self, principal: Principal) -> Identity:
        identity = self.__resolve(principal) if isinstance(principal, Principal) else None
        if identity is None:
            raise CapabilityDenied("untrusted_principal")
        return identity


class TrustedIssuers:
    """Only called after OS/transport verification in the trusted Core process."""

    def __init__(self, issued: WeakKeyDictionary) -> None:
        self.__issued = issued

    def desktop(self, installation: str, *, verified_owner: str | None = None) -> Principal:
        if not _INSTALL.fullmatch(installation):
            raise CapabilityDenied("invalid_installation")
        if verified_owner is not None and not _WINDOWS_SID.fullmatch(verified_owner):
            raise CapabilityDenied("invalid_verified_owner")
        return self._issue(
            Identity(
                "owner" if verified_owner else "desktop",
                verified_owner or installation,
                f"desktop:{installation}",
            )
        )

    def qq(self, scope: ContinuityScope) -> Principal:
        if not isinstance(scope, ContinuityScope) or not scope.is_valid():
            raise CapabilityDenied("invalid_qq_scope")
        return self._issue(Identity("qq", scope.user_id, scope.session_id))

    def actor(self, kind: Literal["plugin", "autonomous"], name: str, audience: str) -> Principal:
        if (
            kind not in ("plugin", "autonomous")
            or not _ID.fullmatch(name)
            or not _AUDIENCE.fullmatch(audience)
        ):
            raise CapabilityDenied("invalid_actor")
        return self._issue(Identity(kind, name, audience))

    def _issue(self, identity: Identity) -> Principal:
        result = Principal()
        self.__issued[result] = identity
        return result

    def discard(self, principal: Principal) -> None:
        self.__issued.pop(principal, None)


@dataclass(frozen=True)
class Capability:
    source: str
    effect: Literal["read", "side_effect"]
    units: int
    verify: Callable[[ToolResult], bool]
    experience: str = ""


@dataclass(frozen=True)
class Action:
    id: str
    name: str
    audience: str
    arguments_json: str

    @property
    def digest(self) -> str:
        return sha256(
            json.dumps([self.name, self.audience, self.arguments_json]).encode()
        ).hexdigest()


@dataclass(frozen=True)
class Outcome:
    action: str
    status: Literal["confirmed", "unknown", "failed"]
    reason: str


@dataclass(frozen=True)
class Grant:
    issuer: Principal
    recipient: Principal
    principal: Identity
    name: str
    effect: str
    deadline: float
    action_id: str | None
    digest: str | None
    source: str = "owner_session"


class CapabilityBroker:
    def __init__(
        self,
        db: Database,
        authority: Authority,
        *,
        memory: MemoryManager | None = None,
        character_id: str = "",
        max_actions: int = CAPABILITY_LIMIT,
        clock=time.monotonic,
        guard: LedgerGuard | None = None,
    ) -> None:
        self.db, self.authority, self.memory = db, authority, memory
        self.character_id, self.max_actions, self.clock = character_id, max_actions, clock
        self.guard = guard
        self.registry = ToolRegistry()
        config = ToolsConfig(enabled=True, cache_enabled=False, max_retries=0)
        self.executor = ToolExecutor(config, self.registry, ToolPolicy(config))
        self._installed: set[str] = set()
        self._capabilities: dict[str, Capability] = {}
        self._grants: dict[str, Grant] = {}

    async def open(self) -> None:
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS capability_actions (id TEXT PRIMARY KEY, "
            "digest TEXT NOT NULL,"
            "principal TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT NOT NULL)"
        )
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS capability_audit_v1 (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "action TEXT, tool TEXT, phase TEXT, reason TEXT, actor TEXT, audience TEXT)"
        )

    def _owner(self, owner: Principal) -> Identity:
        actor = self.authority.identity(owner)
        if actor.kind != "owner":
            raise CapabilityDenied("owner_authority_required")
        return actor

    def install(self, owner: Principal, source: str) -> None:
        self._owner(owner)
        if not _ID.fullmatch(source):
            raise CapabilityDenied("invalid_source")
        self._installed.add(source)

    def register(self, owner: Principal, tool: Tool, capability: Capability) -> None:
        self._owner(owner)
        name = tool.metadata.name
        if (
            capability.source not in self._installed
            or not _ID.fullmatch(name)
            or name.startswith("minecraft")
            or capability.effect not in ("read", "side_effect")
            or type(capability.units) is not int
            or capability.units < 1
        ):
            raise CapabilityDenied("registration_denied")
        self.registry.register(tool, owner=capability.source)
        self.registry.enable(name, False)
        self._capabilities[name] = capability

    def enable(self, owner: Principal, name: str, enabled: bool) -> None:
        self._owner(owner)
        if not self.registry.enable(name, enabled):
            raise CapabilityDenied("unknown_capability")
        if not enabled:
            self._grants = {
                token: grant for token, grant in self._grants.items() if grant.name != name
            }

    def unregister(self, owner: Principal, name: str) -> None:
        self.enable(owner, name, False)
        self.registry.unregister(name)
        del self._capabilities[name]

    def units(self, name: str) -> int:
        return self._capabilities[name].units

    def grant(
        self,
        owner: Principal,
        recipient: Principal,
        name: str,
        *,
        ttl: float = 60,
        action: Action | None = None,
    ) -> str:
        issuer, actor = self._owner(owner), self.authority.identity(recipient)
        cap = self._capabilities.get(name)
        if (
            issuer.audience != actor.audience
            or cap is None
            or not self.registry.is_enabled(name)
            or not 0 < ttl <= 300
        ):
            raise CapabilityDenied("grant_scope_denied")
        if cap.effect == "side_effect" and (
            action is None or action.name != name or action.audience != actor.audience
        ):
            raise CapabilityDenied("exact_action_approval_required")
        self._grants = {
            key: grant for key, grant in self._grants.items() if grant.deadline > self.clock()
        }
        if len(self._grants) >= 256:
            raise CapabilityDenied("grant_capacity")
        key = uuid4().hex
        self._grants[key] = Grant(
            owner,
            recipient,
            actor,
            name,
            cap.effect,
            self.clock() + ttl,
            action.id if action else None,
            action.digest if action else None,
        )
        return key

    def revoke(self, owner: Principal, token: str) -> bool:
        issuer = self._owner(owner)
        grant = self._grants.get(token)
        if grant is None or grant.principal.audience != issuer.audience:
            return False
        del self._grants[token]
        return True

    def catalog(self, principal: Principal) -> dict:
        identity = self.authority.identity(principal)
        return {
            "sources": sorted(self._installed),
            "capabilities": [
                {
                    "name": name,
                    "source": cap.source,
                    "effect": cap.effect,
                    "state": "enabled" if self.registry.is_enabled(name) else "registered",
                    "authorization": "owner_session"
                    if any(
                        grant.name == name
                        and grant.principal.audience == identity.audience
                        and (grant.recipient is principal or identity.kind == "owner")
                        and grant.deadline > self.clock()
                        for grant in self._grants.values()
                    )
                    else "none",
                }
                for name, cap in sorted(self._capabilities.items())
            ],
        }

    def plan(self, principal: Principal, name: str, arguments: dict) -> Action:
        actor = self.authority.identity(principal)
        cap = self._capabilities.get(name)
        if cap is None:
            raise CapabilityDenied("unknown_capability")
        if not isinstance(arguments, dict) or validate_arguments(
            self.registry.get(name).metadata.input_schema, arguments
        ):
            raise CapabilityDenied("invalid_arguments")
        try:
            data = json.dumps(arguments, allow_nan=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise CapabilityDenied("invalid_arguments") from exc
        if len(data.encode()) > 4096:
            raise CapabilityDenied("argument_limit")
        return Action(uuid4().hex, name, actor.audience, data)

    async def recent(self, owner: Principal) -> list[dict]:
        identity = self._owner(owner)
        return await self.db.fetchall(
            "SELECT action,tool,phase,reason,actor FROM capability_audit_v1 "
            "WHERE audience=? ORDER BY id DESC LIMIT 60",
            (identity.audience,),
        )

    async def reconcile(self, principal: Principal, action: Action) -> Outcome:
        """Read a saved action receipt for manual recovery. Never reserve or dispatch."""
        actor = self.authority.identity(principal)
        if actor.audience != action.audience:
            raise CapabilityDenied("action_audience_denied")
        binding = self._binding(actor)

        def lookup(conn):
            row = conn.execute(
                "SELECT digest,principal,outcome,reason FROM capability_actions WHERE id=?",
                (action.id,),
            ).fetchone()
            if row is not None and (row[0] != action.digest or row[1] != binding):
                raise CapabilityDenied("action_identity_conflict")
            if self.guard is not None and not self.guard.healthy(conn):
                return Outcome(action.id, "unknown", "receipt_recovery_quarantined")
            return (
                Outcome(action.id, row[2], row[3])
                if row
                else Outcome(action.id, "unknown", "receipt_missing")
            )

        return await self.db.run_in_transaction(lookup)

    @staticmethod
    def _binding(actor: Identity) -> str:
        return sha256(json.dumps([actor.kind, actor.subject, actor.audience]).encode()).hexdigest()

    async def _write(self, callback):
        task = asyncio.create_task(self.db.run_in_transaction(callback, immediate=True))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(task)
            finally:
                raise

    @staticmethod
    def _event(conn, actor: Identity, action: Action, phase: str, reason: str) -> None:
        conn.execute(
            "INSERT INTO capability_audit_v1(action,tool,phase,reason,actor,audience) "
            "VALUES(?,?,?,?,?,?)",
            (action.id, action.name, phase, reason, actor.kind, actor.audience),
        )
        conn.execute(
            "DELETE FROM capability_audit_v1 WHERE id <= (SELECT MAX(id)-600 FROM "
            "capability_audit_v1)"
        )

    def _permit(self, principal: Principal, actor: Identity, action: Action, token: str) -> Grant:
        grant = self._grants.get(token)
        capability = self._capabilities.get(action.name)
        if (
            action.audience != actor.audience
            or grant is None
            or grant.recipient is not principal
            or grant.principal != actor
            or grant.name != action.name
            or grant.deadline <= self.clock()
            or not self.registry.is_enabled(action.name)
            or capability is None
            or grant.effect != capability.effect
            or (
                grant.action_id is not None
                and (grant.action_id != action.id or grant.digest != action.digest)
            )
        ):
            raise CapabilityDenied("execution_grant_required")
        self._owner(grant.issuer)
        self.authority.identity(principal)
        return grant

    async def execute(
        self,
        principal: Principal,
        action: Action,
        *,
        token: str,
        deadline: float,
        budget: TurnBudget,
    ) -> Outcome:
        actor = self.authority.identity(principal)
        if (
            action.audience != actor.audience
            or not _INSTALL.fullmatch(action.id)
            or not _ID.fullmatch(action.name)
        ):
            raise CapabilityDenied("action_audience_denied")
        binding = self._binding(actor)

        def reserve(conn):
            if (
                self.guard is not None
                and self.guard.require_authority
                and not self.guard.healthy(conn)
            ):
                return Outcome(action.id, "failed", "receipt_recovery_quarantined")
            row = conn.execute(
                "SELECT digest,principal,outcome,reason FROM capability_actions WHERE id=?",
                (action.id,),
            ).fetchone()
            if row:
                if row[0] != action.digest or row[1] != binding:
                    raise CapabilityDenied("action_identity_conflict")
                return Outcome(action.id, row[2], row[3])
            self._event(conn, actor, action, "planned", "trusted_catalog")
            try:
                self._permit(principal, actor, action, token)
            except CapabilityDenied:
                self._event(conn, actor, action, "blocked", "execution_grant_required")
                return Outcome(action.id, "failed", "execution_grant_required")
            if (
                conn.execute("SELECT COUNT(*) FROM capability_actions").fetchone()[0]
                >= self.max_actions
            ):
                return Outcome(action.id, "failed", "action_capacity")
            intent = sha256(f"{action.id}:{action.digest}:{binding}".encode()).hexdigest()
            if self.guard is not None and not self.guard.advance(
                conn, ledger="capability", intent=intent
            ):
                return Outcome(action.id, "failed", "receipt_recovery_quarantined")
            conn.execute(
                "INSERT INTO capability_actions VALUES(?,?,?,?,?)",
                (action.id, action.digest, binding, "unknown", "reserved_without_confirmation"),
            )
            self._event(conn, actor, action, "authorized", "owner_session")
            return None

        previous = await self._write(reserve)
        if previous is not None:
            return previous
        capability = self._capabilities.get(action.name)

        def finish(outcome, reason):
            def write(conn):
                conn.execute(
                    "UPDATE capability_actions SET outcome=?,reason=? WHERE id=?",
                    (outcome, reason, action.id),
                )
                self._event(conn, actor, action, outcome, reason)

            return self._write(write)

        def check():
            grant = self._permit(principal, actor, action, token)
            if deadline <= self.clock() or budget.remaining() <= 0 or budget.timed_out():
                raise CapabilityDenied("budget_exhausted")
            return grant

        try:
            check()
            await self._write(
                lambda conn: self._event(conn, actor, action, "executing", "dispatch")
            )
            grant = check()
        except CapabilityDenied as error:
            await finish("failed", str(error))
            return Outcome(action.id, "failed", str(error))
        dispatched = False

        def dispatch():
            nonlocal dispatched
            try:
                self._permit(principal, actor, action, token)
            except CapabilityDenied:
                return False
            if (
                capability is None
                or self._capabilities.get(action.name) is not capability
                or self.clock() >= deadline
                or budget.timed_out()
            ):
                return False
            if capability.effect == "side_effect":
                del self._grants[token]
            dispatched = True
            return True

        def unknown():
            return dispatched and capability is not None and capability.effect == "side_effect"

        try:
            async with asyncio.timeout(max(0, min(deadline, grant.deadline) - self.clock())):
                result = await self.executor.execute(
                    ToolCall(
                        name=action.name,
                        arguments=json.loads(action.arguments_json),
                        reason="capability_broker",
                    ),
                    ToolContext(session_id=actor.audience, user_id=actor.subject),
                    budget,
                    dispatch_check=dispatch,
                )
            confirmed = bool(
                dispatched
                and result.success
                and capability is not None
                and capability.verify(result)
            )
            reason = (
                "verified_result" if confirmed else (result.error_type or "verification_failed")
            )
        except asyncio.CancelledError:
            await finish("unknown" if unknown() else "failed", "cancelled")
            raise
        except TimeoutError:
            confirmed, reason = False, "deadline"
        except Exception:
            confirmed, reason = False, "executor_error"
        status: Literal["confirmed", "unknown", "failed"] = (
            "confirmed" if confirmed else ("unknown" if unknown() else "failed")
        )
        if not _ID.fullmatch(reason):
            reason = "execution_failed"
        await finish(status, reason)
        if (
            confirmed
            and capability is not None
            and capability.experience
            and self.memory is not None
            and actor.audience.startswith("desktop:")
        ):
            await self._remember(actor, action, capability)
        return Outcome(action.id, status, reason)

    async def _remember(self, actor: Identity, action: Action, capability: Capability) -> None:
        memory = self.memory
        if memory is None:
            return
        try:
            stored = await memory.remember(
                "desktop",
                actor.audience.split(":", 1)[1],
                capability.experience,
                category="event",
                layer="episodic",
                source="system",
                confidence=1.0,
                character_id=self.character_id,
                dedupe_key=f"capability:{action.id}",
                provenance={
                    "domain": "capability",
                    "action": action.id,
                    "tool": action.name,
                    "source": capability.source,
                    "verification": "confirmed",
                },
            )
            if stored is not None:
                return
        except Exception:
            pass
        await self._write(
            lambda conn: self._event(conn, actor, action, "memory_failed", "write_unavailable")
        )
