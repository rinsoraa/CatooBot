"""Versioned desktop configuration and generation-fenced model role dispatch."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import struct
import tempfile
import time
import zlib
from collections.abc import Callable, Sequence
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.ai.errors import (
    AIError,
    AuthenticationError,
    RateLimitError,
    SafetyRefusalError,
    ServerError,
)
from app.ai.models import AIRequest, AIResponse, ChatMessage
from app.ai.providers.managed_openai import ManagedOpenAIProvider
from app.tools.models import ToolMetadata
from app.tools.schema import tool_json_schema

Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
RemoteID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:/@+-]{1,160}$")]
Capability = Literal["text", "vision", "tools", "embedding"]
Privacy = Literal["private", "group", "public"]
Role = Literal[
    "chat",
    "vision",
    "tool",
    "embedding",
    "extraction",
    "decision",
    "planner",
    "evaluator",
    "acquisition",
]
Failure = Literal["rate_limit", "temporary_unavailable"]

_ROLE_CAPABILITIES = {
    "vision": frozenset(("text", "vision")),
    "tool": frozenset(("text", "tools")),
    "embedding": frozenset(("embedding",)),
}
_TEXT = frozenset(("text",))
_PURPOSE_ROLES = {
    "vision": "vision",
    "tool_turn": "tool",
    "extraction": "extraction",
    "memory_extraction": "extraction",
    "consolidation": "extraction",
    "social_observer": "decision",
    "sandbox_decision": "decision",
    "planner": "planner",
    "evaluator": "evaluator",
    "agent": "tool",
    "acquisition": "acquisition",
}
_LOG = logging.getLogger("CatooBot.AI.Managed")


def _vision_fixture() -> tuple[str, str]:
    color, rgb = secrets.choice(
        (
            ("RED", b"\xff\x00\x00"),
            ("GREEN", b"\x00\xff\x00"),
            ("BLUE", b"\x00\x00\xff"),
        )
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    pixels = (b"\x00" + rgb * 32) * 32
    image = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(image).decode("ascii"), color


class RegistryError(AIError):
    """An explicit rejection by the managed routing or configuration policy."""


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class ProviderRegistration(_Record):
    protocol: Literal["openai_compatible"] = "openai_compatible"
    base_url: str = Field(max_length=512)
    credential_ref: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,95}$")
    enabled: bool = True
    privacy: tuple[Privacy, ...] = ()
    egress_group: Key | None = None

    @field_validator("base_url")
    @classmethod
    def _endpoint(cls, value: str) -> str:
        if any(char.isspace() or ord(char) < 32 or char in "\\?#" for char in value):
            raise ValueError("invalid provider base URL")
        url = urlsplit(value)
        loopback = (
            url.scheme == "http"
            and url.hostname in ("127.0.0.1", "::1")
            and url.port is not None
            and url.port > 0
        )
        if (
            (url.scheme != "https" and not loopback)
            or not url.hostname
            or url.username is not None
            or url.password is not None
        ):
            raise ValueError(
                "provider requires HTTPS or an explicitly authorized numeric loopback port"
            )
        return str(httpx.URL(value)).rstrip("/")


class CapabilityEvidence(_Record):
    capability: Capability
    source: Literal["declared", "manual", "probed"]
    supported: bool = True
    fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    dimensions: int | None = Field(default=None, gt=0, le=65536)


class ModelRegistration(_Record):
    provider: Key
    remote_id: RemoteID
    enabled: bool = False
    capabilities: tuple[CapabilityEvidence, ...] = Field(default=(), max_length=12)
    attempt_ceiling_microusd: int | None = Field(default=None, ge=0)
    input_microusd_per_1k: int | None = Field(default=None, ge=0)
    output_microusd_per_1k: int | None = Field(default=None, ge=0)
    embedding_revision: Key | None = None
    max_input_bytes: int = Field(default=65536, gt=0, le=8_388_608)
    max_output_tokens: int = Field(default=4096, gt=0, le=131072)

    def supports(self, capability: Capability) -> bool:
        usable = [
            e for e in self.capabilities if e.capability == capability and e.source != "declared"
        ]
        return bool(usable and all(e.supported for e in usable))


class RoleBinding(_Record):
    models: tuple[Key, ...] = Field(min_length=1, max_length=5)
    failover: bool = False
    retry_on: tuple[Failure, ...] = ()
    allow_cross_provider: bool = False
    budget_microusd: int = Field(ge=0)


class RegistryConfig(_Record):
    schema_version: Literal[1] = 1
    providers: dict[Key, ProviderRegistration] = Field(default_factory=dict, max_length=32)
    models: dict[Key, ModelRegistration] = Field(default_factory=dict, max_length=1024)
    roles: dict[Role, RoleBinding] = Field(default_factory=dict)


class EmbeddingIndex(_Record):
    identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    dimensions: int = Field(gt=0, le=65536)


class ConfigurationPreview(_Record):
    generation: int
    changes: tuple[str, ...]
    embedding_index: EmbeddingIndex | None = None
    embedding_indexes: tuple[EmbeddingIndex, ...] = ()
    requires_embedding_reindex: bool


class _State(_Record):
    generation: int = Field(ge=0)
    current: RegistryConfig
    previous: RegistryConfig | None = None


class ModelRegistry:
    """One daemon owns the file, exposed through an authenticated host interface."""

    def __init__(
        self,
        path: Path,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve_secret: Callable[[str], str | None] | None = None,
        index_is_prepared: Callable[[EmbeddingIndex], bool] | None = None,
        timeout: float = 30,
        concurrency: int = 4,
        usage=None,
    ) -> None:
        self._path = path
        self._transport = transport
        self._resolve_secret = resolve_secret
        self._index_is_prepared = index_is_prepared
        self._timeout = timeout
        self._usage = usage
        self._concurrency = concurrency
        self._gates: dict[str, asyncio.Semaphore] = {}
        self._probes: dict[str, CapabilityEvidence] = {}
        try:
            document = path.read_bytes()
        except FileNotFoundError:
            self._state = _State(generation=0, current=RegistryConfig())
        else:
            self._state = _State.model_validate_json(document)
            self._validate(self._state.current, self._stored_probes())

    @property
    def generation(self) -> int:
        return self._state.generation

    def snapshot(self) -> tuple[int, RegistryConfig]:
        return self.generation, self._state.current.model_copy(deep=True)

    def _check_generation(self, expected: int) -> None:
        if expected != self.generation:
            raise RegistryError("model_configuration_changed")

    @staticmethod
    def _fingerprint(
        name: str, provider: ProviderRegistration, model: str, capability: Capability
    ) -> str:
        return sha256(
            json.dumps(
                [
                    name,
                    provider.protocol,
                    provider.base_url,
                    provider.credential_ref,
                    model,
                    capability,
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    def _stored_probes(self) -> set[CapabilityEvidence]:
        return {
            item
            for document in (self._state.current, self._state.previous)
            if document is not None
            for model in document.models.values()
            for item in model.capabilities
            if item.source == "probed" and item.fingerprint
        }

    def _validate(self, document: RegistryConfig, proofs: set[CapabilityEvidence]) -> None:
        for model in document.models.values():
            provider = document.providers.get(model.provider)
            if provider is None:
                raise RegistryError("unconfigured_model_provider")
            seen = set()
            for item in model.capabilities:
                labels = (item.capability, item.source)
                if labels in seen:
                    raise RegistryError("duplicate_capability_source")
                seen.add(labels)
                if item.dimensions is not None and item.capability != "embedding":
                    raise RegistryError("dimensions_require_embedding")
                if item.source == "probed":
                    key = self._fingerprint(
                        model.provider, provider, model.remote_id, item.capability
                    )
                    if item.fingerprint != key or item not in proofs:
                        raise RegistryError("capability_probe_missing_or_stale")
                elif item.fingerprint is not None:
                    raise RegistryError("probe_fingerprint_reserved")
        for role, binding in document.roles.items():
            if len(set(binding.models)) != len(binding.models) or (
                len(binding.models) > 1 and not binding.failover
            ):
                raise RegistryError("invalid_role_chain")
            destinations = set()
            for alias in binding.models:
                bound_model = document.models.get(alias)
                if (
                    bound_model is None
                    or not bound_model.enabled
                    or not document.providers[bound_model.provider].enabled
                    or not _ROLE_CAPABILITIES.get(role, _TEXT).issubset(
                        cap
                        for cap in ("text", "vision", "tools", "embedding")
                        if bound_model.supports(cap)
                    )
                ):
                    raise RegistryError(f"ineligible_role_model:{role}")
                if (
                    bound_model.attempt_ceiling_microusd is None
                    or bound_model.attempt_ceiling_microusd > binding.budget_microusd
                ):
                    raise RegistryError(f"missing_or_unaffordable_attempt_ceiling:{role}")
                owner = document.providers[bound_model.provider]
                destination = (owner.base_url, owner.credential_ref, bound_model.remote_id)
                if destination in destinations:
                    raise RegistryError(f"duplicate_role_destination:{role}")
                destinations.add(destination)
                if role == "embedding":
                    self._index_for(model)

    def preview(
        self,
        draft: RegistryConfig | dict,
        *,
        expected_generation: int,
        active_index: EmbeddingIndex | None = None,
    ) -> ConfigurationPreview:
        self._check_generation(expected_generation)
        document = self._document(draft)
        self._validate(document, self._stored_probes() | set(self._probes.values()))
        current = self._state.current
        indexes = self._embedding_indexes(document)
        index = indexes[0] if indexes else None
        return ConfigurationPreview(
            generation=self.generation,
            changes=tuple(
                label
                for label in ("providers", "models", "roles")
                if getattr(current, label) != getattr(document, label)
            ),
            embedding_index=index,
            embedding_indexes=indexes,
            requires_embedding_reindex=index is not None
            and not self._prepared(index, active_index),
        )

    def apply(
        self,
        draft: RegistryConfig | dict,
        *,
        expected_generation: int,
        active_index: EmbeddingIndex | None = None,
    ) -> int:
        document = self._document(draft)
        report = self.preview(
            document, expected_generation=expected_generation, active_index=active_index
        )
        if report.requires_embedding_reindex:
            raise RegistryError("embedding_reindex_required")
        return self._commit(document)

    def rollback(
        self, *, expected_generation: int, active_index: EmbeddingIndex | None = None
    ) -> int:
        self._check_generation(expected_generation)
        if self._state.previous is None:
            raise RegistryError("no_previous_configuration")
        return self.apply(
            self._state.previous, expected_generation=expected_generation, active_index=active_index
        )

    @staticmethod
    def _document(draft: RegistryConfig | dict) -> RegistryConfig:
        # Revalidate detached data even when the caller passes a mutable model dump.
        return RegistryConfig.model_validate(
            draft.model_dump() if isinstance(draft, RegistryConfig) else draft
        )

    def _commit(self, document: RegistryConfig) -> int:
        next_state = _State(
            generation=self.generation + 1, current=document, previous=self._state.current
        )
        if not self._path.parent.is_dir():
            raise RegistryError("registry_parent_unavailable")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self._path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(next_state.model_dump_json().encode())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self._state = next_state
        return self.generation

    @staticmethod
    def _index_for(model: ModelRegistration) -> EmbeddingIndex:
        item = next(
            (
                item
                for item in model.capabilities
                if item.capability == "embedding"
                and item.source == "probed"
                and item.supported
                and item.dimensions
            ),
            None,
        )
        if item is None or item.dimensions is None or not model.embedding_revision:
            raise RegistryError("embedding_dimension_requires_probe")
        if any(
            e.dimensions not in (None, item.dimensions)
            for e in model.capabilities
            if e.capability == "embedding"
        ):
            raise RegistryError("embedding_dimension_conflict")
        identity = sha256(
            f"{item.fingerprint}:{item.dimensions}:{model.embedding_revision}".encode()
        ).hexdigest()
        return EmbeddingIndex(identity=identity, dimensions=item.dimensions)

    def embedding_index(self, document: RegistryConfig | None = None) -> EmbeddingIndex | None:
        indexes = self._embedding_indexes(self._state.current if document is None else document)
        return indexes[0] if indexes else None

    def _embedding_indexes(self, selected: RegistryConfig) -> tuple[EmbeddingIndex, ...]:
        binding = selected.roles.get("embedding")
        return (
            tuple(self._index_for(selected.models[alias]) for alias in binding.models)
            if binding
            else ()
        )

    def _prepared(self, expected: EmbeddingIndex, received: EmbeddingIndex | None) -> bool:
        return bool(
            expected == received and self._index_is_prepared and self._index_is_prepared(expected)
        )

    @staticmethod
    def _host_secret(provider: ProviderRegistration) -> str | None:
        # Desktop clients can reference only credentials provisioned for this exact
        # HTTPS endpoint by the host process. They cannot delegate an arbitrary env var.
        try:
            allowlist = json.loads(os.environ.get("CTB_D2_PROVIDER_CREDENTIAL_BINDINGS", "{}"))
        except ValueError:
            return None
        if (
            not isinstance(allowlist, dict)
            or not provider.credential_ref.startswith("CTB_MODEL_")
            or allowlist.get(provider.credential_ref) != provider.base_url
        ):
            return None
        return os.environ.get(provider.credential_ref)

    def _client(self, name: str, provider: ProviderRegistration) -> ManagedOpenAIProvider:
        if not provider.enabled:
            raise RegistryError("provider_disabled")
        value = (
            self._resolve_secret(provider.credential_ref)
            if self._resolve_secret
            else self._host_secret(provider)
        )
        if isinstance(value, SecretStr):
            value = value.get_secret_value()
        if not isinstance(value, str) or not value.strip():
            raise AuthenticationError(name)
        return ManagedOpenAIProvider(
            name=name,
            base_url=provider.base_url,
            api_key=value,
            timeout=self._timeout,
            transport=self._transport,
        )

    async def discover(
        self, name: str, provider: ProviderRegistration | dict
    ) -> tuple[ModelRegistration, ...]:
        config = ProviderRegistration.model_validate(provider)
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name) is None:
            raise RegistryError("invalid_provider_id")
        client = self._client(name, config)
        try:
            model_ids = await client.list_models()
        finally:
            await client.close()
        candidates = []
        for model_id in model_ids[:1024]:
            if re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,160}", model_id):
                candidates.append(ModelRegistration(provider=name, remote_id=model_id))
        return tuple(candidates)

    async def probe(
        self,
        name: str,
        provider: ProviderRegistration | dict,
        remote_id: RemoteID,
        capability: Capability,
    ) -> CapabilityEvidence:
        if capability not in ("text", "vision", "tools", "embedding"):
            raise RegistryError("unknown_capability")
        config = ProviderRegistration.model_validate(provider)
        model = ModelRegistration(provider=name, remote_id=remote_id)
        client = self._client(name, config)
        dimensions = None
        try:
            if capability == "embedding":
                vectors, _ = await client.embed_vectors(
                    model.remote_id, ["CatooBot synthetic capability probe"]
                )
                dimensions = len(vectors[0])
            else:
                prompt = "Reply CTB_OK."
                tools = None
                message = ChatMessage.user(prompt)
                color = ""
                if capability == "vision":
                    image, color = _vision_fixture()
                    message = ChatMessage.user_with_images(
                        "Name the dominant color in this image in one English word.",
                        [image],
                    )
                if capability == "tools":
                    message = ChatMessage.user("Call ctb_probe with no arguments.")
                    tools = [
                        SimpleNamespace(
                            metadata=ToolMetadata(
                                name="ctb_probe",
                                description="Synthetic schema probe",
                                input_schema={"type": "object", "properties": {}},
                            )
                        )
                    ]
                reply = await client.chat(
                    AIRequest(messages=[message], model=model.remote_id, tools=tools, max_tokens=64)
                )
                accepted = {
                    "text": "CTB_OK" in reply.content,
                    "vision": reply.content.strip().upper().rstrip(".") == color,
                    "tools": any(call.get("name") == "ctb_probe" for call in reply.tool_calls),
                }
                if not accepted.get(capability):
                    raise RegistryError("capability_probe_inconclusive")
        finally:
            await client.close()
        key = self._fingerprint(name, config, model.remote_id, capability)
        evidence = CapabilityEvidence(
            capability=capability, source="probed", fingerprint=key, dimensions=dimensions
        )
        if len(self._probes) >= 1024:
            self._probes.pop(next(iter(self._probes)))
        self._probes[key] = evidence
        return evidence

    @staticmethod
    def _scope(request: AIRequest) -> Privacy:
        meta = request.metadata
        detail = meta.get("prompt_trace_detail")
        audience = meta.get("audience_scope") or (
            detail.get("audience_scope") if isinstance(detail, dict) else None
        )
        group = str(meta.get("group_id") or "")
        matched = re.fullmatch(r"group:([1-9][0-9]*)", str(audience or ""))
        if matched and (not group or group == matched[1]):
            return "group"
        return "private"

    async def chat(self, request: AIRequest) -> AIResponse:
        purpose = str(request.metadata.get("purpose") or "")
        role = _PURPOSE_ROLES.get(purpose, "chat")
        needs: set[Capability] = {"text"}
        if any(message.images for message in request.messages):
            needs.add("vision")
            if role != "tool":
                role = "vision"
        if request.tools:
            needs.add("tools")
            role = "tool"
        # Tool-turn prompts include prior executor results. Never change the model
        # after an executor may have run, even without a native tool schema.
        tool_turn = role == "tool"
        stage = request.metadata.get("managed_tool_stage")
        pin = request.model
        if tool_turn and stage == "after_dispatch":
            lease = request.metadata.get("managed_tool_generation")
            if type(lease) is not int:
                raise RegistryError("model_configuration_changed")
            self._check_generation(lease)
            pin = request.metadata.get("managed_tool_model")
            if not isinstance(pin, str) or not pin:
                raise RegistryError("tool_route_lease_missing")
        size = len(
            json.dumps(
                {
                    "messages": [message.to_openai() for message in request.messages],
                    "tools": [tool_json_schema(tool.metadata) for tool in request.tools or ()],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        )

        async def invoke(client, model):
            output_limit = (
                request.max_tokens if request.max_tokens is not None else model.max_output_tokens
            )
            if not 0 < output_limit <= model.max_output_tokens:
                raise RegistryError("output_budget_incompatible")
            response = await client.chat(
                request.model_copy(update={"model": model.remote_id, "max_tokens": output_limit})
            )
            if response.finish_reason in ("content_filter", "safety"):
                raise SafetyRefusalError("provider safety refusal")
            if response.tool_calls and not request.tools:
                raise RegistryError("unsolicited_native_tool_call")
            return response, response.usage, response.model or model.remote_id

        response, audit = await self._dispatch(
            role,
            self._scope(request),
            needs,
            size,
            invoke,
            pin=pin,
            single=tool_turn and stage != "before_dispatch",
        )
        return response.model_copy(
            update={"provider": audit["provider"], "model": audit["model"], "routing_audit": audit}
        )

    async def embed(
        self,
        texts: Sequence[str],
        *,
        active_index: EmbeddingIndex,
        fallback_indexes: Sequence[EmbeddingIndex] = (),
        privacy: Privacy = "private",
    ) -> tuple[list[list[float]], dict]:
        expected = self.embedding_index()
        if expected is None or not self._prepared(expected, active_index):
            raise RegistryError("embedding_index_mismatch")
        inputs = list(texts)
        if not inputs or any(not isinstance(item, str) for item in inputs):
            raise RegistryError("invalid_embedding_input")
        size = len(json.dumps(inputs, ensure_ascii=False, separators=(",", ":")).encode())
        indexes = {active_index, *(item for item in fallback_indexes if self._prepared(item, item))}

        async def invoke(client, model):
            index = self._index_for(model)
            vectors, usage = await client.embed_vectors(model.remote_id, inputs)
            if any(len(vector) != index.dimensions for vector in vectors):
                raise RegistryError("embedding_dimension_mismatch")
            return (vectors, index), usage, model.remote_id

        (vectors, index), audit = await self._dispatch(
            "embedding",
            privacy,
            {"embedding"},
            size,
            invoke,
            eligible=lambda model: self._index_for(model) in indexes,
        )
        return vectors, {**audit, "embedding_index": index.model_dump()}

    async def _dispatch(
        self,
        role: str,
        privacy: Privacy,
        required: set[Capability],
        size: int,
        invoke,
        *,
        pin: str | None = None,
        single: bool = False,
        eligible=None,
    ):
        state = self._state
        config = state.current
        route = next((binding for key, binding in config.roles.items() if key == role), None)
        if route is None:
            raise RegistryError(f"model_role_unbound:{role}")
        chain = route.models
        if pin is not None:
            if pin not in chain:
                raise RegistryError("pinned_model_not_in_role")
            if pin != chain[0]:
                chain = (pin,)
        if single or not route.failover:
            chain = chain[:1]
        primary = config.models[chain[0]]
        primary_provider = config.providers[primary.provider]
        request_id = uuid4().hex
        reserved = 0
        attempts: list[dict] = []
        last_error = None
        for alias in chain:
            self._check_generation(state.generation)
            model = config.models[alias]
            if eligible is not None and not eligible(model):
                continue
            provider = config.providers[model.provider]
            if privacy not in provider.privacy:
                if not attempts:
                    raise RegistryError("model_egress_denied")
                continue
            if model.provider != primary.provider and (
                not route.allow_cross_provider
                or not primary_provider.egress_group
                or primary_provider.egress_group != provider.egress_group
            ):
                continue
            if size > model.max_input_bytes or not all(model.supports(cap) for cap in required):
                if not attempts:
                    raise RegistryError("model_request_incompatible")
                continue
            ceiling = model.attempt_ceiling_microusd
            if ceiling is None or reserved + ceiling > route.budget_microusd:
                raise RegistryError("model_request_budget_exhausted")
            gate = self._gates.setdefault(provider.base_url, asyncio.Semaphore(self._concurrency))
            async with gate:
                self._check_generation(state.generation)
                reserved += ceiling
                started = time.perf_counter()
                usage = {}
                actual = model.remote_id
                caught = None
                result = None
                try:
                    client = self._client(model.provider, provider)
                    try:
                        result, usage, actual = await invoke(client, model)
                    finally:
                        await client.close()
                except asyncio.CancelledError:
                    self._audit(
                        request_id,
                        state.generation,
                        role,
                        alias,
                        model,
                        actual,
                        len(attempts) + 1,
                        "cancelled",
                        ceiling,
                        usage,
                    )
                    raise
                except Exception as error:
                    caught = error
                outcome = type(caught).__name__ if caught is not None else "ok"
                if self.generation != state.generation:
                    outcome = "stale_generation"
                attempt = self._audit(
                    request_id,
                    state.generation,
                    role,
                    alias,
                    model,
                    actual,
                    len(attempts) + 1,
                    outcome,
                    ceiling,
                    usage,
                )
                attempts.append(attempt)
                if self._usage is not None:
                    await self._usage.record(
                        provider=model.provider,
                        model=actual,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        ok=outcome == "ok",
                        usage=usage,
                        error_type=outcome if outcome != "ok" else "",
                        purpose=f"managed:{role}",
                        attempt=len(attempts),
                    )
                self._check_generation(state.generation)
                if caught is None:
                    return result, {**attempt, "attempts": attempts, "reserved_microusd": reserved}
                if isinstance(caught, AuthenticationError):
                    raise AuthenticationError(model.provider) from None
                if isinstance(caught, SafetyRefusalError):
                    raise SafetyRefusalError("provider safety refusal") from None
                if isinstance(caught, RegistryError):
                    raise caught from None
                last_error = outcome
                retry = None
                if isinstance(caught, RateLimitError):
                    retry = "rate_limit"
                elif isinstance(caught, ServerError) and caught.status in (502, 503, 504):
                    retry = "temporary_unavailable"
                if retry is None or retry not in route.retry_on:
                    raise RegistryError(f"model_attempt_failed:{outcome}") from None
        raise RegistryError(f"model_chain_exhausted:{last_error or 'unavailable'}")

    @staticmethod
    def _audit(
        request_id, generation, role, alias, model, actual, attempt, outcome, ceiling, usage
    ) -> dict:
        if (
            not isinstance(actual, str)
            or re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,160}", actual) is None
        ):
            actual = model.remote_id
        estimate = None
        if model.input_microusd_per_1k is not None and model.output_microusd_per_1k is not None:
            prompt = usage.get("prompt_tokens")
            completion = usage.get("completion_tokens", 0 if role == "embedding" else None)
            if type(prompt) is int and type(completion) is int and prompt >= 0 and completion >= 0:
                estimate = (
                    prompt * model.input_microusd_per_1k
                    + completion * model.output_microusd_per_1k
                    + 999
                ) // 1000
        record = {
            "request_id": request_id,
            "generation": generation,
            "role": role,
            "provider": model.provider,
            "model": actual,
            "alias": alias,
            "attempt": attempt,
            "outcome": outcome,
            "ceiling_microusd": ceiling,
            "estimated_microusd": estimate,
            "estimated_exceeds_ceiling": estimate is not None and estimate > ceiling,
        }
        _LOG.info("[ManagedModelAttempt] %s", json.dumps(record, separators=(",", ":")))
        return record
