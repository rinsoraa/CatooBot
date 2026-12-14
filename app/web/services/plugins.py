"""Admin service for plugin management (V35-08 片 1).

Routes stay thin: validate input, call this service, shape the envelope. The
lifecycle rules (order of release, what "disabled" means, frozen reasons) live
in :mod:`app.plugins.lifecycle`, so the HTTP layer cannot drift from them.
"""

from __future__ import annotations

import logging
from typing import Any

from app.plugins.lifecycle import PluginManager


class PluginAdminService:
    def __init__(
        self,
        bot: Any,
        *,
        manager: PluginManager | None = None,
        overrides_path: Any = None,
    ) -> None:
        self.bot = bot
        self._log = logging.getLogger("CatooBot.Plugins.Manage")
        #: One manager per service instance → one single-flight set per process.
        #: ``overrides_path`` is the operator's override file (the same one the
        #: config page writes); tests inject a temp path so a disable never
        #: touches the real config (V35-08 D14).
        self.manager = manager or PluginManager(bot, overrides_path=overrides_path)

    def status(self) -> dict[str, Any]:
        return self.manager.status()

    async def enable(self, plugin_id: str) -> dict[str, Any]:
        return await self.manager.enable(plugin_id)

    async def disable(self, plugin_id: str, *, confirm: bool = False) -> dict[str, Any]:
        return await self.manager.disable(plugin_id, confirm=confirm)
