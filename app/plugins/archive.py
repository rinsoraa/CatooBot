"""Safe archive handling for third-party plugin import (V35-08 片 1b).

Pure helpers: copy a source into a staging snapshot, hash *the copy*, unpack a
zip (or directory) with every entry validated, locate the single plugin root and
read its manifest. **Nothing here imports plugin code** — importing is what
"installing" must never do (F1 / §5.2 step 3).

The two orderings that matter (design §11.1) are enforced by the caller and by
the shape of this module:

* the hash is computed over the *snapshot* (``source/``), so a source file that
  changes after preview cannot change what gets installed;
* extraction reads only ``source/``, never the operator's path again.

Every refusal is an :class:`ArchiveError` carrying the public ``code`` from the
error table (§10) — the HTTP layer maps it 1:1, and messages stay human
(no raw exception text, no machine paths; D31).
"""

from __future__ import annotations

import hashlib
import re
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from app.plugins.manifest import (
    MANIFEST_NAME,
    PluginManifest,
    PluginManifestError,
    load_manifest,
)

#: A zip's local file header. Extension is irrelevant — a `.zip` that starts
#: with something else is a different format, and a file without the suffix is
#: still a zip if it says so.
ZIP_MAGIC = b"PK\x03\x04"

#: Directory names / files that OSes and archivers add and nobody means to
#: install. Ignored silently: they are not plugin content and must not count as
#: a second root or a case collision.
_META_DIRS = frozenset({"__MACOSX", ".git", ".svn"})
_META_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})

_DIR_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass(frozen=True)
class Limits:
    """Import budgets (§3.1). Defaults come from :class:`PluginsConfig`."""

    max_bytes: int = 32 * 1024 * 1024
    max_file_bytes: int = 8 * 1024 * 1024
    max_entries: int = 512


class ArchiveError(Exception):
    """A source that cannot be imported, with the public error code (§10)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int = 400,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail or {}


def _too_large(message: str, detail: dict[str, Any] | None = None) -> ArchiveError:
    return ArchiveError("plugin.source_too_large", message, status=400, detail=detail)


def _unsafe(message: str, detail: dict[str, Any] | None = None) -> ArchiveError:
    return ArchiveError("plugin.zip_unsafe", message, status=400, detail=detail)


def is_zip(path: Path) -> bool:
    """True when the file starts with the zip magic (not by extension)."""
    try:
        with path.open("rb") as handle:
            return handle.read(4) == ZIP_MAGIC
    except OSError:
        return False


def is_ignored(name: str) -> bool:
    """OS/archive metadata that is skipped instead of installed."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if not parts:
        return True
    if any(part in _META_DIRS for part in parts[:-1]):
        return True
    leaf = parts[-1]
    return leaf in _META_FILES or leaf.startswith("._")


def safe_relative(name: str, *, what: str = "zip entry") -> str:
    """Normalize one archive member name, refusing anything that escapes.

    Refused: absolute paths, drive letters, any ``..`` component, and empty
    names. Everything else comes back with ``/`` separators and no leading
    ``./``, so the caller can join it under the staging root (it still checks
    containment after resolving).
    """
    raw = name.replace("\\", "/")
    if not raw or raw.strip("/") == "":
        raise _unsafe(f"{what} 名称为空", {"entry": name})
    if raw.startswith("/"):
        raise _unsafe(f"{what} 使用了绝对路径：{raw}", {"entry": name})
    if re.match(r"^[A-Za-z]:", raw):
        raise _unsafe(f"{what} 使用了盘符路径：{raw}", {"entry": name})
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise _unsafe(f"{what} 含目录穿越：{raw}", {"entry": name})
    if not parts:
        raise _unsafe(f"{what} 名称为空", {"entry": name})
    return "/".join(parts)


def _contained(root: Path, target: Path) -> bool:
    """True when ``target`` stays inside ``root`` after resolution."""
    try:
        root_resolved = root.resolve()
        target.resolve().relative_to(root_resolved)
    except (OSError, ValueError):
        return False
    return True


# --------------------------------------------------------------------- snapshot


def copy_source(source: Path, snapshot: Path, *, limits: Limits) -> str:
    """Copy ``source`` into ``snapshot`` and return the digest of the copy.

    The returned digest is what ``preview`` hands out and what ``import``
    compares ``expected_sha256`` against, so it must describe the bytes that
    will actually be installed (§11.1).
    """
    if source.is_dir():
        return _copy_directory(source, snapshot, limits=limits)
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    try:
        with source.open("rb") as reader, snapshot.open("wb") as writer:
            copied = 0
            while True:
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > limits.max_bytes:
                    raise _too_large(
                        "源文件超过 import_max_bytes 上限", {"max_bytes": limits.max_bytes}
                    )
                writer.write(chunk)
    except ArchiveError:
        snapshot.unlink(missing_ok=True)
        raise
    except OSError as exc:
        snapshot.unlink(missing_ok=True)
        raise ArchiveError(
            "plugin.path_invalid", "无法读取所选文件（详见 Core 日志）", status=400
        ) from exc
    return file_sha256(snapshot)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def directory_digest(root: Path) -> str:
    """Stable digest of a source directory: sorted ``path\\0size\\0sha256``."""
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        rel = path.relative_to(root).as_posix()
        if is_ignored(rel):
            continue
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(path.stat().st_size).encode("ascii"))
        digest.update(b"\0")
        digest.update(file_sha256(path).encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def _copy_directory(source: Path, snapshot: Path, *, limits: Limits) -> str:
    snapshot.mkdir(parents=True, exist_ok=True)
    entries = 0
    total = 0
    try:
        for path in sorted(source.rglob("*")):
            rel = path.relative_to(source).as_posix()
            if is_ignored(rel):
                continue
            if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                raise _unsafe("目录源包含符号链接或 junction", {"entry": rel})
            if path.is_dir():
                entries += 1
                if entries > limits.max_entries:
                    raise _too_large(
                        "目录源条目数超过 import_max_entries 上限",
                        {"max_entries": limits.max_entries},
                    )
                (snapshot / rel).mkdir(parents=True, exist_ok=True)
                continue
            if not path.is_file():
                raise _unsafe("目录源包含非普通文件", {"entry": rel})
            entries += 1
            if entries > limits.max_entries:
                raise _too_large(
                    "目录源条目数超过 import_max_entries 上限",
                    {"max_entries": limits.max_entries},
                )
            size = path.stat().st_size
            if size > limits.max_file_bytes:
                raise _too_large(
                    "目录源中有文件超过 import_max_file_bytes 上限",
                    {"entry": rel, "max_file_bytes": limits.max_file_bytes},
                )
            total += size
            if total > limits.max_bytes:
                raise _too_large(
                    "目录源总大小超过 import_max_bytes 上限", {"max_bytes": limits.max_bytes}
                )
            destination = snapshot / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
    except ArchiveError:
        shutil.rmtree(snapshot, ignore_errors=True)
        raise
    except OSError as exc:
        shutil.rmtree(snapshot, ignore_errors=True)
        raise ArchiveError(
            "plugin.path_invalid", "无法复制目录源（详见 Core 日志）", status=400
        ) from exc
    return directory_digest(snapshot)


# ---------------------------------------------------------------------- unpack


def unpack_zip(archive: Path, tree: Path, *, limits: Limits) -> None:
    """Validate every entry of ``archive``, then extract only the safe ones."""
    try:
        bundle = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as exc:
        raise ArchiveError(
            "plugin.zip_invalid", "文件损坏或不是有效的 zip（详见 Core 日志）"
        ) from exc
    with bundle:
        seen: dict[str, str] = {}
        targets: list[tuple[zipfile.ZipInfo, str]] = []
        for info in bundle.infolist():
            name = info.filename
            if is_ignored(name):
                continue
            rel = safe_relative(name)
            key = rel.casefold()
            if key in seen:
                reason = "重复条目" if seen[key] == rel else "大小写冲突"
                raise _unsafe(
                    f"zip 中 {reason}：{rel}",
                    {"entry": rel, "conflict_with": seen[key]},
                )
            seen[key] = rel
            mode = (info.external_attr >> 16) & 0xFFFF
            # Some archivers store permissions only, with no file-type bits;
            # treat those as regular files. A *set* type (symlink, fifo, device)
            # is the part that must never reach the staging tree.
            filetype = mode & 0o170000
            if filetype:
                if stat.S_ISLNK(mode):
                    raise _unsafe("zip 中含符号链接", {"entry": rel})
                if stat.S_ISDIR(mode):
                    continue
                if not stat.S_ISREG(mode):
                    raise _unsafe("zip 中含非常规文件", {"entry": rel})
            if info.flag_bits & 0x1:
                raise _unsafe("zip 含加密条目", {"entry": rel})
            if info.file_size > limits.max_file_bytes:
                raise _too_large(
                    "zip 中有条目解压后超过 import_max_file_bytes 上限",
                    {"entry": rel, "max_file_bytes": limits.max_file_bytes},
                )
            targets.append((info, rel))
        if len(targets) > limits.max_entries:
            raise _too_large(
                "zip 条目数超过 import_max_entries 上限",
                {"max_entries": limits.max_entries, "entries": len(targets)},
            )
        declared = sum(info.file_size for info, _ in targets)
        if declared > limits.max_bytes:
            raise _too_large(
                "zip 解压后总大小超过 import_max_bytes 上限",
                {"max_bytes": limits.max_bytes},
            )
        written = 0
        for info, rel in targets:
            try:
                payload = bundle.read(info)
            except zipfile.BadZipFile as exc:
                raise ArchiveError(
                    "plugin.zip_invalid", "zip 条目损坏（CRC 校验失败）", detail={"entry": rel}
                ) from exc
            written += len(payload)
            if written > limits.max_bytes:
                raise _too_large(
                    "zip 解压后总大小超过 import_max_bytes 上限", {"max_bytes": limits.max_bytes}
                )
            destination = tree / rel
            if not _contained(tree, destination):
                raise _unsafe("zip 条目逃逸到暂存目录之外", {"entry": rel})
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)


def copy_tree(source: Path, tree: Path, *, limits: Limits) -> None:
    """Directory source → staging tree, re-checking limits on the copy."""
    tree.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source).as_posix()
        if is_ignored(rel):
            continue
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise _unsafe("目录源包含符号链接或 junction", {"entry": rel})
        if path.is_dir():
            (tree / rel).mkdir(parents=True, exist_ok=True)
            continue
        if not path.is_file():
            raise _unsafe("目录源包含非普通文件", {"entry": rel})
        destination = tree / rel
        if not _contained(tree, destination):
            raise _unsafe("目录条目逃逸到暂存目录之外", {"entry": rel})
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)


# ------------------------------------------------------------------ plugin root


def locate_plugin_root(tree: Path) -> Path:
    """The unique directory holding ``plugin.json`` (§3.1 多层套娃).

    One wrapping level is allowed (``x/plugin.json`` or ``x/<name>/plugin.json``).
    Zero or several candidates is ``422 plugin.zip_layout_invalid`` — refusing to
    guess is the point: a wrong root would install someone else's tree.
    """
    candidates: list[Path] = []
    if (tree / MANIFEST_NAME).is_file():
        candidates.append(tree)
    for child in sorted(tree.iterdir()) if tree.is_dir() else []:
        if not child.is_dir() or is_ignored(child.name):
            continue
        if (child / MANIFEST_NAME).is_file():
            candidates.append(child)
    if not candidates:
        raise ArchiveError(
            "plugin.zip_layout_invalid",
            f"压缩包/目录里找不到 {MANIFEST_NAME}",
            status=422,
            detail={"searched": "根目录与一层子目录"},
        )
    if len(candidates) > 1:
        raise ArchiveError(
            "plugin.zip_layout_invalid",
            "压缩包里有多个插件根目录，无法判断要安装哪一个",
            status=422,
            detail={"candidates": sorted(item.name for item in candidates)},
        )
    return candidates[0]


def read_manifest(root: Path) -> PluginManifest:
    """Parse and validate ``root/plugin.json`` without importing anything."""
    path = root / MANIFEST_NAME
    try:
        return load_manifest(path)
    except PluginManifestError as exc:
        text = str(exc).replace(str(path), MANIFEST_NAME)
        raise ArchiveError(
            "plugin.manifest_invalid",
            text,
            status=422,
            detail={"manifest": MANIFEST_NAME},
        ) from exc


def plugin_dir_name(plugin_id: str) -> str:
    """``com.example.greet`` → ``greet`` (module name), refused when unusable.

    The author's id is not rewritten: a dir name that is not a Python identifier
    is a reason to change the id, not for us to invent a name (§4).
    """
    directory = plugin_id.rsplit(".", 1)[-1]
    if not _DIR_NAME_RE.match(directory):
        raise ArchiveError(
            "plugin.manifest_invalid",
            f"插件 id 的末段 {directory!r} 不能作为目录名（需匹配 {_DIR_NAME_RE.pattern}）",
            status=422,
            detail={"field": "id", "segment": directory},
        )
    return directory
