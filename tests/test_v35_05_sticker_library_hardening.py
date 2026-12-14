"""V35-05 表情库判定强化 + 全局化（红例驱动，离线确定性）。

覆盖：
- 手动导入**不**过 sticker_like（2026-12-12 起）：模型说"不像梗图"照样入库，
  只有"真不是图片"才进 rejected/。
- 采集加「情绪标签非空」过滤（vision_meme 无情绪不采集）。
- 表情包全局化（audience_allows 任意受众放行）。
"""

from __future__ import annotations

from app.media.models import MediaContent, StickerAsset, VisionResult
from app.media.sticker import StickerSelector
from tests.media_fixtures import PNG_1X1


class _FakeVision:
    """按 sha256 缓存的真实 vision 运行时的最小替身：直接返回固定 sticker_like。"""

    enabled = True

    def __init__(self, sticker_like: bool, summary: str = "测试图") -> None:
        self.sticker_like = sticker_like
        self.summary = summary

    async def analyze(self, image: str, sha256_hash: str = "") -> VisionResult:  # noqa: ARG002
        return VisionResult(summary=self.summary, sticker_like=self.sticker_like)


# ---------------------------------------------------------------- indexer


class TestIndexerImportPolicy:
    """手动导入口径（2026-12-12 变更）：不看 sticker_like，只挡不是图片的东西。

    旧口径是"模型说不像梗图就挪进 rejected/、库里一行不写"，示例朋友把一组正常
    图片放进 ``data/stickers`` 点重扫，整批被挪走、库还是空的，也没有提示。
    现在手动导入一律入库；``rejected/`` 只留给真不是图片 / 文件坏了。
    """

    async def test_non_image_is_rejected(self, tmp_path) -> None:
        from app.config.settings import DatabaseConfig
        from app.database.database import Database
        from app.media.indexer import StickerLibraryIndexer
        from app.media.sticker import StickerAnalyzer, StickerLibrary

        import_dir = tmp_path / "stickers"
        import_dir.mkdir()
        db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'idx.db'}"))
        await db.connect()
        try:
            library = StickerLibrary(database=db, sticker_dir=str(import_dir))
            indexer = StickerLibraryIndexer(
                library=library,
                analyzer=StickerAnalyzer(analysis_version="v1"),
                vision=_FakeVision(sticker_like=False, summary="聊天截图"),
                import_dir=str(import_dir),
                analysis_version="v1",
            )
            # 扩展名叫 .png，字节根本不是图片——这种才该被挡
            (import_dir / "shot.png").write_bytes(b"not-a-real-png")
            stats = await indexer.scan()
            assert stats["rejected"] == 1 and stats["done"] == 0
            assert await library.all() == [], "非图片不得进 active 库"
            assert not (import_dir / "shot.png").exists(), "被拒文件要移出导入目录"
            assert (import_dir / "rejected").exists(), "拒收目录要存在"
        finally:
            await db.close()

    async def test_image_the_model_calls_not_a_meme_is_still_accepted(self, tmp_path) -> None:
        """**这一条就是示例朋友遇到的那件事**：真图片 + 模型判"不像梗图" → 必须入库。"""
        from app.config.settings import DatabaseConfig
        from app.database.database import Database
        from app.media.indexer import StickerLibraryIndexer
        from app.media.sticker import StickerAnalyzer, StickerLibrary

        import_dir = tmp_path / "stickers"
        import_dir.mkdir()
        db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'idx.db'}"))
        await db.connect()
        try:
            library = StickerLibrary(database=db, sticker_dir=str(import_dir))
            indexer = StickerLibraryIndexer(
                library=library,
                analyzer=StickerAnalyzer(analysis_version="v1"),
                vision=_FakeVision(sticker_like=False, summary="一只猫坐在键盘上"),
                import_dir=str(import_dir),
                analysis_version="v1",
            )
            (import_dir / "cat.png").write_bytes(PNG_1X1)
            stats = await indexer.scan()
            assert stats["done"] == 1 and stats["rejected"] == 0, (
                "用户自己挑的图不该被模型的梗图判定否决"
            )
            assets = await library.all()
            assert len(assets) == 1 and assets[0].status == "active"
            assert (import_dir / "cat.png").exists(), "文件要留在原地，不该被挪走"
        finally:
            await db.close()


# ------------------------------------------------------------ acquisition


class TestCollectRequiresEmotion:
    def _runtime(self, tmp_path):
        from app.config.settings import MediaConfig
        from app.media.runtime import MediaRuntime

        return MediaRuntime(
            config=MediaConfig(sticker_dir=str(tmp_path / "stickers")),
            engine=None,
            database=self._db,
            file_fetcher=None,
        )

    async def test_vision_meme_without_emotion_is_not_collected(self, tmp_path) -> None:
        from app.config.settings import DatabaseConfig
        from app.database.database import Database

        self._db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'm.db'}"))
        await self._db.connect()
        try:
            runtime = self._runtime(tmp_path)
            item = MediaContent(media_type="image", source_type="qq_image", url="https://x/s.png")
            candidate = runtime.as_sticker_candidate(item)
            assert candidate.source_type == "vision_meme"
            vision = VisionResult(summary="一张聊天截图", sticker_like=True, confidence=0.9)
            decision = await runtime.consider_collect(candidate, vision=vision)
            assert decision.decision == "reject"
            assert "no_emotion_tag" in decision.reason_codes
            assert await runtime.library.all() == []
        finally:
            await self._db.close()

    async def test_vision_meme_with_emotion_is_collected(self, tmp_path) -> None:
        from app.config.settings import DatabaseConfig
        from app.database.database import Database

        self._db = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'm.db'}"))
        await self._db.connect()
        try:
            runtime = self._runtime(tmp_path)
            item = MediaContent(media_type="image", source_type="qq_image", url="https://x/m.png")
            candidate = runtime.as_sticker_candidate(item)
            vision = VisionResult(summary="笑死我了", sticker_like=True, confidence=0.9)
            decision = await runtime.consider_collect(candidate, vision=vision)
            assert decision.decision == "save"
            assets = await runtime.library.all()
            assert len(assets) == 1 and assets[0].emotion_tags == ["开心"]
        finally:
            await self._db.close()


# --------------------------------------------------------------- audience


def _asset(
    asset_id: str, *, group: str = "", user: str = "", origin: str = "user_message"
) -> StickerAsset:
    return StickerAsset(
        id=asset_id,
        file_path="",
        mime_type="image/png",
        visual_summary="synthetic",
        origin=origin,
        origin_group_id=group,
        origin_user_id=user,
    )


def test_audience_allows_is_global() -> None:
    from_a = _asset("a", group="71001")
    assert StickerSelector.audience_allows(from_a, "group:79999") == (True, "global")
    assert StickerSelector.audience_allows(from_a, "private:70001") == (True, "global")
    assert StickerSelector.audience_allows(from_a, "group:71001") == (True, "global")


def test_cross_audience_asset_is_now_selectable() -> None:
    import asyncio

    from app.media.models import ExpressionDecision
    from app.media.sticker import NativeFaceRegistry

    class _Lib:
        async def search(self, **kwargs):
            return [_asset("a", group="71001")]

    selector = StickerSelector(library=_Lib(), faces=NativeFaceRegistry())
    decision = ExpressionDecision(
        response_mode="text_and_sticker", emotion="", selection_required=True
    )
    selected = asyncio.run(selector.select(decision, scope_key="group:79999"))
    assert selected is not None and selected.id == "a", "A 群表情包应可发 B 群"


# ------------------------------------------------------- origin wart (判据②)


def test_vision_meme_origin_is_user_message() -> None:
    """vision 重分类的梗图是 QQ 用户内容，origin 必须落 user_message（不是 manual_import）。"""
    from app.media.runtime import MediaRuntime
    from app.media.sticker import StickerAnalyzer

    item = MediaContent(media_type="image", source_type="qq_image", url="https://x/m.png")
    candidate = MediaRuntime.as_sticker_candidate(item)
    assert candidate.source_type == "vision_meme"
    asset = StickerAnalyzer(analysis_version="v1").analyze(
        candidate, VisionResult(summary="笑死", sticker_like=True)
    )
    assert asset.origin == "user_message", "vision 重分类梗图不得标成 owner 手动导入"
