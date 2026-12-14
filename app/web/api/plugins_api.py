"""`/api/v1/plugins*` — 插件状态与启停（V35-08 片 1）。

三条路由，**不含卸载**（D9：第三方安装还没落地，卸载语义单独放片 1b）：

* ``GET  /api/v1/plugins``               → 五正交维度 + 展示字段
* ``POST /api/v1/plugins/{id}/enable``   → 进程内加载，不重启 Core
* ``POST /api/v1/plugins/{id}/disable``  → 顺序见 lifecycle：wait_idle → 解绑 →
  ``on_unload`` → 释放 → 写盘；超时 409 且零改动

写请求的会话与 CSRF 由 ``WebServer._auth_middleware`` 统一处理，这里不重复实现。
"""

from __future__ import annotations

from aiohttp import web

from app.plugins.lifecycle import PluginManageError
from app.web.api.common import API_PREFIX, json_endpoint, ok, read_json
from app.web.api_errors import ApiError
from app.web.routes.base import WebContext
from app.web.services.plugin_install import PluginInstallService
from app.web.services.plugins import PluginAdminService


def _plugin_error(exc: PluginManageError) -> ApiError:
    """Map a lifecycle refusal onto the contract envelope (1:1, no new codes)."""
    return ApiError(exc.status, exc.code, exc.message, detail=exc.detail)


class PluginsApiRoutes(WebContext):
    """`/api/v1/plugins*`."""

    @property
    def _plugins(self) -> PluginAdminService:
        service = getattr(self, "_plugin_admin", None)
        if service is None:
            config_admin = getattr(self, "_config_admin", None)
            service = PluginAdminService(
                self._bot,
                overrides_path=getattr(config_admin, "overrides_path", None),
            )
            self._plugin_admin = service
        return service

    @property
    def _install(self) -> PluginInstallService:
        """Install-class operations share the admin service's manager.

        One manager means one busy set and one overrides path: an import and an
        enable must see each other, or the mutual exclusion is only cosmetic.
        """
        service = getattr(self, "_plugin_install", None)
        if service is None:
            service = PluginInstallService(self._bot, manager=self._plugins.manager)
            self._plugin_install = service
        return service

    async def _v1_plugins_list(self, request: web.Request) -> web.Response:
        return ok(self._plugins.status(), request=request)

    async def _v1_plugin_enable(self, request: web.Request) -> web.Response:
        plugin_id = str(request.match_info["id"])
        try:
            data = await self._plugins.enable(plugin_id)
        except PluginManageError as exc:
            raise _plugin_error(exc) from exc
        return ok(data, request=request)

    async def _v1_plugin_disable(self, request: web.Request) -> web.Response:
        plugin_id = str(request.match_info["id"])
        body = await read_json(request, required=False)
        # Strict boolean: "confirm": "yes" / 1 must not count as confirmation.
        confirm = body.get("confirm") is True
        try:
            data = await self._plugins.disable(plugin_id, confirm=confirm)
        except PluginManageError as exc:
            raise _plugin_error(exc) from exc
        return ok(data, request=request)

    # ---------------------------------------------------------------- 片 1b

    async def _v1_plugins_preview(self, request: web.Request) -> web.Response:
        body = await read_json(request)
        try:
            data = await self._install.preview(body.get("path"))
        except PluginManageError as exc:
            raise _plugin_error(exc) from exc
        return ok(data, request=request)

    async def _v1_plugins_import(self, request: web.Request) -> web.Response:
        body = await read_json(request)
        expected = body.get("expected_sha256")
        try:
            data = await self._install.import_plugin(
                body.get("path"),
                expected_sha256=str(expected) if expected else None,
                confirm=body.get("confirm") is True,
            )
        except PluginManageError as exc:
            raise _plugin_error(exc) from exc
        return ok(data, request=request)

    async def _v1_plugin_rollback(self, request: web.Request) -> web.Response:
        plugin_id = str(request.match_info["id"])
        body = await read_json(request, required=False)
        version = body.get("version")
        try:
            data = await self._install.rollback(
                plugin_id,
                version=str(version) if version else None,
                confirm=body.get("confirm") is True,
            )
        except PluginManageError as exc:
            raise _plugin_error(exc) from exc
        return ok(data, request=request)

    async def _v1_plugin_uninstall(self, request: web.Request) -> web.Response:
        plugin_id = str(request.match_info["id"])
        body = await read_json(request, required=False)
        confirm = body.get("confirm")
        try:
            data = await self._install.uninstall(
                plugin_id, confirm=str(confirm) if isinstance(confirm, str) else None
            )
        except PluginManageError as exc:
            raise _plugin_error(exc) from exc
        return ok(data, request=request)

    def _register_v1_plugins(self, app: web.Application) -> None:
        wrap = json_endpoint
        app.router.add_get(f"{API_PREFIX}/plugins", wrap(self._v1_plugins_list))
        app.router.add_post(f"{API_PREFIX}/plugins/{{id}}/enable", wrap(self._v1_plugin_enable))
        app.router.add_post(f"{API_PREFIX}/plugins/{{id}}/disable", wrap(self._v1_plugin_disable))
        app.router.add_post(f"{API_PREFIX}/plugins/preview", wrap(self._v1_plugins_preview))
        app.router.add_post(f"{API_PREFIX}/plugins/import", wrap(self._v1_plugins_import))
        app.router.add_post(f"{API_PREFIX}/plugins/{{id}}/rollback", wrap(self._v1_plugin_rollback))
        app.router.add_post(
            f"{API_PREFIX}/plugins/{{id}}/uninstall", wrap(self._v1_plugin_uninstall)
        )
