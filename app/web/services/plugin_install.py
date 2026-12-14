"""Install-class admin service: path checks → installer (V35-08 片 1b).

The HTTP routes stay thin: parse the body, hand a raw path to this service. All
the "is this a thing we are willing to look at" decisions live here, in one
place, because the path is the only operator-supplied input on this endpoint:

* absolute path, exists, and is either a directory or a file whose *magic* says
  zip (the extension is not evidence — §5.1);
* within the size budget, and inside ``plugins.import_allowed_roots`` when that
  list is non-empty.

Nothing here reads file *contents* back to the client, and no response ever
contains the operator's absolute path (§14.3).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.config.settings import project_path
from app.plugins import archive
from app.plugins.archive import ArchiveError, Limits
from app.plugins.installer import PluginInstaller, PluginInstallError
from app.plugins.lifecycle import PluginManager

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.plugins.loader import PluginLoader


class PluginInstallService:
    def __init__(
        self,
        bot: Any,
        *,
        manager: PluginManager | None = None,
        overrides_path: Any = None,
        staging_root: Path | None = None,
        backup_root: Path | None = None,
    ) -> None:
        self.bot = bot
        self._log = logging.getLogger("CatooBot.Plugins.Install")
        self.manager = manager or PluginManager(bot, overrides_path=overrides_path)
        self._staging_root = staging_root
        self._backup_root = backup_root

    # ------------------------------------------------------------------ setup

    @property
    def loader(self) -> PluginLoader:
        return self.bot.plugins

    @property
    def limits(self) -> Limits:
        config = getattr(self.bot.config, "plugins", None)
        return Limits(
            max_bytes=int(getattr(config, "import_max_bytes", Limits.max_bytes)),
            max_file_bytes=int(getattr(config, "import_max_file_bytes", Limits.max_file_bytes)),
            max_entries=int(getattr(config, "import_max_entries", Limits.max_entries)),
        )

    @property
    def installer(self) -> PluginInstaller:
        installer = getattr(self, "_installer", None)
        if installer is None:
            installer = PluginInstaller(
                self.bot,
                loader=self.loader,
                manager=self.manager,
                staging_root=self._staging_root,
                backup_root=self._backup_root,
                limits=self.limits,
            )
            self._installer = installer
        else:
            installer.limits = self.limits
        return installer

    # ------------------------------------------------------------- public API

    async def preview(self, raw_path: Any) -> dict[str, Any]:
        source = self.resolve_source(raw_path)
        return await self._call(self.installer.preview(source))

    async def import_plugin(
        self,
        raw_path: Any,
        *,
        expected_sha256: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        source = self.resolve_source(raw_path)
        return await self._call(
            self.installer.install(source, expected_sha256=expected_sha256, confirm=confirm)
        )

    async def rollback(
        self, plugin_id: str, *, version: str | None = None, confirm: bool = False
    ) -> dict[str, Any]:
        return await self._call(
            self.installer.rollback(plugin_id, version=version, confirm=confirm)
        )

    async def uninstall(self, plugin_id: str, *, confirm: str | None = None) -> dict[str, Any]:
        return await self._call(self.installer.uninstall(plugin_id, confirm=confirm))

    # ------------------------------------------------------------ path checks

    def resolve_source(self, raw_path: Any) -> Path:
        """Validate the operator's path before a single byte is copied."""
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise PluginInstallError(
                "plugin.path_invalid", "缺少 path（必须是绝对路径的 zip 或目录）", status=400
            )
        path = Path(raw_path.strip()).expanduser()
        if not path.is_absolute():
            raise PluginInstallError(
                "plugin.path_invalid",
                "path 必须是绝对路径",
                status=400,
                detail={"path_is_absolute": False},
            )
        try:
            exists = path.exists()
        except OSError:
            exists = False
        if not exists:
            raise PluginInstallError(
                "plugin.path_invalid", "所选路径不存在", status=400, detail={"reason": "missing"}
            )
        if path.is_symlink():
            raise PluginInstallError(
                "plugin.path_invalid",
                "所选路径是符号链接，请选择真实文件或目录",
                status=400,
                detail={"reason": "symlink"},
            )
        limits = self.limits
        if path.is_dir():
            pass
        elif path.is_file():
            if not archive.is_zip(path):
                raise PluginInstallError(
                    "plugin.zip_invalid",
                    "所选文件不是 zip（魔数不符），请选择插件压缩包",
                    status=400,
                )
            size = path.stat().st_size
            if size > limits.max_bytes:
                raise PluginInstallError(
                    "plugin.source_too_large",
                    "所选文件超过 import_max_bytes 上限",
                    status=400,
                    detail={"max_bytes": limits.max_bytes, "size": size},
                )
        else:
            raise PluginInstallError(
                "plugin.path_invalid",
                "所选路径既不是普通文件也不是目录",
                status=400,
                detail={"reason": "not_a_file"},
            )
        self._check_allowed_roots(path)
        return path

    def _check_allowed_roots(self, path: Path) -> None:
        roots = [
            str(item)
            for item in (
                getattr(getattr(self.bot.config, "plugins", None), "import_allowed_roots", None)
                or []
            )
        ]
        if not roots:
            return
        resolved = path.resolve()
        for root in roots:
            try:
                resolved.relative_to(project_path(root).resolve())
            except (OSError, ValueError):
                continue
            return
        raise PluginInstallError(
            "plugin.path_forbidden",
            "所选路径不在允许导入的目录范围内",
            status=403,
            detail={"allowed_roots": [project_path(root).name for root in roots]},
        )

    # --------------------------------------------------------------- internal

    async def _call(self, awaitable: Any) -> dict[str, Any]:
        """Await the installer and translate archive refusals to the same class."""
        try:
            return await awaitable
        except ArchiveError as exc:
            raise PluginInstallError(
                exc.code, exc.message, status=exc.status, detail=exc.detail
            ) from exc
