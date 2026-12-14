"""Plugin lifecycle management (V35-08 片 1).

This module owns the *management* side of plugins — status rows, enable,
disable — on top of :class:`app.plugins.loader.PluginLoader` (discovery +
loading) and the persisted ``plugins.disabled`` list.

Deliberate boundaries (design v5, D1–D17):

* No uninstall endpoint exists (D9): bundled plugins carry no removable面.
* ``enable`` never changes ``minecraft.enabled`` — MC Stage-0 stays frozen.
* Releasing a plugin only touches resources *owned* by it (``plugin:<id>``):
  builtin tools and the 24 Minecraft tools are owned by ``builtin`` and survive
  a plugin disable (D-A).
* ``on_unload`` is called here, exactly once, and only after a *successful*
  ``on_load`` (D16). ``PluginLoader.release_plugin`` is a pure release step.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.config.overrides_io import mutate_overrides
from app.config.settings import project_path
from app.core.exceptions import PluginError
from app.plugins import locks
from app.plugins.loader import scrub_message

#: Shipped inside the release package (1.0.11 portable zip: plugins/ = 7 files,
#: 63,928 B). Declared, never inferred from the directory: third-party plugins
#: live in the same ``plugins/`` folder.
BUNDLED_PLUGIN_IDS: frozenset[str] = frozenset({"bot.catoo.chat", "bot.catoo.minecraft"})

#: Disabling these needs an explicit ``{"confirm": true}`` — chat is the only
#: entry point for QQ traffic, so switching it off silently is never intended.
CONFIRM_DISABLE_IDS: frozenset[str] = frozenset({"bot.catoo.chat"})

MINECRAFT_PLUGIN_ID = "bot.catoo.minecraft"

#: How long ``disable`` waits for the conversation side to go quiet before it
#: gives up with 409 ``plugin.in_flight`` (and changes nothing).
IN_FLIGHT_TIMEOUT_SECONDS = 10.0


def frozen_reason(bot: Any, plugin_id: str) -> str | None:
    """Why this plugin is frozen for business reasons, or ``None``.

    Single source for both ``/plugins.frozen`` and ``/tools.frozen``: the same
    ``minecraft.enabled`` the plugin itself reads (``plugins/minecraft/plugin.py``),
    so the cards cannot disagree with what the plugin actually does.
    """
    if plugin_id == MINECRAFT_PLUGIN_ID:
        minecraft = getattr(getattr(bot, "config", None), "minecraft", None)
        if not bool(minecraft and getattr(minecraft, "enabled", False)):
            return "Minecraft Stage-0 冻结：只展示，不连接世界（minecraft.enabled=false）"
    return None


class PluginManageError(Exception):
    """A management operation was refused; the API layer maps ``code``/``status``."""

    status = 409
    code = "plugin.error"

    def __init__(self, message: str, *, detail: Any = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


class PluginNotInstalledError(PluginManageError):
    status = 404
    code = "plugin.not_found"


class PluginBusyError(PluginManageError):
    status = 409
    code = "plugin.busy"


class PluginImportInProgressError(PluginManageError):
    """An install/rollback/uninstall holds the process-wide token (§11)."""

    status = 409
    code = "plugin.import_in_progress"


class PluginInFlightError(PluginManageError):
    status = 409
    code = "plugin.in_flight"


class PluginDependencyMissingError(PluginManageError):
    status = 409
    code = "plugin.dependency_missing"


class PluginConfirmRequiredError(PluginManageError):
    status = 400
    code = "plugin.confirm_required"


class PluginLoadError(PluginManageError):
    status = 500
    code = "plugin.load_failed"


class PluginPersistError(PluginManageError):
    status = 500
    code = "plugin.persist_failed"


class PluginReleaseError(PluginManageError):
    """Cleanup failed: the plugin stays loaded and nothing was persisted (D18-1)."""

    status = 500
    code = "plugin.release_failed"


class PluginRestartRequiredError(PluginManageError):
    """Cached old code + a changed manifest contract: restart before enabling (D23)."""

    status = 409
    code = "plugin.restart_required"


class PluginManager:
    """Status + enable/disable for installed plugins (one instance per bot)."""

    def __init__(
        self,
        bot: Any,
        *,
        overrides_path: Any = None,
        backup_root: Path | None = None,
    ) -> None:
        self._bot = bot
        self._log = logging.getLogger("CatooBot.Plugins.Manage")
        self._audit = logging.getLogger("CatooBot.Plugins.Audit")
        #: Where ``plugins.disabled`` is persisted. ``None`` means the process
        #: default (``OVERRIDES_PATH``); tests and other install roots inject
        #: their own path so an isolated run never writes the real one (D14).
        self._overrides_path = overrides_path
        #: Where update/uninstall put the previous code. Read-only here: the row
        #: only reports whether a rollback is possible (§9 `backup_version`).
        self._backup_root = (
            backup_root if backup_root is not None else project_path("runtime/plugin-backups")
        )
        #: plugin ids with an operation in flight (single-flight → 409 plugin.busy)
        self._busy: set[str] = set()

    # ------------------------------------------------------------------ status

    @property
    def loader(self) -> Any:
        return self._bot.plugins

    def _disabled_ids(self) -> set[str]:
        config = getattr(self._bot, "config", None)
        plugins = getattr(config, "plugins", None)
        return {str(item) for item in (getattr(plugins, "disabled", None) or [])}

    def _is_enabled(self, plugin_id: str) -> bool:
        return plugin_id not in self._disabled_ids()

    def _data_dir(self, plugin_id: str) -> str:
        """Relative data directory for ``plugin_id`` (§9 `data_dir`, D35).

        ``plugins.data_root`` makes the location injectable: the row must report
        where the data is, and an isolated test must be able to point that at a
        temp root instead of the repository's ``data/``.
        """
        config = getattr(self._bot, "config", None)
        plugins_config = getattr(config, "plugins", None)
        root = str(getattr(plugins_config, "data_root", "data/plugins") or "data/plugins")
        root = root.replace("\\", "/").rstrip("/")
        return f"{root}/{plugin_id}"

    def _backup_version(self, plugin_id: str) -> str | None:
        """Version available for rollback, or None (§9 `backup_version`).

        Only a plain ``<version>`` directory counts: ``*.swapping`` and
        ``uninstalled-*`` are bookkeeping from a failed/replaced operation, not a
        version the operator can return to.
        """
        root = self._backup_root / plugin_id
        if not root.is_dir():
            return None
        versions = [
            item.name
            for item in root.iterdir()
            if item.is_dir()
            and not item.name.endswith(".swapping")
            and not item.name.startswith("uninstalled-")
        ]
        if not versions:
            return None
        from app.plugins.loader import version_tuple

        return sorted(versions, key=version_tuple)[-1]

    def _tool_counts(self, plugin_id: str) -> tuple[int, int]:
        tool_runtime = getattr(self._bot, "tools", None)
        if tool_runtime is None:
            return (0, 0)
        registry = tool_runtime.registry
        total = 0
        enabled = 0
        for tool in registry.all():
            if tool.metadata.plugin != plugin_id:
                continue
            total += 1
            if registry.is_enabled(tool.metadata.name):
                enabled += 1
        return (total, enabled)

    def _row(self, plugin_id: str) -> dict[str, Any]:
        entry = self.loader.installed[plugin_id]
        manifest = entry.manifest
        tool_count, tool_count_enabled = self._tool_counts(plugin_id)
        missing = {item["id"] for item in self.loader.missing_dependencies(manifest)}
        dependencies = [
            {
                "id": dependency.id,
                "version": dependency.version,
                "satisfied": dependency.id not in missing,
            }
            for dependency in manifest.dependencies
        ]
        reason = frozen_reason(self._bot, plugin_id)
        error = self.loader.errors.get(plugin_id)
        enabled = self._is_enabled(plugin_id)
        # Code identity (not the disk manifest label): D23(b) — a cached module
        # means the process may be running older code than what is on disk.
        loaded_plugin = self.loader.plugin_by_id(plugin_id)
        code_state = self.loader.code_state(plugin_id)
        loaded_version = self.loader.loaded_code_version(plugin_id)
        pending_restart = code_state == "stale"
        # D30: the disk version vs the version of the code this process
        # imported. Computed here so no frontend compares version strings.
        # Source is the identity snapshot (``_loaded_version``), NOT the
        # ``loaded_version`` accessor: the latter is None whenever nothing is
        # loaded, which would turn "no instance" into "no change".
        # None when this process never imported the plugin — there is nothing
        # to compare, and false would be a claim we cannot back.
        identity_version = self.loader.identity_version(plugin_id)
        version_changed = None if identity_version is None else identity_version != manifest.version
        return {
            "id": plugin_id,
            "name": manifest.name,
            "version": manifest.version,
            "version_changed": version_changed,
            "loaded_version": loaded_version,
            "code_state": code_state,
            "pending_restart": pending_restart,
            "api_version": manifest.api_version,
            "capabilities": sorted(manifest.capabilities),
            "author": manifest.author,
            "description": manifest.description,
            "installed": True,
            "enabled": enabled,
            "loaded": loaded_plugin is not None,
            "frozen": reason is not None,
            "frozen_reason": reason,
            "bundled": plugin_id in BUNDLED_PLUGIN_IDS,
            "uninstallable": plugin_id not in BUNDLED_PLUGIN_IDS,
            "dir": entry.dir_name,
            "data_dir": self._data_dir(plugin_id),
            "backup_version": self._backup_version(plugin_id),
            "loaded_at": self.loader.loaded_at.get(plugin_id),
            "tool_count": tool_count,
            "tool_count_enabled": tool_count_enabled,
            "dependencies": dependencies,
            "failure_count": int(self.loader.failure_counts.get(manifest.name, 0)),
            "error": dict(error) if error else None,
        }

    def status(self) -> dict[str, Any]:
        """``GET /plugins`` payload (bundled first, then by id)."""
        rows = [self._row(plugin_id) for plugin_id in self.loader.installed]
        rows.sort(key=lambda row: (not row["bundled"], row["id"]))
        return {
            "items": rows,
            "stats": {
                "total": len(rows),
                "enabled_count": sum(1 for row in rows if row["enabled"]),
                "disabled_count": sum(1 for row in rows if not row["enabled"]),
                "loaded_count": sum(1 for row in rows if row["loaded"]),
                "frozen_count": sum(1 for row in rows if row["frozen"]),
            },
        }

    # --------------------------------------------------------------- mutation

    def _begin(self, plugin_id: str) -> None:
        # D25/D31 (§11): an install-class operation owns the whole process while
        # it holds the token, so enable/disable must refuse *before* touching
        # anything — including before an ``on_load`` await could be interleaved.
        if locks.busy():
            raise PluginImportInProgressError(
                "正在导入或卸载插件，本次操作未执行，请稍后再试",
                detail={"holder": locks.holder(), "id": plugin_id},
            )
        self.mark_busy(plugin_id)

    def _end(self, plugin_id: str) -> None:
        self.clear_busy(plugin_id)

    #: Public aliases — the installer and the service layer use the same set.
    def mark_busy(self, plugin_id: str) -> None:
        if plugin_id in self._busy:
            raise PluginBusyError(
                f"插件 {plugin_id} 正在执行另一个操作，请稍后再试", detail={"id": plugin_id}
            )
        self._busy.add(plugin_id)

    def clear_busy(self, plugin_id: str) -> None:
        self._busy.discard(plugin_id)

    @property
    def busy_ids(self) -> frozenset[str]:
        return frozenset(self._busy)

    def is_enabled(self, plugin_id: str) -> bool:
        return self._is_enabled(plugin_id)

    def set_backup_root(self, path: Path) -> None:
        """Point ``backup_version`` at the same directory the installer uses.

        The row and the rollback endpoint must not disagree about where backups
        live: with an injected install root they would silently look at two
        different trees.
        """
        self._backup_root = path

    def persist_disabled(self, plugin_id: str, *, disabled: bool) -> None:
        """Public write path for ``plugins.disabled`` (still one implementation)."""
        self._persist_disabled(plugin_id, disabled=disabled)

    def _require_installed(self, plugin_id: str) -> Any:
        entry = self.loader.installed.get(plugin_id)
        if entry is None:
            raise PluginNotInstalledError(f"插件不存在：{plugin_id}", detail={"id": plugin_id})
        return entry

    def _persist_disabled(self, plugin_id: str, *, disabled: bool) -> None:
        """Write ``plugins.disabled`` under the shared overrides lock (D8/D13)."""

        def mutate(payload: dict[str, Any]) -> dict[str, Any]:
            section = payload.get("plugins")
            if not isinstance(section, dict):
                section = {}
            current = [str(item) for item in (section.get("disabled") or [])]
            if disabled:
                if plugin_id not in current:
                    current.append(plugin_id)
            else:
                current = [item for item in current if item != plugin_id]
            section["disabled"] = sorted(set(current))
            payload["plugins"] = section
            return payload

        mutate_overrides(mutate, path=self._overrides_path)
        # Keep the live config in step so /plugins reflects disk immediately.
        live = getattr(self._bot.config, "plugins", None)
        if live is not None:
            current = list(live.disabled)
            if disabled:
                if plugin_id not in current:
                    live.disabled.append(plugin_id)
            else:
                live.disabled[:] = [item for item in current if item != plugin_id]

    def _residuals(self, plugin_id: str) -> list[str]:
        """Resources still owned by the plugin — empty means the release is clean."""
        owner = f"plugin:{plugin_id}"
        residual: list[str] = []
        conversation = getattr(self._bot, "conversation", None)
        if conversation is not None and getattr(conversation, "bound_owner", "system") == owner:
            residual.append("conversation_bind")
        scheduler = getattr(self._bot, "scheduler", None)
        if scheduler is not None and hasattr(scheduler, "jobs_owned_by"):
            residual.extend(f"scheduler_job:{name}" for name in scheduler.jobs_owned_by(owner))
        tool_runtime = getattr(self._bot, "tools", None)
        if tool_runtime is not None and hasattr(tool_runtime.registry, "names_owned_by"):
            residual.extend(f"tool:{name}" for name in tool_runtime.registry.names_owned_by(owner))
        return residual

    async def _call_unload(self, plugin: Any, plugin_id: str) -> str | None:
        """Delegate to the loader's single hook entry (D16, D18-5).

        The marker lives on the loader, so the shutdown path (``unload_all``)
        and this management path share it — otherwise closing the software
        after a failed cleanup would run the hook a second time.
        """
        return await self.loader.call_unload(plugin)

    async def enable(self, plugin_id: str) -> dict[str, Any]:
        """Load a plugin and persist it as enabled; failed writes are compensated."""
        self._begin(plugin_id)
        try:
            entry = self._require_installed(plugin_id)
            loaded = self.loader.plugin_by_id(plugin_id) is not None
            if self._is_enabled(plugin_id) and loaded:
                return self._result(plugin_id, noop=True)

            # D23(b): running older code than the disk is allowed (reported
            # honestly via code_state/pending_restart), but a *changed contract*
            # must not be授权 under old code — only that case is refused.
            if self.loader.code_state(plugin_id) == "stale":
                drift = self.loader.contract_drift(plugin_id)
                if drift:
                    # D29: `error` means "the most recent attempt's reason".
                    # Without this line a refused enable left the row showing an
                    # older plugin.load_failed, so the UI could not tell the
                    # current blocker from a stale one.
                    self.loader.record_error(
                        plugin_id,
                        "plugin.restart_required",
                        "插件契约（api_version/能力）已变化，必须重启 Core 后再启用",
                    )
                    raise PluginRestartRequiredError(
                        "插件已更新，但本进程仍在跑旧代码且契约（api_version/能力）已变化，"
                        "必须重启 Core 后再启用",
                        detail=drift,
                    )

            missing = self.loader.missing_dependencies(entry.manifest)
            if missing:
                raise PluginDependencyMissingError(
                    "依赖缺失或版本不足：" + ", ".join(item["id"] for item in missing),
                    detail={"missing": missing},
                )

            try:
                plugin = await self.loader.load_installed(plugin_id)
            except PluginError as exc:
                # D31: the row and the error envelope get a sentence; the raw
                # exception (with machine paths) only goes to the log.
                self._log.error("Enable failed for plugin=%s: %s", plugin_id, exc)
                self.loader.record_error(
                    plugin_id, "plugin.load_failed", "插件加载失败（详见 Core 日志）"
                )
                raise PluginLoadError(
                    "插件加载失败（详见 Core 日志）", detail={"code": "plugin.load_failed"}
                ) from exc

            try:
                self._persist_disabled(plugin_id, disabled=False)
            except Exception as exc:  # noqa: BLE001
                unload_error = await self._call_unload(plugin, plugin_id)
                counts = self.loader.release_plugin(plugin_id) or {}
                residual = self._residuals(plugin_id)
                # A failed cleanup keeps the plugin in ``loaded`` (D18-1), so the
                # residual list here is a fact, not a guess.
                residual.extend(str(item) for item in (counts.get("failed") or []))
                if unload_error:
                    residual.append(f"on_unload:{unload_error}")
                self.loader.record_error(
                    plugin_id,
                    "plugin.persist_failed",
                    "写入启用清单失败，补偿"
                    + ("完成" if not residual else "未完成")
                    + "（详见 Core 日志）",
                )
                self._audit.warning(
                    "[Plugins.Audit] enable-persist-failed plugin=%s compensated=%s residual=%s",
                    plugin_id,
                    not residual,
                    residual,
                )
                raise PluginPersistError(
                    "写入启用清单失败（详见 Core 日志）",
                    detail={
                        "compensated": not residual,
                        "residual": residual,
                        "applied": False,
                    },
                ) from exc

            self._audit.warning("[Plugins.Audit] enabled plugin=%s loaded=true", plugin_id)
            return self._result(plugin_id, noop=False)
        finally:
            self._end(plugin_id)

    async def disable(self, plugin_id: str, *, confirm: bool = False) -> dict[str, Any]:
        """Unload a plugin, release what it owns, then persist the choice.

        Order is fixed (D10): ``wait_idle`` → unbind → ``on_unload`` → release →
        persist. Waiting comes *first* so a timeout (409) happens before anything
        changed — that is the only way "409 且零改动" can be true.
        """
        self._begin(plugin_id)
        try:
            self._require_installed(plugin_id)
            if plugin_id in CONFIRM_DISABLE_IDS and confirm is not True:
                raise PluginConfirmRequiredError(
                    f'停用 {plugin_id} 需要显式确认（body 传 {{"confirm": true}}）',
                    detail={"requires_confirm": True, "id": plugin_id},
                )

            plugin = self.loader.plugin_by_id(plugin_id)
            if not self._is_enabled(plugin_id) and plugin is None:
                return self._result(plugin_id, noop=True)

            conversation = getattr(self._bot, "conversation", None)
            if plugin is not None and conversation is not None:
                try:
                    await conversation.wait_idle(IN_FLIGHT_TIMEOUT_SECONDS)
                except TimeoutError as exc:
                    raise PluginInFlightError(
                        "还有回合在生成，本次停用未做任何改动，请稍后重试",
                        detail={"timeout_seconds": IN_FLIGHT_TIMEOUT_SECONDS},
                    ) from exc

            released: list[str] = []
            if conversation is not None and conversation.unbind(f"plugin:{plugin_id}"):
                released.append("conversation_bind")

            error: str | None = None
            if plugin is not None:
                error = await self._call_unload(plugin, plugin_id)
                counts = self.loader.release_plugin(plugin_id) or {}
                for key, label in (
                    ("subscriptions", "subscriptions"),
                    ("commands", "commands"),
                    ("scheduler_jobs", "scheduler_jobs"),
                    ("tools", "tools"),
                ):
                    if counts.get(key):
                        released.append(label)
                # A cleanup step that raised leaves resources alive; the plugin
                # stays loaded and we refuse to persist "disabled" (V35-08 D18-1).
                failed = list(counts.get("failed") or [])
                residual = self._residuals(plugin_id)
                if failed or residual:
                    message = (
                        "停用未完成：部分资源未能释放（" + ", ".join(failed or residual) + "）"
                    )
                    self.loader.record_error(plugin_id, "plugin.release_failed", message)
                    self._audit.warning(
                        "[Plugins.Audit] disable-release-failed plugin=%s failed=%s residual=%s",
                        plugin_id,
                        failed,
                        residual,
                    )
                    raise PluginReleaseError(
                        message,
                        detail={
                            "released": released,
                            "failed": failed,
                            "residual": residual,
                            "applied": False,
                        },
                    )

            try:
                self._persist_disabled(plugin_id, disabled=True)
            except Exception as exc:  # noqa: BLE001
                self._audit.warning(
                    "[Plugins.Audit] disable-persist-failed plugin=%s released=%s",
                    plugin_id,
                    released,
                )
                # D32: the response gets a sentence; the raw exception only the log.
                self._log.error("Disable persist failed for plugin=%s: %s", plugin_id, exc)
                raise PluginPersistError(
                    "写入停用清单失败（运行态已释放，磁盘未落；详见 Core 日志）",
                    detail={"applied": False, "released": released, "runtime": "released"},
                ) from exc

            self._audit.warning(
                "[Plugins.Audit] disabled plugin=%s released=%s error=%s",
                plugin_id,
                released,
                error or "-",
            )
            result = self._result(plugin_id, noop=False, released=released)
            if error:
                result["error"] = {"code": "plugin.load_failed", "message": scrub_message(error)}
            return result
        finally:
            self._end(plugin_id)

    def _result(
        self,
        plugin_id: str,
        *,
        noop: bool,
        released: list[str] | None = None,
    ) -> dict[str, Any]:
        row = self._row(plugin_id)
        return {
            "id": plugin_id,
            "enabled": row["enabled"],
            "loaded": row["loaded"],
            "noop": noop,
            # D22: one restart signal only — the always-false restart flag was
            # removed; `pending_restart` comes from the same row as /plugins.
            "loaded_version": row["loaded_version"],
            "version_changed": row["version_changed"],
            "code_state": row["code_state"],
            "pending_restart": row["pending_restart"],
            "tool_count": row["tool_count"],
            "tool_count_enabled": row["tool_count_enabled"],
            "released": list(released or []),
            "compensated": None,
            "residual": [],
            "error": row["error"],
        }
