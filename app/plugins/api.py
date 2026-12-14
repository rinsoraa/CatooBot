"""Capability guard + the bot surface a plugin actually receives (spec §88-§91).

``PluginApi`` is what the loader hands to a plugin (as ``bot``): the bot's
services pass through, but every surface that reaches outside the process is
gated by the plugin's manifest. Undeclared use is *refused*, logged to the
audit channel and counted — a plugin can never quietly reach further than it
says.

Gated surfaces:

===========================  ==================
capability                   surface
===========================  ==================
``send.group``               ``api.send_group_msg`` / ``api.send_msg(group_id=…)``
``send.private``             ``api.send_private_msg`` / ``api.send_msg(user_id=…)``
``api.call``                 ``api.call_api`` / any other BotApi method / ``bot.adapter``
``message.read``             ``bot.event_bus`` / ``api.on_message``
``schedule``                 ``bot.scheduler``
``tools``                    ``bot.tools``
``services``                 every other bot attribute (character, memory, sandbox, …)
===========================  ==================

``log`` / ``metrics`` / ``self_id`` are free (pure observability).
"""

from __future__ import annotations

import logging
from typing import Any

from app.plugins.manifest import PluginManifest

#: read-only bot attributes a plugin may use without declaring anything
FREE_ATTRIBUTES: frozenset[str] = frozenset({"log", "metrics", "self_id", "started_at"})

#: bot attributes that reach outside the process → the capability each needs
GATED_ATTRIBUTES: dict[str, str] = {
    "adapter": "api.call",
    "event_bus": "message.read",
    "scheduler": "schedule",
    "tools": "tools",
}


class PluginCapabilityError(Exception):
    """A plugin used a surface it did not declare in its manifest."""


class CapabilityGuard:
    """Answers one question: may this plugin use this capability, right now?"""

    def __init__(
        self,
        manifest: PluginManifest,
        *,
        log: logging.Logger | None = None,
        metrics: Any = None,
    ) -> None:
        self._manifest = manifest
        self._log = log or logging.getLogger("CatooBot.Plugins.Audit")
        self._metrics = metrics

    @property
    def manifest(self) -> PluginManifest:
        return self._manifest

    def require(self, capability: str, detail: str = "") -> None:
        """Pass silently when declared; refuse loudly when not."""
        if capability in self._manifest.capabilities:
            return
        self._log.warning(
            "[Plugins.Audit] capability denied — plugin=%s needs=%s detail=%s declared=%s",
            self._manifest.id,
            capability,
            detail or "?",
            sorted(self._manifest.capabilities),
        )
        if self._metrics is not None:
            self._metrics.inc("plugin_capability_denied")
        raise PluginCapabilityError(
            f"plugin '{self._manifest.id}' used '{capability}' "
            f"({detail or 'unknown call site'}) without declaring it in plugin.json"
        )


class _GuardedBotApi:
    """``BotApi`` with per-method capability checks (no silent raw calls)."""

    def __init__(self, api: Any, guard: CapabilityGuard) -> None:
        self._api = api
        self._guard = guard

    async def send_group_msg(self, group_id: int, message: Any) -> int:
        self._guard.require("send.group", "api.send_group_msg")
        return await self._api.send_group_msg(group_id, message)

    async def send_private_msg(self, user_id: int, message: Any) -> int:
        self._guard.require("send.private", "api.send_private_msg")
        return await self._api.send_private_msg(user_id, message)

    async def send_msg(
        self,
        message: Any,
        *,
        user_id: int | None = None,
        group_id: int | None = None,
    ) -> int:
        capability = "send.group" if group_id is not None else "send.private"
        self._guard.require(capability, "api.send_msg")
        return await self._api.send_msg(message, user_id=user_id, group_id=group_id)

    async def call_api(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        self._guard.require("api.call", f"api.call_api({action})")
        return await self._api.call_api(action, params, timeout)

    def __getattr__(self, name: str) -> Any:
        # Any other BotApi method (delete_msg, get_group_info, …) is a raw call.
        if name.startswith("_"):
            raise AttributeError(name)
        self._guard.require("api.call", f"api.{name}")
        return getattr(self._api, name)


class _GuardedScheduler:
    """Scheduler view that stamps the plugin as the job owner (V35-08 D11/D17).

    Ownership cannot be recorded by a helper alone: ``PluginApi.__getattr__``
    hands out real objects, so a plugin can call ``bot.scheduler.register_job``
    directly. Stamping at this boundary means every path — helper or direct —
    registers under ``plugin:<id>`` and is therefore releasable.
    """

    def __init__(self, scheduler: Any, manifest: PluginManifest, guard: CapabilityGuard) -> None:
        self._scheduler = scheduler
        self._owner = f"plugin:{manifest.id}"
        self._guard = guard

    def register_job(self, job: Any, **_ignored: Any) -> None:
        # owner is ours to set: a plugin-supplied owner= is discarded, never merged.
        self._guard.require("schedule", "scheduler.register_job")
        self._scheduler.register_job(job, owner=self._owner)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._scheduler, name)


class _GuardedConversation:
    """Conversation runtime view that stamps the plugin as the callback owner."""

    def __init__(self, conversation: Any, manifest: PluginManifest, guard: CapabilityGuard) -> None:
        self._conversation = conversation
        self._owner = f"plugin:{manifest.id}"
        self._guard = guard

    def bind(self, **kwargs: Any) -> None:
        self._guard.require("services", "conversation.bind")
        kwargs.pop("owner", None)  # the plugin never chooses its owner key
        self._conversation.bind(owner=self._owner, **kwargs)

    def unbind(self, *_args: Any, **_kwargs: Any) -> bool:
        return bool(self._conversation.unbind(self._owner))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._conversation, name)


class _GuardedRegistry:
    """Tool registry view: ``register`` records the plugin as owner + attribution."""

    def __init__(self, registry: Any, manifest: PluginManifest, guard: CapabilityGuard) -> None:
        self._registry = registry
        self._plugin_id = manifest.id
        self._guard = guard

    def register(self, tool: Any, **_ignored: Any) -> None:
        self._guard.require("tools", "tools.registry.register")
        self._registry.register(tool, plugin=self._plugin_id, owner=f"plugin:{self._plugin_id}")

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._registry, name)


class _GuardedToolContainer:
    """Wraps router/executor/orchestrator so ``.registry`` cannot leak the real one.

    ``ToolRuntime`` shares one registry with its router / executor / orchestrator,
    and each of those exposes it as a public attribute. Without this wrapper a
    plugin could reach the real registry through ``bot.tools.router.registry`` and
    register a tool whose owner defaults to ``builtin`` — a tool that no plugin
    release would ever clean up (V35-08 D18-2).
    """

    _MAX_DEPTH = 3

    def __init__(self, target: Any, registry: _GuardedRegistry, depth: int = 0) -> None:
        self._target = target
        self._registry = registry
        self._depth = depth

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name == "registry":
            return self._registry
        return _wrap_tool_value(getattr(self._target, name), self._registry, self._depth + 1)

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<guarded {type(self._target).__name__}>"


def _wrap_tool_value(value: Any, registry: _GuardedRegistry, depth: int = 0) -> Any:
    """Return ``value``, or a guarded view of it if it exposes the tool registry."""
    from app.tools.registry import ToolRegistry

    if value is None:
        return None
    if isinstance(value, ToolRegistry):
        return registry
    if depth >= _GuardedToolContainer._MAX_DEPTH:
        return value
    try:
        inner = getattr(value, "registry", None)
    except Exception:  # noqa: BLE001 - a property that raises is not a registry holder
        return value
    if isinstance(inner, ToolRegistry):
        return _GuardedToolContainer(value, registry, depth)
    return value


class _GuardedTools:
    """Tool runtime view; every path to the registry goes through the wrapper."""

    def __init__(self, tools: Any, manifest: PluginManifest, guard: CapabilityGuard) -> None:
        self._tools = tools
        self._manifest = manifest
        self._guard = guard

    def _guarded_registry(self) -> _GuardedRegistry:
        self._guard.require("tools", "tools.registry")
        return _GuardedRegistry(self._tools.registry, self._manifest, self._guard)

    @property
    def registry(self) -> _GuardedRegistry:
        return self._guarded_registry()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name == "registry":
            return self._guarded_registry()
        return _wrap_tool_value(getattr(self._tools, name), self._guarded_registry())


class PluginApi:
    """The bot a plugin sees: services pass through, the outside world is gated.

    Unknown names stay unknown (``AttributeError`` from the real bot) so a
    plugin cannot silently poke at internals we never classified.
    """

    def __init__(
        self,
        bot: Any,
        manifest: PluginManifest,
        *,
        log: logging.Logger | None = None,
        metrics: Any = None,
    ) -> None:
        self._bot = bot
        self.manifest = manifest
        self._guard = CapabilityGuard(manifest, log=log, metrics=metrics)
        # free attributes are bound here so __getattr__ never runs for them
        self.log = getattr(bot, "log", logging.getLogger("CatooBot.Plugin"))
        self.metrics = getattr(bot, "metrics", None)
        self.self_id = getattr(bot, "self_id", None)
        self.api = _GuardedBotApi(getattr(bot, "api", None), self._guard)

    # --------------------------------------------------------- helpers

    @property
    def owner(self) -> str:
        """The canonical resource-owner key for this plugin (V35-08 D17)."""
        return f"plugin:{self.manifest.id}"

    def on_message(self, handler: Any) -> Any:
        """Subscribe to incoming messages (needs ``message.read``)."""
        self._guard.require("message.read", "on_message()")
        return self._bot.event_bus.on("message", handler)

    async def send_group(self, group_id: int, message: Any) -> int:
        """Send into a group (needs ``send.group``)."""
        return await self.api.send_group_msg(group_id, message)

    async def send_private(self, user_id: int, message: Any) -> int:
        """Send to a user (needs ``send.private``)."""
        return await self.api.send_private_msg(user_id, message)

    async def call_api(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Raw OneBot action (needs ``api.call``)."""
        return await self.api.call_api(action, params, timeout)

    def schedule(self, job: Any) -> None:
        """Register a background job (needs ``schedule``). Sugar over the proxy."""
        self._guard.require("schedule", "schedule()")
        self._bot.scheduler.register_job(job, owner=self.owner)

    def register_tool(self, tool: Any) -> None:
        """Register a tool (needs ``tools``). Sugar over the proxy."""
        self._guard.require("tools", "register_tool()")
        self._bot.tools.registry.register(tool, plugin=self.manifest.id, owner=self.owner)

    # ------------------------------------------------------- pass-through

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        # Resource-bearing surfaces go through a proxy that stamps the owner, so
        # direct use and helper use both stay releasable (V35-08 D11).
        if name == "scheduler":
            self._guard.require("schedule", "bot.scheduler")
            target = getattr(self._bot, "scheduler", None)
            return None if target is None else _GuardedScheduler(target, self.manifest, self._guard)
        if name == "conversation":
            self._guard.require("services", "bot.conversation")
            target = getattr(self._bot, "conversation", None)
            return (
                None if target is None else _GuardedConversation(target, self.manifest, self._guard)
            )
        if name == "tools":
            self._guard.require("tools", "bot.tools")
            target = getattr(self._bot, "tools", None)
            return None if target is None else _GuardedTools(target, self.manifest, self._guard)
        if name in GATED_ATTRIBUTES:
            self._guard.require(GATED_ATTRIBUTES[name], f"bot.{name}")
            return getattr(self._bot, name)
        if name in FREE_ATTRIBUTES:
            return getattr(self._bot, name)
        self._guard.require("services", f"bot.{name}")
        return getattr(self._bot, name)

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<PluginApi {self.manifest.id} capabilities={sorted(self.manifest.capabilities)}>"
