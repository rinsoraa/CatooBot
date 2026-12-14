"""Media / sticker data models (v1.1).

The central distinction (v1.1 §2.1/§7/§52): an ordinary ``image`` is *never* a
sticker. Media is classified into ``image / sticker / native_face / unknown``
and only ``sticker`` sources may ever enter the Sticker Library.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

MediaType = Literal["image", "sticker", "native_face", "video", "unknown"]
SourceType = Literal["qq_image", "qq_mface", "qq_face", "qq_video", "manual_import", "vision_meme"]
StickerStatus = Literal[
    "active", "disabled", "duplicate", "archived", "invalid", "analyzing", "rejected"
]
AcquisitionDecisionKind = Literal["save", "reject", "defer"]
ResponseMode = Literal["text", "text_and_sticker", "sticker_only"]


class MediaContent(BaseModel):
    """Normalized media extracted from an incoming message (spec v1.1 §4)."""

    media_id: str = ""
    media_type: MediaType = "unknown"
    source_type: SourceType = "qq_image"
    file: str = ""
    url: str = ""
    mime_type: str = ""
    file_size: int = 0
    sha256: str = ""
    width: int = 0
    height: int = 0
    duration: float = 0.0
    is_animated: bool = False
    # QQ market-emoji metadata (kept for mface reuse, spec v1.1 §31)
    emoji_id: str = ""
    emoji_package_id: str = ""
    emoji_key: str = ""
    emoji_summary: str = ""
    # face id (native QQ emoji)
    face_id: int = 0
    # provenance (audit only, never exposed to other users)
    source_message_id: str = ""
    source_user_id: str = ""
    source_group_id: str = ""
    created_at: int = 0

    @property
    def is_sticker_source(self) -> bool:
        """Whether this media may legitimately enter the Sticker Library."""
        return self.media_type == "sticker" or self.source_type == "manual_import"


#: 一张表情「适合用在什么场合」的闭集（Life与记忆 2026-12-12 定的 8 类）。
#: 库里存的是**界面标签**（``安慰``），顺序有意义：第一个是主用途，其余放「另有」。
#: 规则：每张 1～3 个；给不出就留空，**绝不填保底类别**——否则每张图都挂同一个假标签。
USAGE_SCENES: dict[str, str] = {
    "comfort": "安慰",
    "smooth": "缓和",
    "thanks": "道谢",
    "praise": "夸奖",
    "tease": "吐槽",
    "coax": "撒娇",
    "reply": "应答",
    "vent": "自嘲",
}
#: 闭集的界面标签（顺序同上），提示词与校验都用它。
USAGE_SCENE_LABELS: tuple[str, ...] = tuple(USAGE_SCENES.values())
#: 标签 → id：模型给的是中文，库里存 id（Life与记忆 2026-12-12 定的列口径）。
USAGE_SCENE_IDS: dict[str, str] = {label: key for key, label in USAGE_SCENES.items()}


def usage_scene_labels(ids: list[str] | tuple[str, ...]) -> list[str]:
    """id 列表 → 中文标签列表，保序；认不出的 id 直接跳过（绝不把 ``comfort`` 甩给用户）。"""
    out: list[str] = []
    for item in ids or []:
        label = USAGE_SCENES.get(str(item))
        if label and label not in out:
            out.append(label)
    return out


#: 情绪闭集（Life与记忆 2026-12-12）：``_infer_emotion`` 那 7 个 + 内置 QQ 表情的 2 个。
#: 模型只在这 9 个里选；只在该列为空时补，已有推断结果时不覆盖。
EMOTIONS: tuple[str, ...] = (
    "开心",
    "难过",
    "生气",
    "震惊",
    "无语",
    "尴尬",
    "疲惫",
    "害羞",
    "亲密",
)


class VisionResult(BaseModel):
    """Structured image understanding (v1.1 §5.1) — no hidden chain-of-thought (§99)."""

    image_id: str = ""
    summary: str = ""
    #: 表情的显示短名（模型给的中文短名，≤20 字）。**只是显示名**，不改磁盘文件名。
    name: str = ""
    #: 这张适合用在什么场合，取值必须是 :data:`USAGE_SCENE_LABELS` 里的一个。
    usage_scenes: list[str] = Field(default_factory=list)
    #: 情绪，只从 :data:`EMOTIONS` 里选；只在推断不出情绪时才用。
    emotion: str = ""
    objects: list[str] = Field(default_factory=list)
    scene: str = ""
    ocr_text: list[str] = Field(default_factory=list)
    people_count: int = 0
    actions: list[str] = Field(default_factory=list)
    mood: str = ""
    visual_tags: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    #: 结构化“像不像表情包/梗图”判定（D30-C②）：只按**画面风格**回答，
    #: 提示词明确禁止依据图上的文字。默认 False —— 没有这个信号就不进收藏。
    sticker_like: bool = False

    def as_text(self) -> str:
        """A compact human-readable description for the character context."""
        bits: list[str] = []
        if self.summary:
            bits.append(self.summary)
        if self.scene:
            bits.append(f"场景：{self.scene}")
        if self.objects:
            bits.append("包含：" + "、".join(self.objects[:6]))
        if self.ocr_text:
            bits.append("文字：" + " ".join(self.ocr_text[:4]))
        if self.people_count:
            bits.append(f"约 {self.people_count} 人")
        if self.actions:
            bits.append("动作：" + "、".join(self.actions[:4]))
        if self.mood:
            bits.append(f"氛围：{self.mood}")
        return "；".join(bits) or "（未识别出内容）"


def file_stem(name: str) -> str:
    """文件名去扩展名；没有扩展名就原样返回。只做显示用，不碰磁盘。"""
    raw = str(name or "").strip()
    if "." not in raw:
        return raw
    return raw.rsplit(".", 1)[0]


#: 显示名里一律不出现的字符：路径分隔符 + Windows 文件名非法字符 + 控制字符。
#: 显示名不落到磁盘，但这串字符照样会让「另存为」「导出」炸掉，早挡住比晚挡住便宜。
_NAME_FORBIDDEN = set('/\\:*?"<>|') | {chr(code) for code in range(0x20)}

#: 连续 6 位以上数字：QQ 号/手机号/一长串哈希都是这种形状，名字里不该带（Life与记忆 2026-12-12）。
_NAME_DIGIT_RUN = re.compile(r"\d{6,}")


def clean_display_name(raw: str, *, limit: int = 20) -> str:
    """模型给的名字 → 能安全显示的短名。

    去路径符号、合并空白、去首尾的点和空格（Windows 上尾点尾空格会被悄悄吃掉），
    去掉图片扩展名，最后截到 ``limit`` 字。清理后什么都不剩就返回 ``""``——
    由调用方兜底成文件名，**不许留空**。
    """
    text = "".join(ch for ch in str(raw or "") if ch not in _NAME_FORBIDDEN)
    text = " ".join(text.split())
    text = _NAME_DIGIT_RUN.sub("", text)  # 号码/长哈希不进名字
    for suffix in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        if text.lower().endswith(suffix):
            text = text[: -len(suffix)]
            break
    text = text.strip(" .\t")
    text = "".join(ch for ch in text if ch not in _NAME_FORBIDDEN).strip()
    return text[:limit].strip()


class StickerAsset(BaseModel):
    """One sticker in the character's library (spec v1.1 §8/§52: an asset, not Memory)."""

    id: str = ""
    file_path: str = ""
    file_name: str = ""
    #: 界面上叫的名字（模型起的中文短名 / 兜底是文件名去扩展名）。
    #: 磁盘上的文件**不跟着改名**——改名失败会让老记录找不到图，为一个好看的名字不值。
    display_name: str = ""
    #: 适合用在什么场合，闭集见 :data:`USAGE_SCENES`。第一个是主用途。
    usage_scenes: list[str] = Field(default_factory=list)
    #: 名字从哪来的：``model``（模型起的）或 ``file``（兜底用的文件名）。
    #: 有它才能回答"这个名字是不是编的"，也让补名字能只挑没名字的行。
    name_source: str = ""
    #: 起名时间（Unix 秒）；没起过就是 0。
    named_at: int = 0
    mime_type: str = ""
    file_size: int = 0
    sha256: str = ""
    phash: str = ""
    width: int = 0
    height: int = 0
    is_animated: bool = False

    origin: str = "manual_import"
    origin_user_id: str = ""
    origin_group_id: str = ""
    origin_message_id: str = ""

    emoji_id: str = ""
    emoji_package_id: str = ""
    emoji_key: str = ""

    visual_summary: str = ""
    ocr_text: str = ""
    emotion_tags: list[str] = Field(default_factory=list)
    intent_tags: list[str] = Field(default_factory=list)
    scene_tags: list[str] = Field(default_factory=list)
    style_tags: list[str] = Field(default_factory=list)
    general_tags: list[str] = Field(default_factory=list)

    intensity: float = 0.0
    humor: float = 0.0
    expressiveness: float = 0.0
    reusability: float = 0.0
    novelty: float = 0.0
    quality_score: float = 0.0
    safety_status: str = "ok"

    analysis_version: str = ""
    analysis_model: str = ""
    analyzed_at: int = 0
    embedding_status: str = "none"

    usage_count: int = 0
    last_used_at: int = 0
    last_selected_at: int = 0

    created_at: int = 0
    updated_at: int = 0
    status: StickerStatus = "active"

    @property
    def label(self) -> str:
        """界面上显示的名字，永远不空。

        顺序：模型起的显示名 → 文件名去扩展名 → 表情包里的 key → 「未命名表情」。
        老库里已有、还没跑过命名的行靠这一层兜底，不会显示成空白。
        """
        if self.display_name:
            return self.display_name
        stem = file_stem(self.file_name)
        return stem or self.emoji_key or "未命名表情"

    @property
    def all_tags(self) -> list[str]:
        tags: list[str] = []
        for group in (
            self.emotion_tags,
            self.intent_tags,
            self.scene_tags,
            self.style_tags,
            self.general_tags,
        ):
            tags.extend(group)
        # de-dupe, preserve order
        seen: set[str] = set()
        out: list[str] = []
        for tag in tags:
            if tag not in seen:
                seen.add(tag)
                out.append(tag)
        return out


class AcquisitionDecision(BaseModel):
    """Should the character save this sticker? (spec v1.1 §10/§70, independent of use)"""

    decision: AcquisitionDecisionKind = "reject"
    confidence: float = 0.0
    novelty: float = 0.0
    reusability: float = 0.0
    expressiveness: float = 0.0
    reason_codes: list[str] = Field(default_factory=list)


class ExpressionDecision(BaseModel):
    """Should the character use a sticker right now? (spec v1.1 §24/§70, independent of save)"""

    response_mode: ResponseMode = "text"
    sticker_intent: str = ""
    emotion: str = ""
    intensity: float = 0.0
    selection_required: bool = False


class NativeFace(BaseModel):
    """A QQ native emoji the character may use (spec v1.1 §30)."""

    face_id: int
    display_name: str = ""
    emotion: str = ""
    intent: str = ""
    tags: list[str] = Field(default_factory=list)


class ExpressionContext(BaseModel):
    """Expression-relevant context exposed to Social/Character layers (spec v1.1 §27/§54)."""

    incoming_media_type: str = ""
    incoming_sticker_semantics: str = ""
    image_context: str = ""
    expression_opportunity: float = 0.0
    # v1.2 §90: character affect feeds the expression choice (e.g. high
    # turn-level amusement suggests a cheerful sticker even for flat text).
    emotion_hint: str = ""
