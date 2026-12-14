"""Whole-tree application manifest (V35-04 batch B).

Why this module exists
----------------------
R4（V35-03 的 24h 延期门残余）说得很直白：soak 覆盖的是 pinned ``17f218b8``，而生产
13:35 那次启动**没有记录 manifest**、dev 树之后又被写过，于是“这一轮跑的是哪份字节”
事后根本不可复算。此前每一次对账都要靠人肉复算，谁都可能算错。

所以：**启动时自己把字节报出来**，并且只保留**一个实现**。

单一实现（R-SINGLE-TRUTH）
--------------------------
本文件是全仓唯一的 manifest 算法。启动行、证据脚本、门禁工具都调用它；任何地方再写一遍
就是第二真值——两侧算法一漂移，就会出现“线上说 A、证据说 B”而没人发现的情况（本阶段
已经因为这类漂移栽过四次）。

配方（必须与历史证据件逐位一致）：``sorted(app/**/*.py)`` → 每行
``"<repo-relative path> <sha256>\\n"`` → 整串再 sha256。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

#: 配方原文。证据件里也要原样写这一句，避免“值是算出来的但没人知道怎么算的”。
RECIPE = 'sorted(app/**/*.py) -> "<repo-relative path> <sha256>\\n" -> sha256'

#: 取不到 manifest 时的取值。**不要**用空串：空串会被误读成“算出来是空的”。
MANIFEST_UNAVAILABLE = "unavailable"


def repo_root() -> Path:
    """仓库根（``app/utils/manifest.py`` 往上三级）。"""
    return Path(__file__).resolve().parents[2]


def app_manifest(root: Path | str | None = None) -> tuple[str, int]:
    """Return ``(sha256_hex, file_count)`` for ``app/**/*.py`` under *root*.

    Raises when the tree cannot be read or holds no Python file at all: an empty
    tree must not look like a valid manifest of nothing (that is exactly the kind
    of silent zero this project keeps finding).
    """
    base = Path(root) if root is not None else repo_root()
    app_dir = base / "app"
    if not app_dir.is_dir():
        raise FileNotFoundError(f"no app/ directory under {base}")
    files = sorted(app_dir.rglob("*.py"))
    if not files:
        raise RuntimeError(f"no app/**/*.py under {base}")
    parts: list[str] = []
    for path in files:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        parts.append(f"{path.relative_to(base).as_posix()} {digest}\n")
    return hashlib.sha256("".join(parts).encode("utf-8")).hexdigest(), len(files)


def app_manifest_or_unavailable(root: Path | str | None = None) -> tuple[str, int]:
    """Same as :func:`app_manifest` but never raises.

    Used where a manifest is *nice to have*（例如纯观测脚本）而不是启动必需项。
    启动路径请显式处理异常并打印原因，别把失败静默成 ``unavailable``。
    """
    try:
        return app_manifest(root)
    except Exception:  # noqa: BLE001 - 观测用途，失败即降级
        return MANIFEST_UNAVAILABLE, 0


#: D30/批次 B：manifest 覆盖面修正。第一版只遍历 ``app/**/*.py``，而**真实入口代码**
#: `plugins/chat/plugin.py` 不在其中——于是“线上字节可复算”只算半件事。`source_manifest`
#: 把 ``app/**`` + ``plugins/**`` 一起算，作为后续基线；``app_manifest`` 保持原语义不变，
#: 免得旧证据件引用时含义漂移。
SOURCE_RECIPE = (
    'sorted(app/**/*.py + plugins/**/*.py) -> "<repo-relative path> <sha256>\\n" -> sha256'
)


def source_manifest(root: Path | str | None = None) -> tuple[str, int]:
    """``app/**`` + ``plugins/**`` 的联合指纹（含真实入口代码）。"""
    base = Path(root) if root is not None else repo_root()
    files: list[Path] = []
    for name in ("app", "plugins"):
        directory = base / name
        if not directory.is_dir():
            raise FileNotFoundError(f"no {name}/ directory under {base}")
        files.extend(directory.rglob("*.py"))
    if not files:
        raise RuntimeError(f"no python sources under {base}")
    parts: list[str] = []
    for path in sorted(files, key=lambda item: item.relative_to(base).as_posix()):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        parts.append(f"{path.relative_to(base).as_posix()} {digest}\n")
    return hashlib.sha256("".join(parts).encode("utf-8")).hexdigest(), len(files)
