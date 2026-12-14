"""Sticker library indexer (v1.1 §14-§17/§47/§69).

Incrementally scans the import directory on startup: files are hashed and only
*new or changed* files are analysed (sha256 + analysis_version + model). It runs
in the background so a folder full of GIFs can never delay QQ from coming up.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, TypedDict

from app.config.settings import project_path
from app.media.models import MediaContent, StickerAsset
from app.media.normalizer import average_hash, sha256_bytes
from app.media.sticker import StickerAnalyzer, StickerLibrary

_STICKER_EXTS = {".gif", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}

#: 回包里最多列多少条被拒明细（总数看 ``rejected``；一万个文件也不把响应撑爆）
REJECTED_FILES_LIMIT = 200


class RejectedSticker(TypedDict):
    name: str
    reason: str
    moved: bool


class StickerIndexState(TypedDict):
    pending: int
    analyzing: int
    done: int
    failed: int
    duplicate: int
    rejected: int
    rejected_reasons: dict[str, int]
    rejected_files: list[RejectedSticker]


class StickerLibraryIndexer:
    def __init__(
        self,
        *,
        library: StickerLibrary,
        analyzer: StickerAnalyzer,
        vision: Any = None,
        import_dir: str = "data/stickers",
        analysis_version: str = "v1",
        analysis_model: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self._library = library
        self._analyzer = analyzer
        self._vision = vision
        self._dir = project_path(import_dir)
        self._version = analysis_version
        self._model = analysis_model
        self._log = logger or logging.getLogger("CatooBot.Media")
        #: indexer state for the WebUI
        #: ``rejected`` 只给总数（旧字段，保留）；原因分类放 ``rejected_reasons``，
        #: 逐条明细放 ``rejected_files``——用户放进来的文件被挪走时必须能说清为什么
        #: （2026-12-12：维护者的图被静默挪进 rejected/，库是空的，页面一句话都没有）。
        self.state: StickerIndexState = {
            "pending": 0,
            "analyzing": 0,
            "done": 0,
            "failed": 0,
            "duplicate": 0,
            "rejected": 0,
            "rejected_reasons": {},
            "rejected_files": [],
        }

    def discover_files(self) -> list[Path]:
        if not self._dir.exists():
            return []
        return [
            path
            for path in sorted(self._dir.rglob("*"))
            if path.is_file()
            and path.suffix.lower() in _STICKER_EXTS
            and "rejected" not in path.relative_to(self._dir).parts
        ]

    async def scan(self, *, full: bool = False) -> StickerIndexState:
        """Incremental scan: analyse only new / changed / stale files (v1.1 §15)."""
        self.state = {
            "pending": 0,
            "analyzing": 0,
            "done": 0,
            "failed": 0,
            "duplicate": 0,
            "rejected": 0,
            "rejected_reasons": {},
            "rejected_files": [],
        }
        for _path in self.discover_files():
            self.state["pending"] += 1
        for path in self.discover_files():
            try:
                await self._index_one(path, full=full)
            except Exception as exc:  # noqa: BLE001 - one bad file must not stop the scan
                self._log.warning("[Media.Indexer] failed on %s: %s", path.name, exc)
                self.state["failed"] += 1
                self.state["pending"] -= 1
        return self.state.copy()

    async def _index_one(self, path: Path, *, full: bool) -> None:
        data = path.read_bytes()
        sha = sha256_bytes(data)
        existing = await self._library.by_sha256(sha)
        if (
            existing is not None
            and not full
            and existing.analysis_version == self._version
            # 还没有显示名的老行不能算"已完成"：否则 v39 之前入库的表情永远补不上名字
            # （同 sha256 + 同 analysis_version 被当 duplicate 跳过，与 QA-S4-04 同一种坑）。
            and existing.display_name
        ):
            # unchanged, already analysed at this version — skip (v1.1 §15)
            self.state["duplicate"] += 1
            self.state["pending"] -= 1
            return

        self.state["analyzing"] += 1
        mime = _mime(path.suffix)
        media = MediaContent(
            media_type="sticker",
            source_type="manual_import",
            file=str(path),
            mime_type=mime,
            file_size=len(data),
            sha256=sha,
            is_animated=path.suffix.lower() in (".gif", ".webp"),
        )
        vision_result = None
        if self._vision is not None and getattr(self._vision, "enabled", False):
            try:
                from app.media.vision import data_url_from_bytes

                vision_result = await self._vision.analyze(
                    data_url_from_bytes(data, mime), sha256_hash=sha
                )
            except Exception:  # noqa: BLE001 - analysis is best-effort
                self._log.debug("[Media.Indexer] vision skipped for %s", path.name)
        # 手动导入**不**过 ``sticker_like``。那个判定是给"从群聊里自动收图"用的，
        # 用来挡掉误收的普通照片；用户自己挑进目录的图不该被模型否决
        # （2026-12-12 维护者的真实反馈：一张正常 JPEG 被判不像梗图 → 挪进 rejected/、
        #  库里一条记录都没有，且没有任何提示说为什么）。
        # 这里只挡**真不是图片**和**文件坏了**这两种，其余一律入库。
        problem = _import_problem(data)
        if problem:
            moved = await self._reject(path, sha, reason=problem)
            self.state["rejected"] += 1
            reasons = self.state["rejected_reasons"]
            reasons[problem] = int(reasons.get(problem, 0)) + 1
            if len(self.state["rejected_files"]) < REJECTED_FILES_LIMIT:
                self.state["rejected_files"].append(
                    {"name": path.name, "reason": problem, "moved": bool(moved)}
                )
            self.state["analyzing"] -= 1
            self.state["pending"] -= 1
            return
        asset = self._analyzer.analyze(media, vision_result)
        asset.phash = average_hash(data)
        asset.analysis_model = self._model
        asset.analyzed_at = int(time.time())
        asset.origin = "manual_import"
        if existing is not None:
            asset.id = existing.id
            asset.created_at = existing.created_at
            asset.usage_count = existing.usage_count
        # 撞名才加序号；排除自己那条，重扫不会把自己变成「小猫说你好 2」
        asset.display_name = await self._unique_name(asset)
        if existing is not None:
            await self._library.update(asset)
        else:
            await self._library.insert(asset)
        self.state["done"] += 1
        self.state["analyzing"] -= 1
        self.state["pending"] -= 1

    async def _unique_name(self, asset: StickerAsset) -> str:
        """名字撞了就排队加序号；库不支持或出错时用原名——起名失败不该让导入失败。"""
        dedupe = getattr(self._library, "unique_display_name", None)
        if dedupe is None:
            return asset.display_name
        try:
            return await dedupe(asset.display_name, exclude_id=asset.id)
        except Exception:  # noqa: BLE001 - 名字撞不撞不是"这张图能不能进库"的条件
            self._log.debug("[Media.Indexer] name dedupe skipped", exc_info=True)
            return asset.display_name

    async def _reject(self, path: Path, sha: str, *, reason: str = "") -> bool:
        """Move a *broken* manual import out of the scan dir into ``rejected/``.

        Only files that are not images at all, or are empty, end up here —
        "the model did not think it looks like a meme" is **not** a reason
        (2026-12-12). Returns whether the file actually moved.
        """
        rejected_dir = self._dir / "rejected"
        rejected_dir.mkdir(parents=True, exist_ok=True)
        target = rejected_dir / f"{sha[:12]}-{path.name}"
        try:
            path.replace(target)
        except OSError:
            self._log.warning("[Media.Indexer] move to rejected/ failed: %s", path)
            return False
        self._log.info(
            "[Media.Indexer] rejected %s (%s) -> %s", path.name, reason or "unknown", target.name
        )
        return True


#: 认得出的图片魔数（扩展名不可信：把 .exe 改名叫 .png 也要被挡下来）
_IMAGE_MAGIC = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
)


def _looks_like_image(data: bytes) -> bool:
    head = bytes(data[:16])
    if any(head.startswith(signature) for signature in _IMAGE_MAGIC):
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    return bool(head[:2] == b"BM")  # bmp


def _decodable(data: bytes) -> bool | None:
    """``True``/``False``；装不到 PIL 时是 ``None``（判不了，不因此拒绝）。"""
    try:
        import io

        from PIL import Image  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - PIL 是可选依赖
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
    except Exception:  # noqa: BLE001 - 解不开就是坏文件
        return False
    return True


def _import_problem(data: bytes) -> str:
    """手动导入前唯一要挡的东西：空文件 / 真不是图片 / 文件坏了。"""
    if not data:
        return "empty_file"
    if not _looks_like_image(data):
        return "not_an_image"
    if _decodable(data) is False:
        return "undecodable"
    return ""


def _mime(suffix: str) -> str:
    return {
        ".gif": "image/gif",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
    }.get(suffix.lower(), "application/octet-stream")
