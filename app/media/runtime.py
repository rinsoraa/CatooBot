"""MediaRuntime facade (v1.1 §3): normalizer + vision + sticker runtime.

The single entry point the bot wires. It keeps the media-type boundary
(v1.1 §2.1/§2.2): plain images go to image understanding only; stickers go to the
library. Acquisition runs in the background and never blocks a reply (v1.1 §18).

v1.2 refinement: a plain image that *vision* classifies as a sticker/meme is
a legitimate acquisition source — it is reclassified into a sticker candidate
and, once saved, becomes a library asset like any other. The boundary that
never breaks is the SELECTOR: arbitrary photos are never usable as stickers;
only library assets are.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config.settings import project_path
from app.media.indexer import StickerLibraryIndexer
from app.media.link_reader import WebPageReader
from app.media.models import (
    AcquisitionDecision,
    ExpressionContext,
    ExpressionDecision,
    MediaContent,
    NativeFace,
    StickerAsset,
    VisionResult,
)
from app.media.net_guard import FetchPolicy, MediaFetchRejected, safe_fetch
from app.media.normalizer import (
    MessageMediaNormalizer,
    average_hash,
    sha256_bytes,
)
from app.media.sticker import (
    ExpressionDecisionEngine,
    NativeFaceRegistry,
    StickerAcquisitionEvaluator,
    StickerAnalyzer,
    StickerLibrary,
    StickerSelector,
    StickerSender,
)
from app.media.video import extract_frames
from app.media.vision import ImageUnderstandingRuntime, data_url_from_bytes
from app.message.message import Message

FileFetcher = Callable[[str], Awaitable[tuple[bytes, str]]]


@dataclass
class RecognitionOutcome:
    """What the (awaited) recognition step produced — feeds the decision."""

    status: str  # disabled / throttled / done
    vision: Any = None  # VisionResult | None
    vision_text: str = ""


@dataclass
class BackgroundMediaOutcome:
    """What the background sticker/vision pass did (for narration + tests)."""

    status: str  # disabled / throttled / done
    vision_text: str = ""
    decision: AcquisitionDecision | None = None


async def _default_fetcher(url: str) -> tuple[bytes, str]:
    """Download one image; returns (bytes, content_type)."""
    import httpx

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.content, str(response.headers.get("content-type", ""))


class MediaRuntime:
    def __init__(
        self,
        *,
        config: Any,
        engine: Any = None,
        database: Any = None,
        logger: logging.Logger | None = None,
        clock: Any = time.time,
        file_fetcher: FileFetcher | None = None,
    ) -> None:
        self.config = config
        self._log = logger or logging.getLogger("CatooBot.Media")
        self._clock = clock
        # D30 网络层：所有远端下载都必须经过 net_guard 的策略，不再直接 httpx GET。
        self.fetch_policy = FetchPolicy(
            allowed_hosts=frozenset(
                str(host).lower() for host in (getattr(config, "allowed_hosts", []) or [])
            ),
            allow_http=bool(getattr(config, "allow_http", False)),
            max_bytes=int(getattr(config, "max_download_bytes", 8 * 1024 * 1024)),
            allowed_content_types=tuple(
                getattr(config, "allowed_content_types", ["image/"]) or ("image/",)
            ),
            max_redirects=int(getattr(config, "max_redirects", 3)),
        )
        self._fetch_file = file_fetcher or self._guarded_fetcher
        #: 受限网页正文抓取：默认关闭 + 空名单即拒（见 app/media/link_reader.py）。
        #: 两个入口（QQ 与第一方私聊）都只从这里拿同一个实例，不各建一套。
        self.links = WebPageReader.from_config(config)
        #: per-scope hourly background-vision budget (scope -> (hour_key, used))
        self._bg_vision: dict[str, tuple[str, int]] = {}
        #: one download per URL, reused by vision + persistence
        self._downloaded: dict[str, tuple[bytes, str]] = {}
        self.normalizer = MessageMediaNormalizer(logger=self._log)

        self.vision = ImageUnderstandingRuntime(
            engine=engine,
            database=database,
            vision_model=config.vision_model,
            logger=self._log,
            clock=clock,
        )
        self.library = StickerLibrary(
            database=database, sticker_dir=config.sticker_dir, logger=self._log, clock=clock
        )
        self.analyzer = StickerAnalyzer(analysis_version=config.analysis_version)
        self.acquisition = StickerAcquisitionEvaluator()
        self.faces = NativeFaceRegistry()
        self.expression = ExpressionDecisionEngine(
            cooldown_seconds=config.sticker_cooldown_seconds,
            max_per_turn=config.max_stickers_per_turn,
            clock=clock,
        )
        self.selector = StickerSelector(
            library=self.library, faces=self.faces, logger=self._log, clock=clock
        )
        self.sender = StickerSender()
        self.indexer = StickerLibraryIndexer(
            library=self.library,
            analyzer=self.analyzer,
            vision=self.vision,
            import_dir=config.sticker_dir,
            analysis_version=config.analysis_version,
            analysis_model=config.vision_model,
            logger=self._log,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    # ------------------------------------------------------------- incoming

    def normalize(self, message: Message, **provenance: str) -> list[MediaContent]:
        return self.normalizer.normalize(message, **provenance)

    async def understand_image(
        self, media: MediaContent, *, audience_scope: str = ""
    ) -> VisionResult:
        """Analyse an image (stickers too — their summary feeds the reply)."""
        if media.media_type not in ("image", "sticker"):
            return VisionResult()
        image = media.url or ""
        if not image:
            return VisionResult()
        return await self.vision.analyze(
            image, sha256_hash=media.sha256, audience_scope=audience_scope
        )

    @staticmethod
    def _audience_scope_from_key(scope_key: str) -> str:
        """R-21b：把会话键翻成记录层只认的两种受众写法。

        ``private:<id>`` 是会话键，不是受众（R-10-d 明确不接受 ``private:``），
        所以这里翻成 ``user:<id>``；翻不出来就返回空，由调用方走"显式声明原因"。
        """
        key = str(scope_key or "").strip()
        if key.startswith("group:") and len(key) > len("group:"):
            return key
        if key.startswith("user:") and len(key) > len("user:"):
            return key
        if key.startswith("private:") and len(key) > len("private:"):
            return f"user:{key[len('private:') :]}"
        return ""

    async def consider_collect(
        self, media: MediaContent, *, vision: VisionResult | None = None
    ) -> AcquisitionDecision:
        """Background: should the character keep this sticker? (never blocks chat)."""
        if not self.enabled or not self.config.auto_collect:
            return AcquisitionDecision(decision="reject", reason_codes=["disabled"])
        if not media.is_sticker_source:
            return AcquisitionDecision(decision="reject", reason_codes=["not_sticker"])
        asset = self.analyzer.analyze(media, vision)
        # V35-05：vision 重分类成的梗图，还得带情绪标签才算真表情包（双重把关）。
        # 只作用于 vision_meme 路径——mface / QQ 显式表情图本来就是贴纸，不查情绪。
        if media.source_type == "vision_meme" and not asset.emotion_tags and not asset.emoji_id:
            return AcquisitionDecision(
                decision="reject", confidence=0.9, novelty=0.0, reason_codes=["no_emotion_tag"]
            )
        decision = await self.acquisition.evaluate(asset, self.library)
        if decision.decision == "save":
            asset.novelty = decision.novelty
            await self._persist_file(asset, media)
            await self.library.insert(asset)
        return decision

    # -------------------------------------------------- background vision (A)

    def allow_background_vision(self, scope_key: str) -> bool:
        """Peek-then-consume the hourly background-vision budget for a scope."""
        if not self.config.background_vision_enabled:
            return False
        cap = int(self.config.background_vision_max_per_hour)
        if cap <= 0:
            return False
        hour = time.strftime("%Y-%m-%d %H", time.localtime(float(self._clock())))
        key = scope_key or "global"
        stored, used = self._bg_vision.get(key, (hour, 0))
        if stored != hour:
            used = 0
        if used >= cap:
            self._bg_vision[key] = (hour, used)
            return False
        self._bg_vision[key] = (hour, used + 1)
        return True

    async def recognize(self, media: MediaContent, *, scope_key: str = "") -> RecognitionOutcome:
        """Download + vision for an incoming image/sticker (no acquisition).

        Split out so the *decision* (reply or not) can wait for the result and
        use it, and the acquisition step happens afterwards.
        """
        if not self.enabled or not self.config.background_vision_enabled:
            return RecognitionOutcome(status="disabled")
        if not self.allow_background_vision(scope_key):
            return RecognitionOutcome(status="throttled")
        if not (self.vision.enabled and media.url):
            return RecognitionOutcome(status="done")
        audience = self._audience_scope_from_key(scope_key)
        if media.media_type == "video":
            return await self._recognize_video(media, audience)
        data = await self._download(media.url)
        if data is not None:
            if not media.sha256:
                media.sha256 = sha256_bytes(data[0])
            if not media.file_size:
                media.file_size = len(data[0])
            vision = await self.vision.analyze(
                data_url_from_bytes(data[0], data[1] or "image/jpeg"),
                sha256_hash=media.sha256,
                audience_scope=audience,
            )
        else:
            vision = await self.vision.analyze(
                media.url, sha256_hash=media.sha256, audience_scope=audience
            )
        return RecognitionOutcome(
            status="done",
            vision=vision,
            vision_text=vision.as_text() if vision is not None else "",
        )

    async def _recognize_video(self, media: MediaContent, audience: str) -> RecognitionOutcome:
        """下载视频本体 → 抽帧第一帧（封面）→ 帧进 vision。

        可降级：下载失败、ffmpeg 不可用或抽帧失败都返回无 vision 的 done，
        绝不崩、绝不硬依赖 ffmpeg。
        """
        data = await self._download_video(media.url)
        if data is None:
            return RecognitionOutcome(status="done", vision=None, vision_text="")
        frames = extract_frames(data[0], max_frames=1)
        if not frames:
            return RecognitionOutcome(status="done", vision=None, vision_text="")
        if not media.file_size:
            media.file_size = len(data[0])
        vision = await self.vision.analyze(
            data_url_from_bytes(frames[0], "image/jpeg"),
            sha256_hash=sha256_bytes(frames[0]),
            audience_scope=audience,
        )
        return RecognitionOutcome(
            status="done",
            vision=vision,
            vision_text=vision.as_text() if vision is not None else "",
        )

    async def _download_video(self, url: str) -> tuple[bytes, str] | None:
        """Fetch a video file under a video-specific policy（放行 video/*）。"""
        if not url:
            return None
        if not bool(getattr(self.config, "remote_fetch_enabled", True)):
            self._log.warning("[Media] video download disabled by config")
            return None
        video_policy = FetchPolicy(
            allowed_hosts=self.fetch_policy.allowed_hosts,
            allow_http=self.fetch_policy.allow_http,
            max_bytes=int(getattr(self.config, "max_video_download_bytes", 64 * 1024 * 1024)),
            allowed_content_types=("video/", "application/octet-stream"),
            max_redirects=self.fetch_policy.max_redirects,
        )
        try:
            return await safe_fetch(url, video_policy)
        except MediaFetchRejected as exc:
            self._log.warning("[Media] video rejected: reason=%s detail=%s", exc.reason, exc.detail)
            return None
        except Exception:  # noqa: BLE001 - download trouble never breaks chat
            self._log.warning("[Media] video download failed: %s", url[:80])
            return None

    async def background_recognize_and_collect(
        self,
        media: MediaContent,
        *,
        scope_key: str = "",
        vision: VisionResult | None = None,
    ) -> BackgroundMediaOutcome:
        """Recognize a sticker-like image and consider keeping it (never blocks)."""
        if vision is not None:
            decision = await self.consider_collect(media, vision=vision)
            return BackgroundMediaOutcome(
                status="done", vision_text=vision.as_text(), decision=decision
            )
        outcome = await self.recognize(media, scope_key=scope_key)
        if outcome.status != "done":
            return BackgroundMediaOutcome(status=outcome.status)
        decision = await self.consider_collect(media, vision=outcome.vision)
        return BackgroundMediaOutcome(
            status="done", vision_text=outcome.vision_text, decision=decision
        )

    async def _guarded_fetcher(self, url: str) -> tuple[bytes, str]:
        """默认下载器：走 D30 策略（协议/主机/逐跳/体积/类型）。"""
        if not bool(getattr(self.config, "remote_fetch_enabled", True)):
            raise MediaFetchRejected("remote_fetch_disabled")
        return await safe_fetch(url, self.fetch_policy)

    async def _download(self, url: str) -> tuple[bytes, str] | None:
        """Fetch a URL once; later calls (vision + persist) reuse the bytes."""
        if not url:
            return None
        cached = self._downloaded.get(url)
        if cached is not None:
            return cached
        try:
            data, content_type = await self._fetch_file(url)
            if not data:
                return None
            self._downloaded[url] = (data, content_type)
            if len(self._downloaded) > 20:
                del self._downloaded[next(iter(self._downloaded))]
            return data, content_type
        except MediaFetchRejected as exc:
            # D30：拒绝要具名——"没下载下来"和"被策略拦下"不是一回事。
            self._log.warning(
                "[Media] remote media rejected: reason=%s detail=%s", exc.reason, exc.detail
            )
            return None
        except Exception:  # noqa: BLE001 - download trouble never breaks chat
            self._log.warning("[Media] download failed: %s", url[:80])
            return None

    # ------------------------------------------------- v1.2 vision collection

    @staticmethod
    def looks_like_sticker(vision: VisionResult) -> bool:
        """Only a **structured** signal counts — **理解 ≠ 收藏**, and text never decides.

        历史两版都不对：先是“识别出图上有字就算表情包”，再是“描述里含‘表情包’就算”。
        后者仍由自由文本决定，而描述里含发送者可控的图内文字——陌生人发一张写着
        “表情包”的截图照样能被收进图库。现在只认视觉结果的结构化字段
        ``sticker_like``（提示词要求只按画面风格判断、禁止依据图内文字），
        默认 False，且与 ``ocr_text`` 完全分离。
        """
        return bool(getattr(vision, "sticker_like", False))

    @staticmethod
    def as_sticker_candidate(item: MediaContent) -> MediaContent:
        """Reclassify one vision-confirmed meme into a sticker source."""
        return item.model_copy(update={"media_type": "sticker", "source_type": "vision_meme"})

    async def collect_recognized(
        self, item: MediaContent, vision: VisionResult | None
    ) -> AcquisitionDecision | None:
        """Acquire a *recognized* item, keeping the media-type boundary intact.

        Stickers are collected directly; a plain image only when vision calls
        it a meme (§ v1.1: a photo is never a sticker on its own). A video's
        cover is metadata, never a sticker source — even if the cover looks
        like a meme.
        """
        if item.media_type == "video":
            return None
        if item.media_type == "sticker":
            return await self.consider_collect(item, vision=vision)
        if vision is not None and self.looks_like_sticker(vision):
            return await self.consider_collect(self.as_sticker_candidate(item), vision=vision)
        return None

    async def _persist_file(self, asset: StickerAsset, media: MediaContent) -> None:
        """Download the image so 'saved' is literally true (metadata-only before).

        Native faces have no file; assets that already carry a real file skip.
        A failed download keeps the asset metadata-only and logs why.
        """
        if media.media_type == "native_face":
            return
        raw_url = media.url or ""
        if not raw_url or (asset.file_path and Path(asset.file_path).exists()):
            return
        try:
            fetched = await self._download(raw_url)
            if fetched is None:
                raise ValueError("empty download")
            data, content_type = fetched
            digest = sha256_bytes(data)
            mime = (content_type or "image/jpeg").split(";")[0].strip().lower()
            ext = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/gif": ".gif",
                "image/webp": ".webp",
            }.get(mime, ".jpg")
            directory = project_path(self.config.sticker_dir) / "library"
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"{digest}{ext}"
            target.write_bytes(data)
            asset.file_path = str(target)
            asset.file_name = target.name
            asset.mime_type = mime
            asset.file_size = len(data)
            asset.sha256 = digest
            if not asset.phash:
                asset.phash = average_hash(data)
            self._log.info("[Media.Sticker] downloaded %s (%d bytes)", target.name, len(data))
        except Exception:  # noqa: BLE001 - collection must never break chat
            self._log.warning(
                "[Media.Sticker] file download failed (%s) — keeping metadata only",
                raw_url[:80],
            )

    # ------------------------------------------------------------- outgoing

    def decide_expression(
        self, context: ExpressionContext, *, user_text: str, scope_key: str
    ) -> ExpressionDecision:
        return self.expression.decide(context, user_text=user_text, scope_key=scope_key)

    async def select(
        self, decision: ExpressionDecision, *, scope_key: str = ""
    ) -> StickerAsset | NativeFace | None:
        if not decision.selection_required:
            return None
        return await self.selector.select(decision, scope_key=scope_key)

    def build_message(self, item: StickerAsset | NativeFace) -> Message:
        return self.sender.build_message(item)

    def note_sent(self, scope_key: str, sticker_id: str = "") -> None:
        self.expression.note_sent(scope_key)
        if sticker_id:
            self.selector.note_selected(sticker_id)
