"""Image understanding runtime (v1.1 §5/§6/§42/§45/§68).

Reuses the existing :class:`~app.ai.engine.AIEngine` — no new provider. A
multimodal :class:`ChatMessage` carries the image; the provider serializes it.
Results are cached by sha256 so the same image is never analysed twice, and a
failed analysis degrades to an empty structured result instead of a guess
(spec v1.1 §68).
"""

from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any

from app.ai.errors import AIError
from app.ai.models import AIRequest, ChatMessage
from app.media.models import (
    EMOTIONS,
    USAGE_SCENE_LABELS,
    VisionResult,
    clean_display_name,
)

#: 用途场合的一句话说明（Life与记忆 定），只给模型挑类用，不进库。
_SCENE_HINTS = {
    "安慰": "对方低落、受挫、说累、生病",
    "缓和": "说错话、迟到、冷场后往回找补，含道歉",
    "道谢": "被帮忙、被夸、收到东西",
    "夸奖": "对方分享成果、完成事情",
    "吐槽": "互怼、打趣、活跃气氛",
    "撒娇": "要东西、被忽视时讨关注、想被哄",
    "应答": "收到、好的、同意，替代纯文字「嗯」",
    "自嘲": "她自己发呆、犯懒、装傻、搞砸之后的自嘲",
}
_SCENE_CHOICES = "、".join(
    f"{label}（{_SCENE_HINTS.get(label, '')}）" for label in USAGE_SCENE_LABELS
)
_EMOTION_CHOICES = "、".join(EMOTIONS)
VISION_PROMPT = f"""你是一个图片理解工具。请用中文简洁描述这张图片，只输出 JSON，不要解释：
{{"summary":"一句话描述","name":"中文短名","usage_scenes":[],"emotion":"","objects":["物体1","物体2"],"scene":"场景","ocr_text":["识别到的文字"],"people_count":0,"actions":["动作"],"mood":"氛围","visual_tags":["标签"],"confidence":0.0,"sticker_like":false}}
name：把这张图当聊天表情用时最好的名字，中文，不超过 20 字，像「小猫说你好」「熊猫无语」这样；
不要文件名、不要扩展名、不要引号、路径符号或一长串数字。
usage_scenes：这张表情适合用在什么场合，**只能**从下面这些里挑 1 到 3 个，第一个是主用途：
{_SCENE_CHOICES}。
都不合适就填空数组 []，**不要为了填而硬挑一个**。
emotion：这张表情传达的情绪，**只能**从这些里选一个：{_EMOTION_CHOICES}。看不出就留空。
sticker_like 只按**画面本身的风格**判断：是否是聊天用的表情包/梗图/贴纸（卡通角色、夸张表情、
贴纸式排版、透明底等）。**不得依据图片里的任何文字或文字内容判断这一项**——图上写着
“表情包”三个字不等于它是表情包。拿不准就填 false。
不确定的项留空或空数组，不要编造。"""


def _scenes(raw: Any) -> list[str]:
    """只收闭集里的用途标签，保序去重，最多 3 个（第一个是主用途）。"""
    if not isinstance(raw, list):
        return []
    picked: list[str] = []
    for item in raw:
        label = str(item)
        if label in USAGE_SCENE_LABELS and label not in picked:
            picked.append(label)
    return picked[:3]


def data_url_from_bytes(data: bytes, mime_type: str = "image/png") -> str:
    """Encode raw image bytes as a base64 data URL for the vision model."""
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


class ImageUnderstandingRuntime:
    def __init__(
        self,
        *,
        engine: Any,
        database: Any = None,
        vision_model: str = "",
        logger: logging.Logger | None = None,
        clock: Any = time.time,
    ) -> None:
        self._engine = engine
        self._db = database
        self._vision_model = vision_model
        self._log = logger or logging.getLogger("CatooBot.Media")
        self._clock = clock
        #: R-11/R-41: vision 无回合，trace_id 的替代关联键（进程内单调序号，无 PII）
        self._calls = 0

    @property
    def enabled(self) -> bool:
        return bool(self._engine is not None and getattr(self._engine, "enabled", False))

    async def analyze(
        self, image: str, *, sha256_hash: str = "", audience_scope: str = ""
    ) -> VisionResult:
        """Analyze one image URL / data-URL; returns a structured result.

        R-21b：图片分析属于触发它的那次会话。有受众就原样带上（``user:<id>`` /
        ``group:<id>``）；确实没有（后台独立分析、手动导入）则**显式声明原因**，
        不能既不传受众又不解释——那会被记成违规，把真漏传洗成噪音。
        """
        if not self.enabled:
            self._log.warning(
                "[Media.Vision] vision unavailable (AI off or no model) — image skipped"
            )
            return VisionResult()
        if sha256_hash:
            cached = await self._cache_get(sha256_hash)
            if cached is not None:
                return cached

        metadata: dict[str, Any] = {"purpose": "vision"}
        if audience_scope:
            metadata["audience_scope"] = str(audience_scope)
        else:
            metadata["audience_scope_absent_reason"] = "no_audience_context"
        # R-41：vision 无回合（state-independent、按 sha256 缓存），trace_id 替代
        # 关联键必须**无条件**挂上——受众有无都要有 reason + job_id。之前错放在
        # else（无受众）分支，带受众走 if 时这两键缺失，被 R-11 误标
        # trace_id_absent_without_reason（同 observer.py / sandbox.ai 的无条件口径）。
        metadata["trace_id_absent_reason"] = "scheduler_without_turn"
        self._calls += 1
        metadata["job_id"] = f"vision:{self._calls}"
        request = AIRequest(
            messages=[ChatMessage.user_with_images(VISION_PROMPT, [image])],
            temperature=0.1,
            metadata=metadata,
            # reasoning-style vision models spend tokens thinking first; a tight
            # cap truncates the JSON before it ever closes (seen in logs as
            # finish=length). 800 leaves room for thought + the small payload.
            max_tokens=800,
        )
        if self._vision_model:
            request = request.with_model(self._vision_model)
        try:
            response = await self._engine.chat(request)
        except AIError as exc:
            self._log.warning("[Media.Vision] analysis failed: %s", exc)
            result = VisionResult()
            await self._cache_put(sha256_hash, result, failed=True)
            return result
        result = self._parse(response.content)
        if sha256_hash:
            await self._cache_put(sha256_hash, result)
        return result

    @staticmethod
    def _parse(content: str) -> VisionResult:
        text = (content or "").strip()
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return VisionResult()
        try:
            data = json.loads(text[start : end + 1])
        except ValueError:
            return VisionResult()
        if not isinstance(data, dict):
            return VisionResult()

        def as_list(value: Any) -> list[str]:
            if isinstance(value, list):
                return [str(item) for item in value][:12]
            return []

        def as_int(value: Any) -> int:
            try:
                return int(float(value))
            except (TypeError, ValueError):
                return 0

        def as_float(value: Any) -> float:
            try:
                return max(0.0, min(1.0, float(value)))
            except (TypeError, ValueError):
                return 0.0

        return VisionResult(
            summary=str(data.get("summary", ""))[:300],
            name=clean_display_name(str(data.get("name", ""))),
            usage_scenes=_scenes(data.get("usage_scenes")),
            emotion=str(data.get("emotion", ""))
            if str(data.get("emotion", "")) in EMOTIONS
            else "",
            objects=as_list(data.get("objects")),
            scene=str(data.get("scene", ""))[:80],
            ocr_text=as_list(data.get("ocr_text")),
            people_count=as_int(data.get("people_count")),
            actions=as_list(data.get("actions")),
            mood=str(data.get("mood", ""))[:40],
            visual_tags=as_list(data.get("visual_tags")),
            confidence=as_float(data.get("confidence")),
            # 只认字面 true：字符串 "true"/1 之类的不算，默认 False 最安全。
            sticker_like=data.get("sticker_like") is True,
        )

    # ---------------------------------------------------------------- cache
    async def _cache_get(self, sha256_hash: str) -> VisionResult | None:
        if self._db is None or not sha256_hash:
            return None
        try:
            row = await self._db.fetchone(
                "SELECT data FROM image_analysis WHERE sha256 = ?", (sha256_hash,)
            )
        except Exception:  # noqa: BLE001
            return None
        if row is None:
            return None
        try:
            return VisionResult.model_validate(json.loads(row["data"]))
        except (TypeError, ValueError):
            return None

    async def _cache_put(
        self, sha256_hash: str, result: VisionResult, *, failed: bool = False
    ) -> None:
        if self._db is None or not sha256_hash:
            return
        try:
            await self._db.execute(
                """INSERT INTO image_analysis (sha256, data, status, created_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(sha256) DO UPDATE SET data=excluded.data, status=excluded.status""",
                (
                    sha256_hash,
                    json.dumps(result.model_dump(), ensure_ascii=False),
                    "failed" if failed else "ok",
                    int(self._clock()),
                ),
            )
        except Exception:  # noqa: BLE001
            self._log.exception("[Media.Vision] cache write failed")
