"""D2-05 Core entry point for the isolated desktop candidate. No network listener."""

from __future__ import annotations

import asyncio
import ctypes
import hmac
import json
import logging
import os
import re
import secrets
import selectors
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import httpx
from pydantic import ValidationError

from app.ai.errors import AIError
from app.ai.model_registry import ModelRegistry, ProviderRegistration, RegistryConfig, RegistryError
from app.ai.models import ChatMessage
from app.character.role_context import (
    CultureBank,
    DesktopAudience,
)
from app.config.settings import ConversationD2Config
from app.core.integrated import IntegratedCore
from app.core.ledger_guard import DESKTOP_LIMIT, durable_write
from app.onebot_status_probe import OneBotStatusProbe
from app.tools.base import Tool
from app.tools.capability import Capability, Principal
from app.tools.models import ToolMetadata, ToolResult

VERSION = 1
FRAME_LIMIT = 160_000
_ID = re.compile(r"[0-9a-f]{32}")
_STAMP = re.compile(r"S-1-[0-9]+(?:-[0-9]+){1,16}")
_OWNER_BASE = {
    "read",
    "service.stop",
    "model.write",
    "learning.write",
    "memory.write",
    "chat",
    "capability.audit",
    "ledger.audit",
}
_METHODS = {
    "status": ("read", ()),
    "onebot.status.probe": ("read", ("port", "token")),
    "logs.subscribe": ("read", ("after",)),
    "capabilities.snapshot": ("read", ()),
    "ledger.status": ("read", ()),
    "ledger.reconcile": ("ledger.audit", ()),
    "models.get": ("read", ()),
    "models.discover": ("read", ("name", "provider")),
    "models.preview": ("read", ("draft", "generation")),
    "models.apply": ("model.write", ("draft", "generation", "preview")),
    "models.rollback": ("model.write", ("generation",)),
    "role.get": ("read", ()),
    "life.get": ("read", ()),
    "personal.get": ("read", ("section",)),
    "style.save": ("learning.write", ("samples",)),
    "memory.add": ("memory.write", ("text",)),
    "learning.approve": ("learning.write", ("candidate",)),
    "learning.revoke": ("learning.write", ("candidate",)),
    "chat.history": ("chat", ()),
    "chat.send": ("chat", ("text",)),
    "core.stop": ("service.stop", ()),
}
_DURABLE = {
    "models.apply",
    "models.rollback",
    "learning.approve",
    "learning.revoke",
    "memory.add",
    "style.save",
    "chat.send",
    "core.stop",
}
_STYLE = [{"id": "studio-daily", "scene": "daily", "text": "嗯，我在。", "length_hint": "short"}]
_CANON = "你是罐头。本安装使用合成桌面设定。只回答当前桌面消息。"
_REGISTRY_EXAMPLE = {
    "schema_version": 1,
    "providers": {
        "fixture": {
            "base_url": "https://fixture.invalid/v1",
            "credential_ref": "CTB_MODEL_FIXTURE",
            "privacy": ["private"],
            "enabled": True,
        }
    },
    "models": {
        "desktop-chat": {
            "provider": "fixture",
            "remote_id": "fixture-chat",
            "enabled": True,
            "capabilities": [{"capability": "text", "source": "manual"}],
            "attempt_ceiling_microusd": 0,
        }
    },
    "roles": {"chat": {"models": ["desktop-chat"], "budget_microusd": 0}},
}

_OWNER_CREDENTIAL = "CTB_MODEL_OWNER_DESKTOP"


def _owner_registry() -> dict | None:
    if not os.environ.get(_OWNER_CREDENTIAL):
        return None
    provider = ProviderRegistration(
        base_url=os.environ["CTB_OWNER_MODEL_URL"],
        credential_ref=_OWNER_CREDENTIAL,
        privacy=("private",),
    )
    budget = int(os.environ["CTB_OWNER_MODEL_BUDGET"])
    if not 0 < budget <= 1_000_000:
        raise BridgeError("invalid_owner_model_budget")
    os.environ["CTB_D2_PROVIDER_CREDENTIAL_BINDINGS"] = json.dumps(
        {_OWNER_CREDENTIAL: provider.base_url}
    )
    return {
        "schema_version": 1,
        "providers": {"owner": provider.model_dump(mode="json")},
        "models": {
            "desktop-chat": {
                "provider": "owner",
                "remote_id": os.environ["CTB_OWNER_MODEL_ID"],
                "enabled": True,
                "capabilities": [{"capability": "text", "source": "manual"}],
                "attempt_ceiling_microusd": budget,
                "max_output_tokens": 1024,
            }
        },
        "roles": {"chat": {"models": ["desktop-chat"], "budget_microusd": budget}},
    }


class BridgeError(Exception):
    pass


class _BackendLogTap(logging.Handler):
    """Project backend emissions with fixed, private-safe fields."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.pending: deque[dict[str, str]] = deque(maxlen=64)

    def emit(self, record):
        component = next(
            (
                name
                for name in ("Sandbox", "AI", "Database", "Memory", "Character", "Plugins")
                if name.lower() in record.name.lower()
            ),
            "Core",
        )
        if record.levelno < logging.WARNING and not record.name.startswith(("CatooBot", "app.")):
            return
        severity = (
            "error"
            if record.levelno >= logging.ERROR
            else "warning"
            if record.levelno >= logging.WARNING
            else "info"
        )
        self.pending.append({"component": component, "severity": severity})


class _PipeSelector(selectors.SelectSelector):
    """Stdio fixture uses threads and timers. It never needs network readiness."""

    def __init__(self) -> None:
        super().__init__()
        self.wakeup = threading.Event()

    def select(self, timeout=None):
        if self.get_map():
            raise BridgeError("socket_io_unavailable_in_candidate")
        self.wakeup.wait(timeout)
        self.wakeup.clear()
        return []


class _PipeLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self._wake_selector = _PipeSelector()
        super().__init__(self._wake_selector)

    def _make_self_pipe(self) -> None:
        pass

    def _close_self_pipe(self) -> None:
        pass

    def _write_to_self(self) -> None:
        self._wake_selector.wakeup.set()


@dataclass(frozen=True)
class Session:
    token: str
    owner: str
    installation: str
    grants: frozenset[str]
    until: float
    principal: Principal


class _DesktopReadCapability(Tool):
    metadata = ToolMetadata(
        name="desktop_status",
        description="读取隔离工作台状态。",
        keywords=["工作台状态"],
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )

    async def execute(self, arguments, context):
        return ToolResult(tool_name=self.name, data={"state": "ready"})


def windows_sid() -> str:
    """Read the current Windows process token, without shell calls or environment claims."""
    if sys.platform != "win32":
        raise BridgeError("windows_only")
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel.LocalFree.restype = wintypes.HLOCAL
    advapi.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    token, needed = wintypes.HANDLE(), wintypes.DWORD()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise OSError("windows_token_failed")
    try:
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise OSError("windows_user_failed")
        data = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, data, needed.value, ctypes.byref(needed)):
            raise OSError("windows_user_failed")
        address = ctypes.cast(data, ctypes.POINTER(ctypes.c_void_p))[0]
        text = ctypes.c_wchar_p()
        if not advapi.ConvertSidToStringSidW(address, ctypes.byref(text)):
            raise OSError("windows_sid_failed")
        try:
            return text.value or ""
        finally:
            kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        kernel.CloseHandle(token)


def _mock_model(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/models"):
        return httpx.Response(
            200, json={"data": [{"id": "fixture-chat"}, {"id": "fixture-alternate"}]}
        )
    if request.url.path.endswith("/chat/completions"):
        body = json.loads(request.content)
        text = "我在这里。这条回复来自本机隔离会话。"
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"message": {"content": text}}],
                "usage": {"prompt_tokens": 24, "completion_tokens": 16, "total_tokens": 40},
            },
        )
    return httpx.Response(400, json={"error": {"code": "unsupported_fixture_route"}})


class DesktopCore:
    """The daemon owns the protocol, grants, history, and durable operation receipts."""

    def __init__(
        self,
        directory: Path,
        installation: str,
        owner: str,
        proof: str,
        *,
        grants: frozenset[str] = frozenset(_OWNER_BASE),
        clock=time.monotonic,
        role_config: ConversationD2Config | None = None,
        witness=None,
        owner_registry: dict | None = None,
    ) -> None:
        if not _ID.fullmatch(installation) or not _STAMP.fullmatch(owner) or not proof:
            raise BridgeError("invalid_installation")
        if (
            witness is not None
            and witness.require_authority
            and witness.installation != installation
        ):
            raise BridgeError("receipt_authority_installation_mismatch")
        self.installation, self.owner, self._proof = installation, owner, proof
        self.grants, self.clock = grants, clock
        self.session: Session | None = None
        self._preview: tuple[str, str, str] | None = None
        self.stopping = False
        self.backend_logs = _BackendLogTap()
        self.onebot_status = OneBotStatusProbe()
        self.role_config = role_config or ConversationD2Config()
        self.style_path = directory / "style-samples-v1.json"
        if self.style_path.is_file() and self.style_path.stat().st_size <= 32768:
            loaded = ConversationD2Config(style_samples=json.loads(self.style_path.read_bytes()))
            self.role_config = self.role_config.model_copy(
                update={"style_samples": loaded.style_samples}
            )
        if not self.role_config.style_samples:
            samples = ConversationD2Config.model_validate({"style_samples": _STYLE}).style_samples
            self.role_config = self.role_config.model_copy(update={"style_samples": samples})
        self.owner_registry = owner_registry
        registry_path = directory / "models-v1.json"
        if owner_registry is None:
            self.registry = ModelRegistry(
                registry_path,
                transport=httpx.MockTransport(_mock_model),
                resolve_secret=lambda ref: "fixture-key" if ref == "CTB_MODEL_FIXTURE" else None,
            )
        else:
            self.registry = ModelRegistry(registry_path)
        self.core = IntegratedCore(
            directory,
            self.registry,
            self.role_config,
            persona_prompt=_CANON
            if owner_registry is None
            else "你是罐头。以自然、简洁的中文与用户交流。",
            witness=witness,
        )
        bot = self.core.bot
        self.db, self.engine, self.expressions = bot.database, bot.ai, bot.expression_store
        self.culture = bot.culture_bank or CultureBank(
            self.db, self.expressions, None, owners=lambda: ()
        )
        self.character, self.authority, self.broker = (
            self.core.character,
            self.core.authority,
            self.core.broker,
        )
        self.candidate = ""
        self._dispatch_lock = asyncio.Lock()

    async def open(self) -> None:
        logging.getLogger().addHandler(self.backend_logs)
        await self.core.open()
        await self.broker.open()
        owner = self.core.desktop_principal(self.installation, os_verified_owner=self.owner)
        self.broker.install(owner, "desktop")
        self.broker.register(
            owner,
            _DesktopReadCapability(),
            Capability(
                "desktop",
                "read",
                1,
                lambda result: result.data == {"state": "ready"},
            ),
        )
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS desktop_operations "
            "(id TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT)"
        )
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS desktop_events "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, event TEXT, detail TEXT)"
        )
        await self.db.execute(
            "CREATE TABLE IF NOT EXISTS desktop_chat "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, audience TEXT, role TEXT, body TEXT)"
        )
        if not self.core.ledger_open:
            return
        generation, current = self.registry.snapshot()
        if generation == 0:
            self.registry.apply(self.owner_registry or _REGISTRY_EXAMPLE, expected_generation=0)
        elif self.owner_registry is not None and current != RegistryConfig.model_validate(
            self.owner_registry
        ):
            raise BridgeError("owner_model_profile_changed")
        await self._event(
            "service",
            {
                "phase": "core_started",
                "mode": "owner" if self.owner_registry is not None else "fixture",
                "generation": self.registry.generation,
            },
        )
        if self.owner_registry is not None:
            return
        async with asyncio.timeout(5):
            if not await self.expressions.active_patterns("group:456"):
                await self.expressions.learn(
                    scope_key="group:456",
                    pattern="星灯亮啦",
                    kind="phrase",
                    user_id="201",
                    message_id="301",
                    text="星灯亮啦",
                    now=int(time.time()),
                )
            patterns = await self.expressions.active_patterns("group:456")
            self.candidate = str(patterns[0].id) if patterns else ""

    async def close(self) -> None:
        logging.getLogger().removeHandler(self.backend_logs)
        await self.core.close()

    async def _event(self, name: str, detail: str | dict) -> None:
        if isinstance(detail, dict):
            detail = json.dumps(detail, separators=(",", ":"))
        await self.db.execute(
            "INSERT INTO desktop_events(at,event,detail) VALUES(?,?,?)",
            (int(time.time()), name, detail),
        )
        await self.db.execute(
            "DELETE FROM desktop_events WHERE id <= (SELECT MAX(id)-256 FROM desktop_events)"
        )

    def _hello(self, params: dict) -> dict:
        if (
            set(params) != {"installation", "proof"}
            or params["installation"] != self.installation
            or not isinstance(params["proof"], str)
            or not secrets.compare_digest(self._proof.encode(), params["proof"].encode())
        ):
            raise BridgeError("authentication_failed")
        if self.session is not None:
            self.core.discard_principal(self.session.principal)
        principal = self.core.desktop_principal(
            self.installation,
            os_verified_owner=self.owner if "capability.audit" in self.grants else None,
        )
        self.session = Session(
            secrets.token_hex(32),
            self.owner,
            self.installation,
            self.grants,
            self.clock() + 300,
            principal,
        )
        self._preview = None
        return {
            "api": VERSION,
            "mode": "isolated",
            "token": self.session.token,
            "capabilities": sorted(self.grants),
            "installation": self.installation,
        }

    def _authenticate(self, token: object, grant: str) -> Session:
        session = self.session
        if (
            session is None
            or not isinstance(token, str)
            or self.clock() >= session.until
            or not hmac.compare_digest(session.token.encode(), token.encode())
        ):
            raise BridgeError("authentication_failed")
        if grant not in session.grants:
            raise BridgeError("permission_denied")
        return session

    async def handle(self, call: object) -> dict:
        async with self._dispatch_lock:
            return await self._handle(call)

    async def _handle(self, call: object) -> dict:
        request_id = ""
        try:
            if not isinstance(call, dict) or set(call) - {"v", "id", "method", "params", "token"}:
                raise BridgeError("invalid_envelope")
            supplied_id, params, method = call.get("id"), call.get("params"), call.get("method")
            if not isinstance(supplied_id, str) or not _ID.fullmatch(supplied_id):
                raise BridgeError("invalid_request_id")
            request_id = supplied_id
            if type(call.get("v")) is not int or call["v"] != VERSION:
                raise BridgeError("incompatible_version")
            if not isinstance(method, str) or not isinstance(params, dict):
                raise BridgeError("invalid_request")
            if method == "hello":
                return {"id": request_id, "ok": True, "result": self._hello(params)}
            if method not in _METHODS:
                raise BridgeError("unknown_operation")
            grant, keys = _METHODS[method]
            session = self._authenticate(call.get("token"), grant)
            if set(params) != set(keys):
                raise BridgeError("invalid_parameters")
            if method not in _DURABLE or method == "core.stop":
                return await self._execute(request_id, method, params, session)
            digest = sha256(
                json.dumps(
                    [session.installation, method, params], sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()

            def reserve(conn):
                if self.core.guard.require_authority and not self.core.guard.healthy(conn):
                    raise BridgeError("receipt_recovery_quarantined")
                row = conn.execute(
                    "SELECT digest,receipt FROM desktop_operations WHERE id=?", (request_id,)
                ).fetchone()
                if row:
                    if row[0] != digest:
                        raise BridgeError("operation_id_conflict")
                    if row[1] is None:
                        raise BridgeError("operation_unknown")
                    return {**json.loads(row[1]), "replayed": True}
                if (
                    conn.execute("SELECT COUNT(*) FROM desktop_operations").fetchone()[0]
                    >= DESKTOP_LIMIT
                ):
                    raise BridgeError("operation_store_full")
                intent = sha256(f"{request_id}:{digest}".encode()).hexdigest()
                if not self.core.guard.advance(conn, ledger="desktop", intent=intent):
                    raise BridgeError("receipt_recovery_quarantined")
                conn.execute(
                    "INSERT INTO desktop_operations(id,digest) VALUES(?,?)", (request_id, digest)
                )
                return None

            previous = await durable_write(self.db, reserve)
            if previous is not None:
                return previous
            response = await self._execute(request_id, method, params, session)
            await durable_write(
                self.db,
                lambda conn: conn.execute(
                    "UPDATE desktop_operations SET receipt=? WHERE id=?",
                    (json.dumps(response, ensure_ascii=False), request_id),
                ),
            )
            return response
        except BridgeError as error:
            return {"id": request_id, "ok": False, "error": str(error)}

    async def _execute(self, request_id: str, method: str, params: dict, session: Session) -> dict:
        try:
            result = await self._operation(method, params, session)
        except BridgeError as error:
            await self._event("rejected", str(error))
            return {"id": request_id, "ok": False, "error": str(error)}
        except (ValidationError, AIError, TypeError, ValueError, OSError) as error:
            reason = str(error) if isinstance(error, RegistryError) else type(error).__name__
            await self._event("rejected", reason)
            return {"id": request_id, "ok": False, "error": reason}
        if method in _DURABLE:
            await self._event("action", method)
        return {"id": request_id, "ok": True, "result": result}

    async def _operation(self, method: str, params: dict, session: Session):
        if method == "onebot.status.probe":
            return {"onebot": await self.onebot_status.check(params["port"], params["token"])}
        if method == "status":
            return {
                "core": "ready",
                "bot": "isolated",
                "napcat": "disabled",
                "onebot": self.onebot_status.status,
                "model": "mock",
                "minecraft": "frozen",
                "d2_conversation": self.role_config.enabled,
                "d2_role": self.role_config.role_context_enabled,
            }
        if method == "capabilities.snapshot":
            owner = session.principal
            response = self.broker.catalog(owner)
            response["actions"] = (
                await self.broker.recent(owner) if "capability.audit" in session.grants else []
            )
            return response
        if method == "ledger.status":
            return await self.core.guard.status(
                self.db, qq_limit=self.role_config.delivery_max_receipts
            )
        if method == "ledger.reconcile":
            return await self.core.guard.reconcile(self.db)
        if method == "logs.subscribe":
            after = params["after"]
            if type(after) is not int or not 0 <= after <= 2**53:
                raise BridgeError("invalid_cursor")
            for _ in range(len(self.backend_logs.pending)):
                await self._event("backend", self.backend_logs.pending.popleft())
            first = await self.db.fetchone("SELECT MIN(id) AS first FROM desktop_events")
            rows = await self.db.fetchall(
                "SELECT id,at,event,detail FROM desktop_events WHERE id>? ORDER BY id LIMIT 128",
                (after,),
            )
            return {
                "events": [dict(row) for row in rows],
                "cursor": rows[-1]["id"] if rows else after,
                "gap": bool(first and first["first"] and first["first"] - 1 > after),
            }
        if method == "models.get":
            generation, config = self.registry.snapshot()
            return {"generation": generation, "config": config.model_dump(mode="json")}
        if (
            self.owner_registry is not None
            and method.startswith("models.")
            and method != "models.discover"
        ):
            raise BridgeError("owner_model_managed_at_launch")
        if method == "models.discover":
            provider = ProviderRegistration.model_validate(params["provider"])
            if self.owner_registry is None:
                self._require_fixture_provider(provider)
            else:
                _, active = self.registry.snapshot()
                if params["name"] != "owner" or active.providers.get("owner") != provider:
                    raise BridgeError("owner_model_endpoint_mismatch")
            models = await self.registry.discover(params["name"], provider)
            return {"models": [model.model_dump(mode="json") for model in models]}
        if method.startswith("models."):
            generation = params["generation"]
            if type(generation) is not int:
                raise BridgeError("invalid_generation")
            if method == "models.rollback":
                return {"generation": self.registry.rollback(expected_generation=generation)}
            draft = params["draft"]
            if not isinstance(draft, dict) or not isinstance(draft.get("providers", {}), dict):
                raise BridgeError("invalid_configuration")
            for data in draft.get("providers", {}).values():
                self._require_fixture_provider(ProviderRegistration.model_validate(data))
            preview = self.registry.preview(draft, expected_generation=generation)
            draft_id = sha256(
                json.dumps([generation, draft], sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            if method == "models.preview":
                ticket = secrets.token_hex(16)
                self._preview = (session.token, draft_id, ticket)
                return {**preview.model_dump(mode="json"), "preview": ticket}
            if self._preview != (session.token, draft_id, params["preview"]):
                raise BridgeError("preview_required_or_changed")
            self._preview = None
            return {"generation": self.registry.apply(draft, expected_generation=generation)}
        if method == "role.get":
            ledger = await self.db.get_setting_json("character:d2:culture_approvals:v1")
            state = (ledger or {}).get(f"phrase:{self.candidate}", {}).get("state", "candidate")
            sandbox = self.core.bot.sandbox
            return {
                "persona": self.character.persona_preview(),
                "life": {"activity": sandbox.status_line()} if sandbox is not None else None,
                "style": _STYLE,
                "culture": {
                    "candidate": self.candidate,
                    "state": state,
                    "scope": "synthetic_group" if self.candidate else "desktop",
                    "text": "星灯亮啦" if self.candidate else "",
                },
            }
        if method == "life.get":
            sandbox = self.core.bot.sandbox
            if not self.core.sandbox_open or sandbox is None:
                return {"available": False}
            view = await sandbox._snapshot(persist=False)
            return {
                "available": True,
                "activity": sandbox.status_line(),
                "location": sandbox.spaces.name(view.location),
                "phase": view.phase,
                "revision": sandbox.world_revision,
                "core_friends": list(getattr(sandbox.seed, "core_friend_names", ()) or ())[:8],
                "needs": {
                    name: {key: state[key] for key in ("value", "level") if key in state}
                    for name, state in list(view.needs.items())[:16]
                },
                "entities": [
                    {
                        "name": row["name"],
                        "location": sandbox.spaces.name(row["space_id"]),
                        "state": " · ".join(
                            f"{key}={value}"
                            for key, value in list(row["state"].items())[:8]
                            if type(value) in (int, float, bool)
                        ),
                    }
                    for row in view.objects[:40]
                ],
                "pet": {
                    key: view.pet[key]
                    for key in ("name", "mood", "location", "status")
                    if key in view.pet and isinstance(view.pet[key], str)
                },
            }
        if method == "personal.get":
            return await self._personal(session.installation, params["section"])
        if method == "style.save":
            checked = ConversationD2Config(style_samples=params["samples"]).style_samples
            samples = [row.model_dump(mode="json") for row in checked]
            if len({row.id for row in checked}) != len(checked):
                raise BridgeError("duplicate_style_sample")
            output = json.dumps(samples, ensure_ascii=False).encode()
            if len(output) > 32768:
                raise BridgeError("style_samples_too_large")
            staged = self.style_path.with_suffix(".new")
            with staged.open("xb") as file:
                file.write(output)
            staged.replace(self.style_path)
            self.role_config = self.role_config.model_copy(update={"style_samples": checked})
            return {"count": len(samples)}
        if method == "memory.add":
            text = params["text"]
            if not isinstance(text, str) or not 4 <= len(text.strip()) <= 400:
                raise BridgeError("invalid_memory_text")
            if self.core.bot.memory is None:
                raise BridgeError("memory_unavailable")
            saved = await self.core.bot.memory.remember(
                "desktop",
                session.installation,
                text.strip(),
                source="explicit",
                provenance={"domain": "desktop_owner", "verification": "confirmed"},
            )
            if saved is None:
                raise BridgeError("memory_not_confirmed")
            return {"stored": True}
        if method.startswith("learning."):
            if not self.candidate or params["candidate"] != self.candidate:
                raise BridgeError("unknown_candidate")
            if method == "learning.approve":
                key = await self.culture._approve(
                    actor=f"desktop:{session.installation}",
                    kind="phrase",
                    source_id=self.candidate,
                    source_group="456",
                    visibility="group",
                )
                return {"key": key, "state": "approved"}
            return {"revoked": await self.culture._revoke(f"phrase:{self.candidate}")}
        if method == "chat.history":
            return {"messages": await self._history(session.installation)}
        if method == "chat.send":
            return await self._chat(session.installation, params["text"])
        if method == "core.stop":
            await self._event("service", "core_stopping")
            self.stopping = True
            return {"state": "stopping"}
        raise BridgeError("unknown_operation")

    async def _personal(self, installation: str, section: object) -> dict:
        scope = f"desktop:{installation}"
        if section == "relationships":
            profile = await self.db.fetchone(
                "SELECT stage, preferred_tone, interaction_count FROM relationships "
                "WHERE user_id=?",
                (scope,),
            )
            history = await self.db.fetchone(
                "SELECT COUNT(*) AS retained FROM desktop_chat WHERE audience=? AND role='user'",
                (scope,),
            )
            sandbox = self.core.bot.sandbox
            friends = (
                list(getattr(sandbox.seed, "core_friend_names", ()) or ())[:8]
                if sandbox is not None
                else []
            )
            return {
                "profile": dict(profile) if profile else None,
                "retained": history["retained"] if history is not None else 0,
                "core_friends": friends,
            }
        if section == "memory":
            rows = await self.db.fetchall(
                "SELECT id, category, substr(content,1,400) AS content, source FROM memories "
                "WHERE scope_key=? AND status='active' ORDER BY updated_at DESC, id DESC LIMIT 20",
                (scope,),
            )
            return {
                "items": [dict(row) for row in rows],
                "enabled": self.core.bot.memory is not None,
            }
        if section == "learning":
            return {
                "style": [item.model_dump(mode="json") for item in self.role_config.style_samples],
                "group_source_connected": False,
                "desktop_learning_enabled": False,
            }
        if section == "features":
            config = self.core.bot.config
            return {
                "model_mode": "owner" if self.owner_registry is not None else "fixture",
                "sandbox_enabled": self.core.sandbox_open,
                "memory_enabled": self.core.bot.memory is not None,
                "automatic_memory": config.memory.extraction.enabled,
                "d2_enabled": self.role_config.enabled,
                "qq_messages": config.onebot.enabled,
                "minecraft_enabled": config.minecraft.enabled,
                "legacy_web_enabled": config.web.enabled,
            }
        raise BridgeError("unknown_personal_section")

    @staticmethod
    def _require_fixture_provider(provider: ProviderRegistration) -> None:
        if (
            provider.base_url != "https://fixture.invalid/v1"
            or provider.credential_ref != "CTB_MODEL_FIXTURE"
        ):
            raise BridgeError("fixture_endpoint_required")

    async def _history(self, installation: str) -> list[dict]:
        rows = await self.db.fetchall(
            "SELECT role,body FROM desktop_chat WHERE audience=? ORDER BY id DESC LIMIT 24",
            (f"desktop:{installation}",),
        )
        return [dict(row) for row in reversed(rows)]

    async def _chat(self, installation: str, text: object) -> dict:
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise BridgeError("invalid_chat_text")
        started = time.monotonic()
        prior = await self._history(installation)
        await self._event("chat", {"phase": "model_requested", "history_turns": len(prior)})
        reply = await self.character.respond(
            DesktopAudience(installation),
            text,
            [ChatMessage(role=row["role"], content=row["body"]) for row in prior],
        )
        if not reply.content.strip():
            raise BridgeError("empty_character_reply")
        audience = f"desktop:{installation}"

        def save(conn):
            conn.executemany(
                "INSERT INTO desktop_chat(audience,role,body) VALUES(?,?,?)",
                [(audience, "user", text), (audience, "assistant", reply.content)],
            )
            conn.execute(
                "DELETE FROM desktop_chat WHERE audience=? AND id NOT IN "
                "(SELECT id FROM desktop_chat WHERE audience=? ORDER BY id DESC LIMIT 48)",
                (audience, audience),
            )

        await self.db.run_in_transaction(save, immediate=True)
        audit = reply.routing_audit
        _, settings = self.registry.snapshot()
        configured = settings.models.get(audit.get("alias", ""))
        model = configured.remote_id if configured is not None else None
        credential = os.environ.get(_OWNER_CREDENTIAL)
        if credential and model and credential in model:
            model = None
        await self._event(
            "model",
            {
                "provider": configured.provider if configured is not None else None,
                "model": model,
                "attempt": audit.get("attempt"),
                "duration_ms": round((time.monotonic() - started) * 1000),
                "input_tokens": reply.usage.get("prompt_tokens"),
                "output_tokens": reply.usage.get("completion_tokens"),
                "estimate_microusd": audit.get("estimated_microusd"),
                "reserved_microusd": audit.get("reserved_microusd"),
            },
        )
        return {"text": reply.content, "audience": "local_desktop", "model": audit}


async def _serve() -> None:
    from app.config.settings import PROJECT_ROOT

    proof = os.environ.pop("CTB_DESKTOP_BOOTSTRAP", "")
    if len(sys.argv) != 2 or not proof or not _ID.fullmatch(sys.argv[1]):
        raise BridgeError("missing_host_bootstrap")
    directory = (PROJECT_ROOT / ".desktop-state" / sys.argv[1]).resolve()
    if not directory.is_relative_to(PROJECT_ROOT / ".desktop-state"):
        raise BridgeError("invalid_installation_directory")
    profile = json.loads((directory / "installation-v1.json").read_bytes())
    owner = windows_sid()
    if profile != {"schema": 1, "installation": sys.argv[1], "owner": owner}:
        raise BridgeError("installation_identity_mismatch")
    logging.getLogger("CatooBot").setLevel(logging.INFO)
    core = DesktopCore(directory, sys.argv[1], owner, proof, owner_registry=_owner_registry())
    try:
        await core.open()
        while not core.stopping:
            line = sys.stdin.buffer.readline(FRAME_LIMIT + 1)
            if not line or len(line) > FRAME_LIMIT or not line.endswith(b"\n"):
                break
            try:
                data = await core.handle(json.loads(line))
            except (UnicodeError, ValueError):
                data = {"id": "", "ok": False, "error": "invalid_json"}
            encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) >= FRAME_LIMIT:
                data = {"id": data.get("id", ""), "ok": False, "error": "response_too_large"}
                encoded = json.dumps(data).encode()
            sys.stdout.buffer.write(encoded + b"\n")
            sys.stdout.buffer.flush()
    finally:
        await core.close()


if __name__ == "__main__":
    try:
        asyncio.run(_serve(), loop_factory=None if os.environ.get(_OWNER_CREDENTIAL) else _PipeLoop)
    except Exception:
        # Stdout carries only protocol frames. Bootstrap failures have no private details.
        sys.stderr.write("desktop_core_failed\n")
        raise SystemExit(1) from None
