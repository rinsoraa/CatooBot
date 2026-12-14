"""Plugin discovery and loading.

v0.1 scans two static locations at startup:

* ``app/plugins/builtin/``  — shipped with CatooBot
* ``plugins/`` (project root) — user plugins, one module or package each

Every plugin must ship a ``plugin.json`` manifest next to its code
(:mod:`app.plugins.manifest`); a plugin without a valid manifest is refused.
The plugin receives a capability-gated :class:`~app.plugins.api.PluginApi`, and
its failures (load / unload / refused capabilities) are counted per plugin.

Dynamic loading / hot reload is a later milestone; the loader is structured so
``load_plugin`` can be reused by a future management API.
"""

from __future__ import annotations

import hashlib
import importlib
import inspect
import logging
import pkgutil
import re
import sys
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.config.settings import project_path
from app.core.exceptions import PluginError
from app.plugins.api import PluginApi
from app.plugins.base import Plugin
from app.plugins.manifest import (
    MANIFEST_NAME,
    PluginManifest,
    PluginManifestError,
    load_manifest,
    manifest_path_for,
)

if TYPE_CHECKING:
    from app.core.bot import Bot

_BUILTIN_PKG = "app.plugins.builtin"


@dataclass(frozen=True)
class InstalledPlugin:
    """One plugin directory on disk (scanned without importing it)."""

    plugin_id: str
    dir_name: str
    module_name: str
    is_package: bool
    manifest: PluginManifest


def version_tuple(value: str) -> tuple[int, int, int]:
    """``"1.2.3"`` → ``(1, 2, 3)`` (manifests validate the shape already)."""
    parts = value.split(".")
    if len(parts) != 3:
        return (0, 0, 0)
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return (0, 0, 0)


_ABS_PATH_PATTERNS = (
    # Windows drive path: C:\dir\file.py
    re.compile(r"[A-Za-z]:[\\/][^\s'\")\]}>,;]*"),
    # UNC path: \\server\share\file
    re.compile(r"\\\\[^\s'\")\]}>,;]+"),
    # POSIX absolute path with at least one directory: /usr/lib/x.py
    re.compile(r"/(?:[A-Za-z0-9._-]+/)+[^\s'\")\]}>,;]*"),
)


def scrub_message(text: str, *, limit: int = 160) -> str:
    """Make a failure message safe to put in an HTTP response (D31).

    Paths become ``<path>`` and the text is collapsed/truncated: an admin needs
    a sentence they can act on, not a Python exception with machine coordinates.
    The raw ``str(exc)`` stays in the log, where it is useful and not public.
    """
    cleaned = str(text)
    for pattern in _ABS_PATH_PATTERNS:
        cleaned = pattern.sub("<path>", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 3] + "..."
    return cleaned


def code_fingerprint(target: Path) -> str:
    """sha256 over a plugin's *code* files (relative path + contents, sorted).

    Used to answer one question honestly: is the code running in this process
    still the code on disk? A manifest version number cannot answer it when
    ``sys.modules`` hands back a cached module (V35-08 片 1b / audit①).

    Scope is deliberately narrow — ``plugin.json`` plus ``**/*.py``, excluding
    ``__pycache__``. Anything wider (bytecode, or a runtime cache the plugin
    writes into its own directory) would make the fingerprint of a perfectly
    fresh load differ from disk immediately, i.e. ``code_state`` would be
    permanently ``stale`` and the whole signal useless.
    """
    digest = hashlib.sha256()
    if target.is_dir():
        files = sorted(
            path
            for path in target.rglob("*")
            if path.is_file()
            and "__pycache__" not in path.parts
            and (path.suffix == ".py" or path.name == MANIFEST_NAME)
        )
        for path in files:
            digest.update(path.relative_to(target).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    elif target.is_file():
        digest.update(target.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(target.read_bytes())
    return digest.hexdigest()


class PluginLoader:
    def __init__(
        self, bot: Bot, user_plugin_dir: str | Path | None = None, *, trusted_types=None
    ) -> None:
        self._bot = bot
        self._trusted_types = trusted_types
        self._log = logging.getLogger("CatooBot.Plugin")
        self._audit = logging.getLogger("CatooBot.Plugins.Audit")
        self._loaded: dict[str, Plugin] = {}
        self._failures: dict[str, int] = {}
        self._user_dir = project_path(user_plugin_dir or "plugins")
        #: manifest id -> on-disk entry (installed but not necessarily loaded)
        self._installed: dict[str, InstalledPlugin] = {}
        #: plugin.name (class attribute) -> manifest id
        self._ids: dict[str, str] = {}
        #: manifest id -> epoch ms of the successful load
        self._loaded_at: dict[str, int] = {}
        #: manifest id (or dir name when unreadable) -> last error
        self._errors: dict[str, dict[str, str]] = {}
        #: manifest id -> code fingerprint + manifest version captured at load.
        #: Code identity, not the on-disk manifest label: after files change
        #: under a cached module those two disagree (V35-08 1b / audit①).
        #: Lives as long as the *cached module*, not as long as one instance:
        #: re-enabling a cached module must not relabel old code with new disk
        #: values, so release deliberately does NOT clear these.
        self._code_sha256: dict[str, str] = {}
        self._loaded_version: dict[str, str] = {}
        #: manifest id -> (api_version, capabilities) captured with that identity
        self._loaded_contract: dict[str, tuple[str, frozenset[str]]] = {}
        #: manifest id -> the module object the identity belongs to. A *different*
        #: object means a real re-import (new identity); the same object means the
        #: cached code is what runs, so its identity must not be re-labelled.
        self._loaded_module: dict[str, Any] = {}
        #: manifest id -> True when the loaded code no longer matches the disk
        self._code_stale: dict[str, bool] = {}
        #: instances whose ``on_unload`` already ran — the single source of the
        #: exact-once rule, shared by disable and shutdown (D18-5).
        self._unloaded: weakref.WeakSet[Any] = weakref.WeakSet()

    @property
    def loaded(self) -> dict[str, Plugin]:
        return dict(self._loaded)

    @property
    def installed(self) -> dict[str, InstalledPlugin]:
        return dict(self._installed)

    @property
    def errors(self) -> dict[str, dict[str, str]]:
        return {key: dict(value) for key, value in self._errors.items()}

    @property
    def loaded_at(self) -> dict[str, int]:
        return dict(self._loaded_at)

    @property
    def failure_counts(self) -> dict[str, int]:
        """Per-plugin failure counter (load / unload / capability refusals)."""
        return dict(self._failures)

    def plugin_by_id(self, plugin_id: str) -> Plugin | None:
        for name, current in self._ids.items():
            if current == plugin_id:
                return self._loaded.get(name)
        return None

    def plugin_id_of(self, plugin: Plugin) -> str | None:
        if plugin.manifest is not None:
            return plugin.manifest.id
        return self._ids.get(plugin.name)

    def missing_dependencies(self, manifest: PluginManifest) -> list[dict[str, str]]:
        """Dependencies that are absent or older than required (V35-08 D7)."""
        missing: list[dict[str, str]] = []
        for dependency in manifest.dependencies:
            entry = self._installed.get(dependency.id)
            if entry is None:
                missing.append(
                    {"id": dependency.id, "required": dependency.version, "installed": ""}
                )
                continue
            if dependency.version and version_tuple(entry.manifest.version) < version_tuple(
                dependency.version
            ):
                missing.append(
                    {
                        "id": dependency.id,
                        "required": dependency.version,
                        "installed": entry.manifest.version,
                    }
                )
        return missing

    # ------------------------------------------------------------ public API

    async def load_all(self) -> list[Plugin]:
        """Load builtin plugins, then user plugins from ``plugins/``."""
        if self._trusted_types is not None:
            for plugin_type in self._trusted_types:
                if plugin_type.name not in self._loaded:
                    await self.load_plugin(plugin_type())
            return list(self._loaded.values())
        plugins: list[Plugin] = []
        plugins.extend(await self._load_builtin())
        plugins.extend(await self._load_user_dir())
        if self._failures:
            self._log.warning("[Plugins] failure counts: %s", self._failures)
        return plugins

    async def load_plugin(self, plugin: Plugin) -> None:
        """Initialize one plugin instance: manifest → guarded api → on_load."""
        if self._trusted_types is not None and type(plugin) not in self._trusted_types:
            raise PluginError("candidate refuses untrusted in-process plugin")
        if plugin.name in self._loaded:
            raise PluginError(f"Plugin name '{plugin.name}' already loaded")
        manifest = self._manifest_for(plugin)
        plugin.manifest = manifest
        plugin.api = PluginApi(
            self._bot,
            manifest,
            log=self._audit,
            metrics=getattr(self._bot, "metrics", None),
        )
        plugin.bot = plugin.api
        # D28: identity belongs to the code that was actually imported, not to
        # a successful hook. Recording after ``on_load`` left the failed-first-
        # load branch with no baseline: the module stays cached, so a later
        # enable relabelled the running old code with the new disk version and
        # ``contract_drift`` had nothing to compare against (gate bypassed).
        self._record_code_identity(plugin, manifest)
        try:
            await plugin.on_load(plugin.api)
        except Exception as exc:  # noqa: BLE001 - a broken plugin must not kill startup
            self._count_failure(plugin.name)
            # on_load may have subscribed before failing; do not leak handlers.
            self._release(plugin)
            raise PluginError(f"Plugin '{plugin.name}' failed in on_load: {exc}") from exc

        # Auto-register @command-marked functions defined in the plugin module.
        module = sys.modules.get(type(plugin).__module__)
        if module is not None:
            registered = self._bot.commands.register_marked(vars(module), plugin=plugin.name)
            if registered:
                self._log.debug(
                    "Plugin '%s' registered %d command(s)", plugin.name, len(registered)
                )

        self._loaded[plugin.name] = plugin
        self._ids[plugin.name] = manifest.id
        self._loaded_at[manifest.id] = int(time.time() * 1000)
        self._errors.pop(manifest.id, None)
        self._record_code_identity(plugin, manifest)
        self._log.info(
            "Plugin loaded: %s v%s (%s, capabilities=%s)",
            plugin.name,
            plugin.version,
            manifest.id,
            ",".join(sorted(manifest.capabilities)),
        )

    async def call_unload(self, plugin: Plugin) -> str | None:
        """The ONE place a plugin's ``on_unload`` hook is invoked (D16, D18-5).

        Called by both management (``PluginManager.disable``) and shutdown
        (``unload_all``), so the exactly-once rule cannot be bypassed by taking
        the other path. The instance is marked as unloaded *even when the hook
        raises*: it did run, and non-idempotent teardown must not run twice —
        convergence is the job of the owner-based release, which retries.
        """
        if plugin in self._unloaded:
            self._log.info(
                "Plugin '%s' on_unload already ran for this instance, skipping", plugin.name
            )
            return None
        try:
            await plugin.on_unload()
            return None
        except Exception:  # noqa: BLE001 - a broken hook must not stop shutdown
            self._count_failure(plugin.name)
            self._log.exception("Plugin '%s' failed in on_unload", plugin.name)
            # D31: the log keeps the raw exception; the row/HTTP gets a sentence.
            message = "插件卸载钩子失败（详见 Core 日志）"
            plugin_id = self.plugin_id_of(plugin)
            if plugin_id:
                self.record_error(plugin_id, "plugin.load_failed", message)
            return message
        finally:
            self._unloaded.add(plugin)

    async def unload_all(self) -> None:
        for name, plugin in list(self._loaded.items()):
            error = await self.call_unload(plugin)
            if error is None:
                self._log.info("Plugin unloaded: %s", name)
            self._release(plugin)
            self._loaded.pop(name, None)

    def _count_failure(self, name: str) -> None:
        self._failures[name] = self._failures.get(name, 0) + 1
        metrics = getattr(self._bot, "metrics", None)
        if metrics is not None:
            metrics.inc("plugin_failures")

    def _manifest_for(self, plugin: Plugin) -> PluginManifest:
        try:
            return load_manifest(manifest_path_for(type(plugin)))
        except PluginManifestError as exc:
            self._count_failure(plugin.name)
            raise PluginError(f"Plugin '{plugin.name}' refused: {exc}") from exc

    def _release(self, plugin: Plugin) -> dict[str, Any]:
        """Drop everything a plugin registered; returns what was actually released.

        Without this, reloading a plugin leaves the previous instance still
        subscribed and every message gets handled once per stale instance.

        Ownership-based on purpose (V35-08 D11): builtin tools are owned by
        ``builtin`` and are therefore never removed because a plugin is released,
        even when their ``metadata.plugin`` names that plugin.

        Pure release: ``on_unload`` is called by :class:`PluginManager` exactly
        once beforehand (D16).

        A cleanup step that raises is reported as ``failed`` instead of being
        swallowed (V35-08 D18-1): the caller must keep the plugin "loaded" and
        surface the residual, or the UI claims "stopped" while the old job/tool
        can still run.
        """
        removed = self._bot.event_bus.remove_owner(plugin)
        commands = self._bot.commands.unregister_plugin(plugin.name)
        plugin_id = self.plugin_id_of(plugin)
        jobs: list[str] = []
        tools: list[str] = []
        detached = False
        failed: list[str] = []
        if plugin_id:
            owner = f"plugin:{plugin_id}"
            conversation = getattr(self._bot, "conversation", None)
            if conversation is not None and hasattr(conversation, "unbind"):
                try:
                    detached = bool(conversation.unbind(owner))
                except Exception:  # noqa: BLE001 - release must not raise
                    self._count_failure(plugin.name)
                    failed.append("conversation_bind")
                    self._log.exception("Plugin '%s' failed to detach conversation", plugin.name)
            scheduler = getattr(self._bot, "scheduler", None)
            if scheduler is not None and hasattr(scheduler, "unregister_jobs_owned_by"):
                try:
                    jobs = scheduler.unregister_jobs_owned_by(owner)
                except Exception:  # noqa: BLE001
                    self._count_failure(plugin.name)
                    failed.append("scheduler_jobs")
                    self._log.exception("Plugin '%s' failed to release jobs", plugin.name)
            tool_runtime = getattr(self._bot, "tools", None)
            if tool_runtime is not None:
                try:
                    tools = tool_runtime.registry.unregister_owned_by(owner)
                except Exception:  # noqa: BLE001
                    self._count_failure(plugin.name)
                    failed.append("tools")
                    self._log.exception("Plugin '%s' failed to release tools", plugin.name)
        counts = {
            "subscriptions": int(removed),
            "commands": int(commands),
            "scheduler_jobs": len(jobs),
            "tools": len(tools),
            "conversation_bind": 1 if detached else 0,
            "failed": failed,
        }
        if any(
            counts[key]
            for key in ("subscriptions", "commands", "scheduler_jobs", "tools", "conversation_bind")
        ):
            self._log.debug("Plugin '%s' released %s", plugin.name, counts)
        return counts

    def release_plugin(self, plugin_id: str) -> dict[str, Any] | None:
        """Release one loaded plugin by manifest id (pure release, no hook).

        Returns ``None`` when the plugin is not loaded. The plugin stays in the
        loaded table when any cleanup step failed (V35-08 D18-1): reporting
        "not loaded" while its job/tool still run is exactly the lie this guard
        exists to prevent.
        """
        plugin = self.plugin_by_id(plugin_id)
        if plugin is None:
            return None
        counts = self._release(plugin)
        if counts.get("failed"):
            self._log.error(
                "Plugin '%s' release incomplete (%s); keeping it marked as loaded",
                plugin_id,
                ", ".join(counts["failed"]),
            )
            return counts
        self._loaded.pop(plugin.name, None)
        self._ids.pop(plugin.name, None)
        self._loaded_at.pop(plugin_id, None)
        return counts

    def record_error(self, plugin_id: str, code: str, message: str) -> None:
        """Remember the latest failure for ``plugin_id`` (surfaced by ``/plugins``).

        D31: ``message`` reaches the HTTP response, so it must be display-safe.
        Callers pass a human sentence (the raw ``str(exc)`` goes to the log), and
        this boundary scrubs absolute paths as a backstop — a plugin's own text
        (or a manifest error) must not leak machine paths through the API.
        """
        self._errors[plugin_id] = {"code": code, "message": scrub_message(message)}

    # ------------------------------------------------------ code identity

    def _entry_path(self, entry: InstalledPlugin) -> Path:
        root = self._resolved_user_dir()
        return root / entry.dir_name if entry.is_package else root / f"{entry.dir_name}.py"

    def _module_path_for(self, plugin: Plugin) -> Path | None:
        module = sys.modules.get(type(plugin).__module__)
        file = getattr(module, "__file__", None)
        if not file:
            return None
        path = Path(file).resolve()
        parent = path.parent
        # A package plugin's code is the whole directory (code + plugin.json);
        # a single-file plugin is just its own module file.
        return parent if (parent / MANIFEST_NAME).is_file() else path

    def _record_code_identity(self, plugin: Plugin, manifest: PluginManifest) -> None:
        """Capture the identity of the code that is *actually running*.

        On the first successful load in this process the identity is whatever is
        on disk. On a later load of an already-cached module the disk may have
        changed; then the old identity is kept (that is the code running) and
        ``code_state`` reports ``stale`` — never relabel old code as new.
        """
        target = self._module_path_for(plugin)
        if target is None:
            return
        try:
            fingerprint = code_fingerprint(target)
        except OSError:  # unreadable code: leave whatever we had recorded
            self._log.exception("Cannot fingerprint plugin '%s'", manifest.id)
            return
        module = sys.modules.get(type(plugin).__module__)
        recorded = self._code_sha256.get(manifest.id)
        same_module = module is not None and self._loaded_module.get(manifest.id) is module
        if recorded is None or not same_module or recorded == fingerprint:
            # First import in this process, a genuinely re-imported module, or an
            # unchanged tree → this IS the identity of the running code.
            self._code_sha256[manifest.id] = fingerprint
            self._loaded_version[manifest.id] = manifest.version
            self._loaded_contract[manifest.id] = (
                manifest.api_version,
                frozenset(manifest.capabilities),
            )
            self._loaded_module[manifest.id] = module
            return
        self._log.warning(
            "Plugin '%s' loaded from a cached module; disk code differs, keeping the"
            " identity of the running code (v%s)",
            manifest.id,
            self._loaded_version.get(manifest.id, "?"),
        )

    def code_state(self, plugin_id: str) -> str:
        """``fresh`` / ``stale`` / ``never_loaded`` (see ``_record_code_identity``)."""
        recorded = self._code_sha256.get(plugin_id)
        if recorded is None:
            return "never_loaded"
        entry = self._installed.get(plugin_id)
        if entry is None:
            return "stale"
        try:
            disk = code_fingerprint(self._entry_path(entry))
        except OSError:
            return "stale"
        return "fresh" if disk == recorded else "stale"

    def loaded_code_version(self, plugin_id: str) -> str | None:
        """Version of the code running in this process (None before any load)."""
        if self.plugin_by_id(plugin_id) is None:
            return None
        return self._loaded_version.get(plugin_id)

    def identity_version(self, plugin_id: str) -> str | None:
        """Version of the code this process imported for ``plugin_id`` (D30).

        Unlike ``loaded_code_version`` this survives a failed ``on_load``: the
        module stays cached, so it is the version that *would* run. It is the
        only honest side of the "did the version number change?" question —
        never the disk manifest, which is compared against it.
        """
        return self._loaded_version.get(plugin_id)

    def contract_drift(self, plugin_id: str) -> dict[str, object] | None:
        """``api_version``/``capabilities`` changes since the running code loaded."""
        recorded = self._loaded_contract.get(plugin_id)
        entry = self._installed.get(plugin_id)
        if recorded is None or entry is None:
            return None
        api_version, capabilities = recorded
        disk_api, disk_caps = entry.manifest.api_version, frozenset(entry.manifest.capabilities)
        if api_version == disk_api and capabilities == disk_caps:
            return None
        return {
            "loaded_api_version": api_version,
            "disk_api_version": disk_api,
            "loaded_capabilities": sorted(capabilities),
            "disk_capabilities": sorted(disk_caps),
        }

    # ------------------------------------------------------------- scanning

    async def _load_builtin(self) -> list[Plugin]:
        return await self._load_package(_BUILTIN_PKG, origin="builtin")

    def _resolved_user_dir(self) -> Path:
        root = self._user_dir
        if not root.is_absolute():
            root = Path(__file__).resolve().parent.parent.parent / root
        return root

    def user_plugin_dir(self) -> Path:
        """Absolute path of the user plugin directory (installer target)."""
        return self._resolved_user_dir()

    def refresh(self) -> None:
        """Re-read every manifest in the user directory — **never imports** (§11).

        Install-class operations change the directory behind the loader's back;
        after the move, ``/plugins`` must list the new state. Rescanning only
        reads ``plugin.json``: importing here would execute third-party code on
        install, which is exactly what the "no auto-run" rule forbids (§5.4).
        """
        self._installed.clear()
        root = self._resolved_user_dir()
        if not root.is_dir():
            return
        for info in sorted(pkgutil.iter_modules([str(root)]), key=lambda m: m.name):
            if info.name.startswith("_"):
                continue
            self._scan_entry(root, info)

    def _disabled_ids(self) -> set[str]:
        config = getattr(self._bot, "config", None)
        plugins = getattr(config, "plugins", None)
        return {str(item) for item in (getattr(plugins, "disabled", None) or [])}

    def _scan_entry(self, root: Path, info: pkgutil.ModuleInfo) -> InstalledPlugin | None:
        """Read one plugin's manifest *without* importing it (V35-08 片 1).

        Reading first is what lets a disabled plugin stay installed-but-unloaded:
        importing it to discover its id would already run module-level code.
        """
        manifest_path = (
            root / info.name / MANIFEST_NAME if info.ispkg else root / f"{info.name}.json"
        )
        try:
            manifest = load_manifest(manifest_path)
        except PluginManifestError as exc:
            self._errors[f"dir:{info.name}"] = {
                "code": "plugin.manifest_invalid",
                "message": scrub_message(str(exc)),
            }
            self._count_failure(info.name)
            self._log.error("Plugin from directory %s refused: %s", info.name, exc)
            return None
        existing = self._installed.get(manifest.id)
        if existing is not None:
            message = f"duplicate plugin id {manifest.id!r}: {existing.dir_name} / {info.name}"
            self._errors[manifest.id] = {
                "code": "plugin.manifest_invalid",
                "message": message,
            }
            self._count_failure(info.name)
            self._log.error(message)
            return None
        entry = InstalledPlugin(
            plugin_id=manifest.id,
            dir_name=info.name,
            module_name=info.name,
            is_package=bool(info.ispkg),
            manifest=manifest,
        )
        self._installed[manifest.id] = entry
        return entry

    async def _load_user_dir(self) -> list[Plugin]:
        root = self._resolved_user_dir()
        if not root.is_dir():
            self._log.info("User plugin directory %s not found, skipping", root)
            return []
        # This is a full rescan of the same directory, so the installed table
        # must start empty exactly like ``refresh()``. Without this a second
        # ``load_all()`` (WebUI "reload_plugins", admin.py: unload_all→load_all)
        # found the ids from the previous scan still installed and refused the
        # built-in chat/minecraft plugins as "duplicate plugin id" — the bot
        # then stopped replying until the process was restarted.
        self._installed.clear()
        disabled = self._disabled_ids()
        sys.path.insert(0, str(root))
        loaded: list[Plugin] = []
        try:
            modules = [
                info
                for info in sorted(pkgutil.iter_modules([str(root)]), key=lambda m: m.name)
                if not info.name.startswith("_")
            ]
            # Phase 1: read every manifest first, so the installed table is
            # complete before any dependency is checked. Otherwise a plugin whose
            # dependency sorts after it would be "missing" purely because of the
            # directory name (V35-08 D18-3).
            entries: list[tuple[pkgutil.ModuleInfo, InstalledPlugin]] = []
            for info in modules:
                entry = self._scan_entry(root, info)
                if entry is not None:
                    entries.append((info, entry))
            # Phase 2: load in the same order, now dependency-aware.
            for info, entry in entries:
                if entry.plugin_id in disabled:
                    self._log.info(
                        "Plugin '%s' disabled in config, staying installed but unloaded",
                        entry.plugin_id,
                    )
                    continue
                missing = self.missing_dependencies(entry.manifest)
                if missing:
                    names = ", ".join(item["id"] for item in missing)
                    self._errors[entry.plugin_id] = {
                        "code": "plugin.dependency_missing",
                        "message": f"missing dependencies: {names}",
                    }
                    self._count_failure(entry.manifest.name)
                    self._log.error("Plugin '%s' skipped: missing %s", entry.plugin_id, names)
                    continue
                try:
                    module = importlib.import_module(info.name)
                    loaded.extend(await self._load_module(module, origin=f"user:{info.name}"))
                    if info.ispkg:
                        # Package plugins may define their Plugin class in a
                        # submodule (e.g. plugins/chat/plugin.py).
                        loaded.extend(
                            await self._load_submodules(module, origin=f"user:{info.name}")
                        )
                except Exception:  # noqa: BLE001
                    # D27: import/load failures are also an error the row must
                    # show — the id is known from the pre-read manifest.
                    # D31: sentence for the API, raw exception for the log.
                    self.record_error(
                        entry.plugin_id, "plugin.load_failed", "插件加载失败（详见 Core 日志）"
                    )
                    self._log.exception("Failed to load user plugin module '%s'", info.name)
        finally:
            sys.path.remove(str(root))
        return loaded

    async def load_installed(self, plugin_id: str) -> Plugin:
        """Import + load one already-scanned plugin by manifest id (enable path)."""
        if self._trusted_types is not None:
            raise PluginError("candidate disables installed plugin imports")
        entry = self._installed.get(plugin_id)
        if entry is None:
            raise PluginError(f"plugin {plugin_id!r} is not installed")
        root = self._resolved_user_dir()
        inserted = str(root) not in sys.path
        if inserted:
            sys.path.insert(0, str(root))
        try:
            module = importlib.import_module(entry.module_name)
            modules = [module]
            if entry.is_package:
                for info in sorted(pkgutil.iter_modules(module.__path__), key=lambda m: m.name):
                    if info.name.startswith("_"):
                        continue
                    modules.append(importlib.import_module(f"{module.__name__}.{info.name}"))
            for candidate in modules:
                for _, cls in inspect.getmembers(candidate, inspect.isclass):
                    if (
                        not issubclass(cls, Plugin)
                        or cls is Plugin
                        or cls.__module__ != candidate.__name__
                    ):
                        continue
                    if getattr(cls, "abstract", False):
                        continue
                    try:
                        manifest = load_manifest(manifest_path_for(cls))
                    except PluginManifestError:
                        continue
                    if manifest.id != plugin_id:
                        continue
                    plugin = cls()
                    await self.load_plugin(plugin)
                    return plugin
        finally:
            if inserted:
                sys.path.remove(str(root))
        raise PluginError(f"plugin {plugin_id!r} has no Plugin class for that manifest")

    async def _load_submodules(self, package, origin: str) -> list[Plugin]:
        """Scan one level of a package's submodules for Plugin subclasses."""
        loaded: list[Plugin] = []
        for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name):
            if info.name.startswith("_"):
                continue
            module = importlib.import_module(f"{package.__name__}.{info.name}")
            loaded.extend(await self._load_module(module, origin=f"{origin}:{info.name}"))
        return loaded

    async def _load_package(self, package_name: str, origin: str) -> list[Plugin]:
        loaded: list[Plugin] = []
        try:
            package = importlib.import_module(package_name)
        except ImportError:
            return []
        for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda m: m.name):
            if info.name.startswith("_"):
                continue
            module = importlib.import_module(f"{package_name}.{info.name}")
            loaded.extend(await self._load_module(module, origin=f"{origin}:{info.name}"))
        return loaded

    async def _load_module(self, module, origin: str) -> list[Plugin]:
        """Instantiate Plugin subclasses found in a module and load them."""
        loaded: list[Plugin] = []
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if not issubclass(cls, Plugin) or cls is Plugin or cls.__module__ != module.__name__:
                continue
            if getattr(cls, "abstract", False):
                continue
            plugin = cls()
            try:
                await self.load_plugin(plugin)
                loaded.append(plugin)
            except PluginError as exc:
                # D27: a failed startup load must be visible in ``/plugins``.
                # Logging alone left ``error=null`` for exactly the state where
                # the user needs a reason ("enabled but not loaded").
                plugin_id = self.plugin_id_of(plugin)
                if plugin_id:
                    # D31: the sentence, not the exception text (which the
                    # line below still logs in full).
                    self.record_error(
                        plugin_id, "plugin.load_failed", "插件加载失败（详见 Core 日志）"
                    )
                self._log.error("Skipping plugin from %s: %s", origin, exc)
        return loaded
