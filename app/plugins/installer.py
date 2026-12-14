"""Transactional install / update / rollback / uninstall (V35-08 片 1b).

Everything here is about *files*: snapshot the operator's source, validate it,
move a validated tree into ``plugins/`` and keep enough state on disk that a
failure can be undone or honestly reported. Plugin code is never imported — that
only happens in :mod:`app.plugins.lifecycle` when someone explicitly enables it.

Two invariants drive the order of operations (design §5.2, §6, §7):

* ``plugins.disabled`` is written **before** the directory appears, so a crash
  between the two leaves "an id that is not installed" (harmless) rather than
  "an installed plugin that starts running on the next boot" (the thing this
  piece exists to prevent).
* once the commit starts there is no ``await``: the token is taken at the
  entry point and released in ``finally`` (D25), and the commit itself is plain
  filesystem work, so no coroutine can observe a half-moved plugin.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.config.settings import project_path
from app.plugins import archive, locks
from app.plugins.archive import ArchiveError, Limits
from app.plugins.lifecycle import BUNDLED_PLUGIN_IDS, PluginManageError
from app.plugins.loader import version_tuple
from app.plugins.manifest import PluginManifest

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.plugins.lifecycle import PluginManager
    from app.plugins.loader import PluginLoader

#: Namespace owned by the build. A third-party plugin there would sit inside the
#: "bundled, cannot be uninstalled" protection it did not earn (§5.3).
RESERVED_PREFIX = "bot.catoo."


class PluginInstallError(PluginManageError):
    """An install-class refusal; ``code``/``status`` come from the error table."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 409,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, detail=detail)
        self.code = code
        self.status = status


class _MoveFailed(OSError):
    """A directory move failed; ``mode`` says which primitive was in use (D34).

    ``rename`` = one atomic same-volume rename call. ``copy`` = the cross-volume
    fallback, which is **not** atomic and may leave a partially written
    destination — a failure report that omits this hides the difference that
    matters most.
    """

    def __init__(self, message: str, mode: str) -> None:
        super().__init__(message)
        self.mode = mode
        self.message = message


def _now_stamp() -> str:
    # Local clock: the directory name is read by an operator, not by a machine.
    return datetime.now().strftime("%Y%m%dT%H%M%S")


class PluginInstaller:
    """Install-class operations, serialised by one process-wide token."""

    def __init__(
        self,
        bot: Any,
        *,
        loader: PluginLoader,
        manager: PluginManager,
        staging_root: Path | None = None,
        backup_root: Path | None = None,
        limits: Limits | None = None,
    ) -> None:
        self._bot = bot
        self._log = logging.getLogger("CatooBot.Plugins.Install")
        # Same logger block 1 uses for enable/disable, so one grep finds every
        # management action that changed something (D37).
        self._audit = logging.getLogger("CatooBot.Plugins.Audit")
        self.loader = loader
        self.manager = manager
        self.staging_root = staging_root or project_path("runtime/plugin-staging")
        self.backup_root = backup_root or project_path("runtime/plugin-backups")
        self.limits = limits or Limits()
        self.plugins_root = loader.user_plugin_dir()
        # The row (`backup_version`) and this installer must look at one tree.
        if backup_root is not None:
            manager.set_backup_root(self.backup_root)

    # ------------------------------------------------------------------ paths

    def _path(self, *parts: str) -> Path:
        return self.plugins_root.joinpath(*parts)

    def backup_versions(self, plugin_id: str) -> list[str]:
        """Versions currently kept under ``runtime/plugin-backups/<id>/``."""
        root = self.backup_root / plugin_id
        if not root.is_dir():
            return []
        versions = [
            item.name
            for item in root.iterdir()
            if item.is_dir()
            and not item.name.endswith(".swapping")
            and not item.name.startswith("uninstalled-")
        ]
        return sorted(versions, key=version_tuple)

    def latest_backup(self, plugin_id: str) -> str | None:
        versions = self.backup_versions(plugin_id)
        return versions[-1] if versions else None

    # ------------------------------------------------------------- operation

    async def preview(self, source: Path) -> dict[str, Any]:
        """Parse the source into a report without installing anything."""
        label = f"preview:{uuid.uuid4().hex[:8]}"
        if not locks.acquire(label):
            raise self._busy_elsewhere()
        staging: Path | None = None
        try:
            # D40: staging creation is inside the guarded region. Outside it, a
            # failed mkdir left the process-wide token held forever and every
            # later install/enable answered "busy".
            staging = self._make_staging(label)
            digest, tree = self._snapshot_and_unpack(source, staging)
            root = archive.locate_plugin_root(tree)
            manifest = archive.read_manifest(root)
            directory = self._dir_name_or_none(manifest.id)
            installed = self.loader.installed.get(manifest.id)
            blocked = self._blocked(manifest.id, installed is not None)
            return {
                "action": "updated" if installed is not None else "installed",
                "id": manifest.id,
                "name": manifest.name,
                "version": manifest.version,
                "api_version": manifest.api_version,
                "capabilities": sorted(manifest.capabilities),
                "dependencies": self._dependencies(manifest),
                "blocked": blocked,
                "source_sha256": digest,
                "dir": directory,
                "installed_version": installed.manifest.version if installed else None,
            }
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            locks.release(label)

    async def install(
        self,
        source: Path,
        *,
        expected_sha256: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Install a new plugin, or update one that is already installed."""
        label = f"import:{uuid.uuid4().hex[:8]}"
        if not locks.acquire(label):
            raise self._busy_elsewhere()
        staging: Path | None = None
        digest: str | None = None
        plugin_id = "?"
        try:
            # D40: see preview() — the token must not outlive a failed mkdir.
            staging = self._make_staging(label)
            digest, tree = self._snapshot_and_unpack(source, staging)
            if expected_sha256 and expected_sha256 != digest:
                raise PluginInstallError(
                    "plugin.source_changed",
                    "所选文件在预检之后被修改，请重新预检后再导入",
                    detail={"expected": expected_sha256, "actual": digest},
                )
            root = archive.locate_plugin_root(tree)
            manifest = archive.read_manifest(root)
            plugin_id = manifest.id
            self._check_reserved(manifest.id)
            directory = archive.plugin_dir_name(manifest.id)
            entry = self.loader.installed.get(manifest.id)
            if entry is None:
                return self._commit_install(manifest, directory, root, digest)
            return self._commit_update(entry, manifest, directory, root, digest, confirm=confirm)
        except (ArchiveError, PluginInstallError) as exc:
            # D37: a refused import is a security-relevant event — it must leave a
            # line even though nothing changed on disk.
            self._audit.warning(
                "[Plugins.Audit] import-failed id=%s code=%s source_sha256=%s reason=%s",
                plugin_id,
                exc.code,
                digest or "-",
                exc.message,
            )
            raise
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            locks.release(label)

    async def rollback(
        self, plugin_id: str, *, version: str | None = None, confirm: bool = False
    ) -> dict[str, Any]:
        """Swap the installed directory with one of its backups (§7)."""
        label = f"rollback:{plugin_id}"
        if not locks.acquire(label):
            raise self._busy_elsewhere()
        try:
            entry = self._require_third_party(plugin_id)
            self._require_disabled(plugin_id)
            versions = self.backup_versions(plugin_id)
            if not versions:
                raise PluginInstallError(
                    "plugin.no_backup",
                    f"插件 {plugin_id} 没有可回退的备份",
                    detail={"id": plugin_id},
                )
            target_version = version or versions[-1]
            if target_version not in versions:
                raise PluginInstallError(
                    "plugin.no_backup",
                    f"备份里没有版本 {target_version}",
                    detail={"id": plugin_id, "available": versions},
                )
            install_dir = self._path(entry.dir_name)
            current_version = archive.read_manifest(install_dir).version
            target_dir = self.backup_root / plugin_id / target_version
            swapping = self.backup_root / plugin_id / f"{current_version}.swapping"
            return self._commit_rollback(
                plugin_id,
                install_dir=install_dir,
                target_dir=target_dir,
                swapping=swapping,
                current_version=current_version,
                target_version=target_version,
                confirm=confirm,
            )
        except (PluginInstallError, PluginManageError) as exc:
            self._audit.warning(
                "[Plugins.Audit] rollback-failed plugin=%s code=%s reason=%s",
                plugin_id,
                getattr(exc, "code", "-"),
                getattr(exc, "message", str(exc)),
            )
            raise
        finally:
            locks.release(label)

    async def uninstall(self, plugin_id: str, *, confirm: str | None = None) -> dict[str, Any]:
        """Move a third-party plugin's code out of ``plugins/`` (§8)."""
        label = f"uninstall:{plugin_id}"
        if not locks.acquire(label):
            raise self._busy_elsewhere()
        try:
            entry = self._require_third_party(plugin_id)
            if confirm != plugin_id:
                raise PluginInstallError(
                    "plugin.confirm_required",
                    f'卸载需要显式确认（body 传 {{"confirm": "{plugin_id}"}}）',
                    status=400,
                    detail={"requires_confirm": True, "id": plugin_id},
                )
            self._require_disabled(plugin_id)
            install_dir = self._path(entry.dir_name)
            destination = self.backup_root / plugin_id / f"uninstalled-{_now_stamp()}"
            try:
                # D36: creating the parent is part of the move; a bare OSError
                # here would answer 500 with no location at all.
                self._ensure_parent(destination)
                mode = self._move_dir(install_dir, destination)
            except _MoveFailed as exc:
                self._log.error("Uninstall move failed for %s: %s", plugin_id, exc.message)
                raise PluginInstallError(
                    "plugin.install_failed",
                    "移出插件目录失败（详见 Core 日志）",
                    status=500,
                    detail={
                        "residual": [self._report_path(install_dir)],
                        "applied": False,
                        "moved_by": exc.mode,
                        "current_at": self._report_path(install_dir),
                        "target_at": self._report_path(destination),
                    },
                ) from exc
            self.loader.refresh()
            self._audit.warning(
                "[Plugins.Audit] uninstalled plugin=%s moved_to=%s moved_by=%s data_dir_kept=true",
                plugin_id,
                self._report_path(destination),
                mode,
            )
            return {
                "id": plugin_id,
                "moved_to": self._report_path(destination),
                "moved_by": mode,
                "data_dir_kept": True,
                "enabled": False,
                "loaded": False,
            }
        except (PluginInstallError, PluginManageError) as exc:
            self._audit.warning(
                "[Plugins.Audit] uninstall-failed plugin=%s code=%s reason=%s",
                plugin_id,
                getattr(exc, "code", "-"),
                getattr(exc, "message", str(exc)),
            )
            raise
        finally:
            locks.release(label)

    # ---------------------------------------------------------------- commit

    def _commit_install(
        self, manifest: PluginManifest, directory: str, root: Path, digest: str
    ) -> dict[str, Any]:
        plugin_id = manifest.id
        clash = [
            entry.dir_name
            for entry in self.loader.installed.values()
            if entry.dir_name == directory and entry.plugin_id != plugin_id
        ]
        if clash:
            raise PluginInstallError(
                "plugin.id_conflict",
                f"目录名 {directory!r} 已被另一个插件占用",
                detail={"dir": directory, "conflicts_with": clash[0]},
            )
        self.manager.mark_busy(plugin_id)
        try:
            # Step 8 before step 9 (§5.2): a crash in between must not create a
            # plugin that the next boot would load on its own.
            self.manager.persist_disabled(plugin_id, disabled=True)
            destination = self._path(directory)
            if destination.exists():
                raise PluginInstallError(
                    "plugin.id_conflict",
                    f"安装目录 {directory!r} 已存在",
                    detail={"dir": directory},
                )
            try:
                mode = self._move_dir(root, destination)
            except _MoveFailed as exc:
                self._log.error("Install move failed for %s: %s", plugin_id, exc.message)
                shutil.rmtree(destination, ignore_errors=True)
                raise PluginInstallError(
                    "plugin.install_failed",
                    "写入插件目录失败，已清理半成品（详见 Core 日志）",
                    status=500,
                    detail={
                        "residual": [],
                        "applied": False,
                        "moved_by": exc.mode,
                    },
                ) from exc
            self.loader.refresh()
            self._audit.warning(
                "[Plugins.Audit] imported plugin=%s version=%s dir=%s moved_by=%s "
                "disabled=true source_sha256=%s",
                plugin_id,
                manifest.version,
                directory,
                mode,
                digest,
            )
            return {
                "action": "installed",
                "id": plugin_id,
                "name": manifest.name,
                "version": manifest.version,
                "dir": directory,
                "moved_by": mode,
                "installed": True,
                "enabled": False,
                "loaded": False,
                "uninstallable": True,
                "backup": None,
                "source_sha256": digest,
            }
        finally:
            self.manager.clear_busy(plugin_id)

    def _commit_update(
        self,
        entry: Any,
        manifest: PluginManifest,
        directory: str,
        root: Path,
        digest: str,
        *,
        confirm: bool,
    ) -> dict[str, Any]:
        plugin_id = manifest.id
        if entry.dir_name != directory:
            raise PluginInstallError(
                "plugin.id_conflict",
                f"新包的目录名 {directory!r} 与已安装的 {entry.dir_name!r} 不一致",
                detail={"id": plugin_id, "installed_dir": entry.dir_name, "package_dir": directory},
            )
        self._require_disabled(plugin_id)
        old_version = entry.manifest.version
        if manifest.version == old_version:
            raise PluginInstallError(
                "plugin.id_conflict",
                f"新包版本与已安装版本相同（{old_version}），请改版本号或改用回退",
                detail={"id": plugin_id, "version": old_version, "reason": "same_version"},
            )
        if version_tuple(manifest.version) < version_tuple(old_version):
            raise PluginInstallError(
                "plugin.update_downgrade",
                f"新版本 {manifest.version} 低于已安装的 {old_version}，请改用回退",
                status=400,
                detail={"id": plugin_id, "installed": old_version, "package": manifest.version},
            )
        backup_dir = self.backup_root / plugin_id / old_version
        if backup_dir.exists():
            if not confirm:
                raise PluginInstallError(
                    "plugin.backup_exists",
                    f"已存在版本 {old_version} 的备份，覆盖需要显式确认",
                    detail={
                        "id": plugin_id,
                        "version": old_version,
                        "backup": self._report_path(backup_dir),
                        "requires_confirm": True,
                    },
                )
            shutil.rmtree(backup_dir, ignore_errors=True)

        self.manager.mark_busy(plugin_id)
        try:
            self.manager.persist_disabled(plugin_id, disabled=True)
            install_dir = self._path(entry.dir_name)
            try:
                # D36: same rule as the move itself — a bare OSError must not
                # escape a caller that only handles _MoveFailed.
                self._ensure_parent(backup_dir)
                backup_mode = self._move_dir(install_dir, backup_dir)
            except _MoveFailed as exc:
                self._log.error("Update backup failed for %s: %s", plugin_id, exc.message)
                raise PluginInstallError(
                    "plugin.update_failed",
                    "备份旧版本失败，安装目录未改动（详见 Core 日志）",
                    status=500,
                    detail={
                        "residual": [],
                        "applied": False,
                        "moved_by": exc.mode,
                        "current_at": self._report_path(install_dir),
                        "target_at": self._report_path(backup_dir),
                    },
                ) from exc
            try:
                mode = self._move_dir(root, install_dir)
            except _MoveFailed as exc:
                self._log.error("Update move failed for %s: %s", plugin_id, exc.message)
                residual: list[str] = []
                restored_by: str | None = None
                try:
                    restored_by = self._move_dir(backup_dir, install_dir)
                except _MoveFailed:
                    residual = ["install_dir_missing"]
                raise PluginInstallError(
                    "plugin.update_failed",
                    "替换安装目录失败"
                    + ("，旧版本已搬回" if not residual else "，旧版本搬回也失败"),
                    status=500,
                    detail={
                        "id": plugin_id,
                        "residual": residual,
                        "backup": self._report_path(backup_dir),
                        "applied": False,
                        # D34: which primitive failed, and how the restore ran.
                        "moved_by": exc.mode,
                        "backup_moved_by": backup_mode,
                        "restored_by": restored_by,
                    },
                ) from exc
            self.loader.refresh()
            self._audit.warning(
                "[Plugins.Audit] updated plugin=%s from=%s to=%s backup=%s moved_by=%s "
                "backup_moved_by=%s source_sha256=%s",
                plugin_id,
                old_version,
                manifest.version,
                self._report_path(backup_dir),
                mode,
                backup_mode,
                digest,
            )
            return {
                "action": "updated",
                "id": plugin_id,
                "from_version": old_version,
                "to_version": manifest.version,
                "dir": directory,
                "moved_by": mode,
                "backup_moved_by": backup_mode,
                "backup": self._report_path(backup_dir),
                "enabled": False,
                "loaded": False,
                "source_sha256": digest,
            }
        finally:
            self.manager.clear_busy(plugin_id)

    def _commit_rollback(
        self,
        plugin_id: str,
        *,
        install_dir: Path,
        target_dir: Path,
        swapping: Path,
        current_version: str,
        target_version: str,
        confirm: bool,
    ) -> dict[str, Any]:
        self.manager.mark_busy(plugin_id)
        try:
            # Step 2: move the current install out of the way first.
            try:
                mode_out = self._move_dir(install_dir, swapping)
            except _MoveFailed as exc:
                self._log.error("Rollback step 2 failed for %s: %s", plugin_id, exc.message)
                raise PluginInstallError(
                    "plugin.rollback_failed",
                    "无法移开当前版本，安装目录未改动（详见 Core 日志）",
                    status=500,
                    detail={
                        "id": plugin_id,
                        "current_at": self._report_path(install_dir),
                        "residual": [],
                        "recovery": "none",
                        "moved_by": exc.mode,
                    },
                ) from exc
            # Step 3: bring the backup in.
            try:
                mode_in = self._move_dir(target_dir, install_dir)
            except _MoveFailed as exc:
                self._log.error("Rollback step 3 failed for %s: %s", plugin_id, exc.message)
                detail: dict[str, Any] = {
                    "id": plugin_id,
                    "residual": [],
                    "recovery": "manual",
                    "moved_by": exc.mode,
                    "restored_by": None,
                }
                try:
                    # A failed copy may have left a partial tree at the install
                    # directory; the current version lives in ``swapping``, so the
                    # partial target is safe to drop before restoring.
                    if install_dir.exists():
                        shutil.rmtree(install_dir, ignore_errors=True)
                    detail["restored_by"] = self._move_dir(swapping, install_dir)
                    # Point at where the code actually is now, not at the path it
                    # was moved away from (F-1b-2).
                    detail["current_at"] = self._report_path(install_dir)
                except _MoveFailed:
                    detail["current_at"] = self._report_path(swapping)
                    detail["residual"] = ["install_dir_missing"]
                raise PluginInstallError(
                    "plugin.rollback_failed",
                    "回退失败，当前版本未能完全放回（详见 Core 日志）",
                    status=500,
                    detail=detail,
                ) from exc
            # Step 4: the swapped-out tree becomes the new backup of the old version.
            warning: str | None = None
            final_backup = self.backup_root / plugin_id / current_version
            if final_backup.exists():
                if confirm:
                    shutil.rmtree(final_backup, ignore_errors=True)
                else:
                    warning = "backup_rename_failed"
            if warning is None:
                try:
                    os.replace(swapping, final_backup)
                except OSError:
                    warning = "backup_rename_failed"
            self.loader.refresh()
            self._audit.warning(
                "[Plugins.Audit] rolled-back plugin=%s from=%s to=%s backup=%s "
                "moved_by=%s swapped_out_by=%s%s",
                plugin_id,
                current_version,
                target_version,
                self._report_path(final_backup) if warning is None else self._report_path(swapping),
                mode_in,
                mode_out,
                "" if warning is None else f" warning={warning}",
            )
            result = {
                "id": plugin_id,
                "from_version": current_version,
                "to_version": target_version,
                "backup": self._report_path(final_backup)
                if warning is None
                else self._report_path(swapping),
                "moved_by": mode_in,
                "swapped_out_by": mode_out,
                "enabled": False,
                "loaded": False,
            }
            if warning:
                result["warning"] = warning
            return result
        finally:
            self.manager.clear_busy(plugin_id)

    # --------------------------------------------------------------- helpers

    def _report_path(self, path: Path) -> str:
        """A path the operator can act on — relative, never absolute (§14.3).

        Production reports ``runtime/plugin-backups/…`` (project-relative). With
        an injected backup root (tests, other install roots) the closest stable
        ancestor is used, so the value still says *which* directory moved.
        """
        for base in (self._project_root(), self.backup_root.parent, self.plugins_root.parent):
            try:
                return path.resolve().relative_to(base.resolve()).as_posix()
            except (OSError, ValueError):
                continue
        return path.name

    def _make_staging(self, label: str) -> Path:
        staging = self.staging_root / label.replace(":", "-")
        try:
            staging.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # D40: a typed refusal, not a bare OSError — and the caller's
            # ``finally`` is what releases the token, so this must not escape.
            self._log.error("Cannot create staging directory for %s: %s", label, exc)
            raise PluginInstallError(
                "plugin.install_failed",
                "无法创建导入暂存目录（详见 Core 日志）",
                status=500,
                detail={"stage": "staging", "applied": False},
            ) from exc
        return staging

    def _snapshot_and_unpack(self, source: Path, staging: Path) -> tuple[str, Path]:
        """Copy → hash the copy → unpack only from the copy (§11.1)."""
        snapshot = staging / ("source.zip" if source.is_file() else "source")
        digest = archive.copy_source(source, snapshot, limits=self.limits)
        tree = staging / "tree"
        tree.mkdir(parents=True, exist_ok=True)
        if snapshot.is_dir():
            archive.copy_tree(snapshot, tree, limits=self.limits)
        else:
            archive.unpack_zip(snapshot, tree, limits=self.limits)
        return digest, tree

    def _ensure_parent(self, destination: Path) -> None:
        """Create ``destination``'s parent, reporting failure as a move failure.

        Part of the move on purpose (D35/D36): a bare ``OSError`` from ``mkdir``
        would slip past every caller that only catches ``_MoveFailed`` and answer
        500 with no location — while the install directory may already be gone.
        """
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _MoveFailed(str(exc), "rename") from exc

    def _move_dir(self, source: Path, destination: Path) -> str:
        """Move a directory; ``"rename"`` (atomic) or ``"copy"`` (cross-volume).

        Only a cross-device error falls back to copy+delete: any other failure is
        re-raised with the mode that was in use, so every caller can report how
        the failure happened instead of guessing (D34).
        """
        self._ensure_parent(destination)
        try:
            os.replace(source, destination)
            return "rename"
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise _MoveFailed(str(exc), "rename") from exc
        try:
            shutil.copytree(source, destination)
            shutil.rmtree(source)
            return "copy"
        except OSError as exc:
            raise _MoveFailed(str(exc), "copy") from exc

    def _project_root(self) -> Path:
        return project_path(".")

    def _dependencies(self, manifest: PluginManifest) -> list[dict[str, Any]]:
        missing = {item["id"] for item in self.loader.missing_dependencies(manifest)}
        return [
            {
                "id": dependency.id,
                "version": dependency.version,
                "satisfied": dependency.id not in missing,
            }
            for dependency in manifest.dependencies
        ]

    def _blocked(self, plugin_id: str, already_installed: bool) -> dict[str, str] | None:
        if plugin_id in BUNDLED_PLUGIN_IDS or plugin_id.startswith(RESERVED_PREFIX):
            return {
                "code": "plugin.reserved_id",
                "message": f"{RESERVED_PREFIX}* 是随包保留命名空间，请换一个 id",
            }
        if already_installed and plugin_id in BUNDLED_PLUGIN_IDS:
            return {
                "code": "plugin.bundled_immutable",
                "message": "随包插件只能停用，不能更新或卸载",
            }
        return None

    def _check_reserved(self, plugin_id: str) -> None:
        if plugin_id in BUNDLED_PLUGIN_IDS or plugin_id.startswith(RESERVED_PREFIX):
            raise PluginInstallError(
                "plugin.reserved_id",
                f"{plugin_id} 属于随包保留命名空间（{RESERVED_PREFIX}*），导入被拒绝",
                detail={"id": plugin_id},
            )

    def _dir_name_or_none(self, plugin_id: str) -> str | None:
        try:
            return archive.plugin_dir_name(plugin_id)
        except ArchiveError:
            return None

    def _require_third_party(self, plugin_id: str) -> Any:
        entry = self.loader.installed.get(plugin_id)
        if entry is None:
            raise _not_found(plugin_id)
        if plugin_id in BUNDLED_PLUGIN_IDS:
            raise PluginInstallError(
                "plugin.bundled_immutable",
                f"{plugin_id} 是随包插件，只能停用",
                detail={"id": plugin_id},
            )
        return entry

    def _require_disabled(self, plugin_id: str) -> None:
        still_enabled = self.manager.is_enabled(plugin_id)
        still_loaded = self.loader.plugin_by_id(plugin_id) is not None
        if still_enabled or still_loaded:
            raise PluginInstallError(
                "plugin.must_disable_first",
                f"插件 {plugin_id} 仍处于启用状态，请先停用再继续",
                detail={"id": plugin_id, "enabled": still_enabled, "loaded": still_loaded},
            )

    def _busy_elsewhere(self) -> PluginInstallError:
        return PluginInstallError(
            "plugin.import_in_progress",
            "已有另一个导入/回退操作在进行，本次请求未执行",
            detail={"holder": locks.holder()},
        )


def _not_found(plugin_id: str) -> PluginManageError:
    from app.plugins.lifecycle import PluginNotInstalledError

    return PluginNotInstalledError(f"插件不存在：{plugin_id}", detail={"id": plugin_id})
