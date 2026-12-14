"""AIEngine: the single entry point for AI features.

    ChatPlugin / commands ──► AIEngine ──► ModelRouter ──► AIProvider(s)

Business code only ever sees ``await ai.chat(...)`` / ``await ai.chat_in_session(...)``
— provider choice, model failover and cooldowns are invisible from here.
System prompts are composed at this level (personality / memory hooks plug in
here in later versions).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.ai.context import ConversationManager
from app.ai.errors import AIError
from app.ai.model_registry import ModelRegistry, RegistryError
from app.ai.models import AIRequest, AIResponse, ChatMessage
from app.ai.provider import AIProvider, create_provider
from app.ai.providers import OpenAICompatibleProvider  # noqa: F401 - registers provider types
from app.ai.router import ModelRouter, ModelSpec
from app.config.settings import AIConfig
from app.utils.logger import get_logger

if TYPE_CHECKING:
    from app.database.database import Database

_COARSE_ATTRIBUTION = (
    "coarse: system/history/user segments taken from the request messages; "
    "per-segment ids (S4/S7…) do not exist at this layer"
)


def _coarse_sections(messages: list[Any]) -> dict[str, str]:
    """Fallback segmentation for callers that send no ``prompt_trace_detail``."""
    system_parts: list[str] = []
    other_parts: list[str] = []
    for message in messages:
        role = str(getattr(message, "role", "") or "user")
        content = str(getattr(message, "content", "") or "")
        if role == "system":
            system_parts.append(content)
        else:
            other_parts.append(content)
    sections: dict[str, str] = {}
    if system_parts:
        sections["system"] = "\n\n".join(system_parts)
    if len(other_parts) > 1:
        sections["history"] = "\n".join(other_parts[:-1])
    if other_parts:
        sections["user"] = other_parts[-1]
    return sections


class AIEngine:
    def __init__(
        self,
        config: AIConfig,
        database: Database | None = None,
        providers: dict[str, AIProvider] | None = None,
        router_event_listener: Any = None,
        usage: Any = None,
        model_registry: ModelRegistry | None = None,
    ) -> None:
        """``providers`` overrides config-driven construction (used by tests
        to inject mocks without touching the network)."""
        self.config = config
        self.log = get_logger("AI")
        self._router_event_listener = router_event_listener
        self._usage = usage  # optional UsageRecorder (per-call tokens/latency)
        self._providers: dict[str, AIProvider] = {}
        self._owned_providers = providers is None  # close only what we built
        self._registry_path = config.model_registry_path
        self._managed_startup_enabled = config.enabled
        self.model_registry = model_registry
        if self.model_registry is None and config.model_registry_path is not None:
            self.model_registry = ModelRegistry(
                Path(config.model_registry_path),
                timeout=config.timeout,
                concurrency=config.concurrency.max_parallel_per_provider,
                usage=usage,
            )

        if providers is not None and self.model_registry is None:
            self._providers = dict(providers)
        elif config.enabled and self.model_registry is None:
            self._providers = self._build_providers(config)

        self.router = ModelRouter(
            specs=[
                ModelSpec(
                    name=m.name,
                    provider=m.provider,
                    model=m.model,
                    enabled=m.enabled,
                )
                for m in config.models
            ],
            providers=self._providers,
            rate_limit_cooldown=config.cooldown.rate_limit_seconds,
            server_error_cooldown=config.cooldown.server_error_seconds,
            retry_backoff_seconds=config.cooldown.retry_backoff_seconds,
            retry_backoff_max_seconds=config.cooldown.retry_backoff_max_seconds,
            event_listener=router_event_listener,
            usage=usage,
        )
        self.conversations = ConversationManager(
            config.context, database, logger=get_logger("AI.Context")
        )

        usable = self.router.model_count
        if config.enabled and usable == 0 and self.model_registry is None:
            self.log.error(
                "AI is enabled but no usable model is left: configured providers=%s, "
                "configured models=%s — enable a provider (API key) or fix the model "
                "list; the bot starts without AI (see 助手 in the dashboard)",
                sorted(config.providers) or "none",
                [m.name for m in config.models] or "none",
            )
        self.enabled = bool(config.enabled and (usable > 0 or self.model_registry is not None))
        self.log.info(
            "AI engine initialized: enabled=%s models=%d providers=%d",
            self.enabled,
            usable,
            len(self._providers),
        )

    # ------------------------------------------------------------- building

    @staticmethod
    def _build_providers(config: AIConfig) -> dict[str, AIProvider]:
        """Instantiate providers from config; keys come from the environment.

        Providers that share a ``base_url`` share one concurrency limit, so a
        burst of chat + vision + planner calls cannot flood the same endpoint.
        """
        log = get_logger("AI")
        providers: dict[str, AIProvider] = {}
        gates: dict[str, asyncio.Semaphore] = {}
        limit = config.concurrency.max_parallel_per_provider
        for name, pcfg in config.providers.items():
            api_key = os.environ.get(pcfg.api_key_env, "") if pcfg.api_key_env else ""
            if not api_key:
                log.warning(
                    "Provider '%s' has no API key: environment variable '%s' is empty — disabled",
                    name,
                    pcfg.api_key_env or "<none configured>",
                )
                continue
            gate = gates.setdefault(pcfg.base_url, asyncio.Semaphore(limit))
            try:
                providers[name] = create_provider(
                    pcfg.type,
                    name=name,
                    base_url=pcfg.base_url,
                    api_key=api_key,
                    timeout=config.timeout,
                    semaphore=gate,
                )
            except ValueError as exc:
                log.error("Provider '%s' skipped: %s", name, exc)
        return providers

    async def reconfigure(self, config: AIConfig) -> dict[str, Any]:
        """Apply a new AI config in place (WebUI model/provider editing).

        Rebuilds providers and the model router while keeping this engine
        object — everything else in the process holds *this* reference, so no
        re-wiring is needed. Returns a small report for the operator.
        """
        if config.model_registry_path != self._registry_path or (
            self.model_registry is not None and config.enabled != self._managed_startup_enabled
        ):
            raise RegistryError("model_registry_mode_requires_restart")
        before_models = sorted(self.router.states)
        previous = dict(self._providers)
        self.config = config

        if self.model_registry is not None:
            new_providers = {}
        elif self._owned_providers:
            new_providers = self._build_providers(config)
        else:
            # Tests inject providers; keep them and add anything newly configured.
            new_providers = dict(previous)
            new_providers.update(self._build_providers(config))

        self.router = ModelRouter(
            specs=[
                ModelSpec(
                    name=m.name,
                    provider=m.provider,
                    model=m.model,
                    enabled=m.enabled,
                )
                for m in config.models
            ],
            providers=new_providers,
            rate_limit_cooldown=config.cooldown.rate_limit_seconds,
            server_error_cooldown=config.cooldown.server_error_seconds,
            retry_backoff_seconds=config.cooldown.retry_backoff_seconds,
            retry_backoff_max_seconds=config.cooldown.retry_backoff_max_seconds,
            event_listener=self._router_event_listener,
            usage=self._usage,
        )
        dropped = [name for name in previous if name not in new_providers]
        self._providers = new_providers
        self.enabled = bool(
            config.enabled and (self.router.model_count > 0 or self.model_registry is not None)
        )
        # The context window (max history, system prompt length) is read off the
        # ConversationManager, which captured ``config.context`` at construction —
        # push the new value so a WebUI edit takes effect without a restart.
        self.conversations._config = config.context  # noqa: SLF001 - same object held by everyone

        if self._owned_providers:
            for name in dropped:
                closer = getattr(previous[name], "close", None)
                if closer is None:
                    continue
                try:
                    await closer()
                except Exception:  # noqa: BLE001 - a stuck client must not block the save
                    self.log.warning("Provider '%s' failed to close cleanly", name)

        models_now = sorted(self.router.states)
        report: dict[str, Any] = {
            "enabled": self.enabled,
            "models": models_now,
            "models_added": sorted(set(models_now) - set(before_models)),
            "models_removed": sorted(set(before_models) - set(models_now)),
            "providers": sorted(new_providers),
            "providers_dropped": dropped,
        }
        self.log.info(
            "[AI] reconfigured: enabled=%s models=%s providers=%s",
            report["enabled"],
            ", ".join(models_now) or "-",
            ", ".join(sorted(new_providers)) or "-",
        )
        return report

    # ------------------------------------------------------------ main API

    def build_messages(
        self,
        history: list[ChatMessage],
        user_text: str,
        *,
        system_extra: str | None = None,
    ) -> list[ChatMessage]:
        """Compose the full prompt: system prompt (+extras) + history + user."""
        system_text = self.config.system_prompt.strip()
        extra = system_extra.strip() if system_extra else ""
        if extra:
            system_text = f"{system_text}\n\n{extra}" if system_text else extra
        messages: list[ChatMessage] = []
        if system_text:
            messages.append(ChatMessage.system(system_text))
        messages.extend(history)
        messages.append(ChatMessage.user(user_text))
        return messages

    async def chat(self, request: AIRequest) -> AIResponse:
        """Raw routed chat (no session handling). Raises AIError on failure."""
        self._maybe_trace(request)
        if self.model_registry is not None:
            if not self.enabled:
                raise RegistryError("managed_ai_disabled")
            response = await self.model_registry.chat(request)
            if not self.enabled:
                raise RegistryError("managed_ai_disabled")
            return response
        return await self.router.chat(self._with_default_max_tokens(request))

    def _with_default_max_tokens(self, request: AIRequest) -> AIRequest:
        """Apply the configured output budget to calls that don't pin their own.

        A reasoning model can burn its whole completion on ``reasoning_content``
        and return empty content (finish=length); an explicit budget bounds that
        and, combined with the router's empty-response failover, limits the
        blast radius. Callers that need a specific cap (observer, sandbox) set
        ``max_tokens`` themselves and are left untouched.
        """
        if request.max_tokens is None and self.config.max_tokens > 0:
            return request.model_copy(update={"max_tokens": self.config.max_tokens})
        return request

    def _maybe_trace(self, request: AIRequest) -> None:
        """Emit one prompt-trace line per model request (OI-01 的真实路径收口）。

        为什么在引擎里而不是在调用方：全仓 ``engine.chat`` 有二十多个调用点（角色回合、
        工具决策、Agent、视觉、记忆抽取…），靠逐个包一层，漏一个就等于漏一条证据——
        生产上已经漏过一次（工具循环那条路）。

        **默认开启、显式关闭（opt-out）**：不设任何标记的请求也发射，只有测试用
        ``metadata["prompt_trace"] = False`` 关掉。依赖调用方自觉打标记的 opt-in 只是把
        漏洞从“调用点”搬到“标记”上——新加一个调用点仍然会漏。

        调用方可以额外给 ``metadata["prompt_trace_detail"]`` 送更细的分段（真实 QQ 路径的
        ``character`` 粒度）；不给就按请求 messages 粗粒度切段，并如实标注粒度。
        失败**至少 WARNING 并带原因**：观测手段的失败不许再静默（之前只有 debug）。
        """
        metadata = dict(getattr(request, "metadata", None) or {})
        if metadata.get("prompt_trace") is False:
            return
        detail = dict(metadata.get("prompt_trace_detail") or {})
        detail["audience_scope"] = str(
            metadata.get("audience_scope") or detail.get("audience_scope") or ""
        )
        # R-10/R-11：受众 id 与归属字段由调用方交进来，记录层统一派生一次；
        # 引擎不另算一个受众串，否则就是第二个真值。
        for key in (
            "character_id",
            "user_id",
            "group_id",
            "audience_scope_absent_reason",
            "parent_trace_id",
            "trace_id_absent_reason",
            "turn_id_absent_reason",
            "job_id",
        ):
            if key in metadata and key not in detail:
                detail[key] = metadata[key]
        purpose = str(metadata.get("purpose") or detail.get("purpose") or "")
        turn_id = str(metadata.get("trace_id") or metadata.get("turn_id") or "")
        try:
            from app.sandbox.prompt_trace import emit_detail

            messages = list(getattr(request, "messages", []) or [])
            if not detail.get("sections"):
                # 没有细分段的调用方（工具循环、记忆抽取、视觉…）按 messages 粗切，
                # 并把粒度如实写进记录——**不假装**有逐段 id。
                detail["sections"] = _coarse_sections(messages)
                detail.setdefault("prompt_path", "engine")
                detail.setdefault("segment_attribution", _COARSE_ATTRIBUTION)
            emit_detail(
                self.log,
                detail,
                messages=messages,
                purpose=purpose,
                model=str(getattr(request, "model", "") or ""),
                turn_id=turn_id,
            )
        except Exception:  # noqa: BLE001 - 观测失败绝不打断这一轮
            self.log.warning(
                "[PromptTrace] failed to emit trace (purpose=%s) — observability degraded",
                purpose or "-",
                exc_info=True,
            )

    async def chat_in_session(
        self,
        session_id: str,
        user_text: str,
        *,
        system_extra: str | None = None,
    ) -> AIResponse:
        """Session-aware chat: context in, both turns recorded on success.

        The user turn is only persisted after a successful response, so a
        failed request never leaves an unanswered turn in the history.
        """
        history = await self.conversations.get_context(session_id)
        messages = self.build_messages(history, user_text, system_extra=system_extra)
        request = AIRequest(messages=messages, temperature=self.config.default_temperature)
        request = self._with_default_max_tokens(request)

        self.log.info(
            "Chat session=%s prompt_messages=%d history=%d", session_id, len(messages), len(history)
        )
        response = await self.chat(request)

        if response.content.strip():
            await self.conversations.append_user_message(session_id, user_text)
            await self.conversations.append_assistant_message(session_id, response.content)
        else:
            self.log.warning("Empty response for session=%s — context not updated", session_id)
        return response

    async def clear_session(self, session_id: str) -> None:
        await self.conversations.clear_context(session_id)

    # ------------------------------------------------------------ lifecycle

    async def close(self) -> None:
        for provider in self._providers.values():
            try:
                await provider.close()
            except Exception:  # noqa: BLE001
                self.log.exception("Provider '%s' failed to close", getattr(provider, "name", "?"))
        if self._owned_providers:
            self._providers.clear()


__all__ = ["AIEngine", "AIError"]
