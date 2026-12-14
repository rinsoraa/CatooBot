"""第一方「聊天」：本机与主人的对话，和 QQ 私聊**分开存**，但同一个人物、同一份记忆。

三条边界（维护者与 Chief 在 2026-11-25/26 定的口径）：

* **分开存**：这一路只写 ``conversations.session_id = local:<person_id>``；
  QQ 私聊用的是 ``private:<qq>``，两者各行其是，谁也读不到对方的历史。
* **同一个人物**：主人取自现在生效的核心好友映射（``Bot.core_friend_map``），
  再经身份解析器落到既有档案人物（``person_bible_*``）。**绝不新建人物**——
  解析不出档案人物就拒绝，不猜、不备一个。这份映射有没有经过档案校验由
  ``Bot.core_friend_binding['verified']`` 回答：未校验时照旧可用（沙盒关着也要能聊），
  但这一路不会自称"已校验"，拒绝原因也按未校验单独给。
* **同一份记忆**：模型上下文照旧由沙盒的认知上下文装配（记忆、关系、生活状态），
  所以两段对话是同一份记忆；不同的只是「最近说了什么」这段历史。

另外：这一路只在本机会话里落库，**不经过 OneBot 网关，不发任何 QQ 消息**。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.ai.models import ChatMessage
from app.media.models import usage_scene_labels

if TYPE_CHECKING:
    from app.core.bot import Bot

#: 本机会话的 session 前缀（与 QQ 的 ``private:`` / ``group:`` 并列而不相交）
LOCAL_SESSION_PREFIX = "local:"

#: QQ 侧会话的两种前缀（``private:<号>`` / ``group:<群号>``）
QQ_PRIVATE_PREFIX = "private:"
QQ_GROUP_PREFIX = "group:"


def is_local_session(session_id: str) -> bool:
    """这个 session_id 是不是第一方（本机）会话。

    两种记录分开存是产品口径：「消息」页只该看到 QQ 那边。判断必须落在服务端，
    前端过滤只是把行藏起来，任何调用方照样读得到（审计 2026-11-26）。
    """
    return str(session_id or "").startswith(LOCAL_SESSION_PREFIX)


def is_qq_session(session_id: str) -> bool:
    """这个 session_id 是不是 QQ 侧的会话（``private:<号>`` / ``group:<群号>``）。

    空尾（``private:``）不算合法会话：它不对应任何一个人或群，放过去只会
    让删除/清空落到一行没有主人的数据上。
    """
    session = str(session_id or "")
    for prefix in (QQ_PRIVATE_PREFIX, QQ_GROUP_PREFIX):
        if session.startswith(prefix) and session[len(prefix) :].strip():
            return True
    return False


#: 这一路喂给模型的历史条数（另有一条硬上限防跑飞）
LOCAL_HISTORY_LIMIT = 20
#: ``GET`` 一次最多回多少条
LOCAL_READ_LIMIT_MAX = 200

#: 落库/读取用的角色名，与 conversations 表既有取值一致
_ROLE_USER = "user"
_ROLE_ASSISTANT = "assistant"

# ---------------------------------------------------------------- 本机附件
# 这三个上限管的是**本机上传的字节**，与 media.max_download_bytes（远端下载）
# 是两套口径：那边限制"从公网往回收多少"，这里限制"用户往软件里丢多大"。
MAX_IMAGE_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_VIDEO_UPLOAD_BYTES = 64 * 1024 * 1024
MAX_FILE_UPLOAD_BYTES = 8 * 1024 * 1024

#: 历史行里表示「这条是表情」的行内标记。**不改表结构**（少一次迁移就少一道门禁），
#: 前端按前缀识别、不把标记本身画出来；喂模型前会被剥掉（见 ``_strip_markers``）。
STICKER_MARKER_PREFIX = "[[sticker:"
MARKER_SUFFIX = "]]"
#: 只发了图片/视频/文件、一个字没打时的占位标记
KIND_MARKERS = {"image": "[[image]]", "video": "[[video]]", "file": "[[file]]"}


@dataclass(frozen=True)
class LocalAttachment:
    """用户从本机丢进来的一个文件（只在本进程内传递，不落盘）。"""

    filename: str
    data: bytes
    content_type: str = ""


def sniff_media_kind(data: bytes, filename: str = "") -> str:
    """按**魔数**判 image / video / file；扩展名不算数（可以随便写）。

    只认这几种，其余一概 ``file``：给不认识的字节强行"理解"等于编造。
    """
    head = bytes(data[:16])
    if head.startswith(b"\x89PNG\r\n\x1a\n") or head.startswith(b"\xff\xd8\xff"):
        return "image"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video"  # Matroska / WebM
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "video"  # mp4 / mov / m4v
    if head.startswith(b"RIFF") and head[8:12] == b"AVI ":
        return "video"
    return "file"


def sniff_mime(data: bytes) -> str:
    """与 :func:`sniff_media_kind` 配套的 MIME（只用于喂视觉模型）。"""
    head = bytes(data[:16])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def strip_markers(content: str) -> str:
    """把历史行里的行内标记剥掉——标记是给界面看的，不是给他"说"的内容。"""
    text = str(content or "")
    while STICKER_MARKER_PREFIX in text:
        start = text.find(STICKER_MARKER_PREFIX)
        end = text.find(MARKER_SUFFIX, start)
        if end < 0:
            text = text[:start]
            break
        text = text[:start] + text[end + len(MARKER_SUFFIX) :]
    for marker in KIND_MARKERS.values():
        text = text.replace(marker, "")
    return text.strip()


#: 这一轮没有回复的**只读原因码**（界面据此说话，不替她猜）。
#: 只在 ``silent`` 为真时给出，回复成功时是空串。
SILENT_MODEL_UNAVAILABLE = "model_unavailable"  # 模型没被调用或调用抛错
SILENT_RESPONSE_INVALID = "response_invalid"  # 模型答了，但不是能发出去的东西（含修一次仍不合格）
SILENT_BY_CHOICE = "silent_by_choice"  # 她按自己的判断选择这一轮不说
SILENT_LOW_CONFIDENCE = "low_confidence"  # 答了但不确信，按规则不打出去
SILENT_NOT_ALLOWED = "not_allowed"  # 这一轮的角色上限不允许开口
SILENT_NO_REPLY = "no_reply"  # 其它：没有可发的内容


def classify_silence(*, source: str, reason: str, failure: str) -> str:
    """把内部的结构性原因归成一个稳定码（给界面用，不含任何模型原文）。

    ``failure`` 来自 ``ConversationRuntime.take_turn_failure``：它只知道"为什么没拿到
    提案"（模型异常 / 修格式仍不合格），不知道模型说了什么——这正是能安全外露的部分。
    """
    code = str(failure or "")
    if code in {"model_exception", "model_exception_repair", "model_unavailable"}:
        return SILENT_MODEL_UNAVAILABLE
    if code.startswith("repair_failed"):
        return SILENT_RESPONSE_INVALID
    if code:
        return SILENT_RESPONSE_INVALID
    src = str(source or "")
    why = str(reason or "")
    if src == "policy" or why == "response_not_allowed":
        return SILENT_NOT_ALLOWED
    if why == "low_confidence":
        return SILENT_LOW_CONFIDENCE
    if src == "llm":
        return SILENT_BY_CHOICE
    if why == "llm_unavailable_or_invalid":
        # 没有失败码却走了这条：老路径（引擎不可用也算这一类），按模型不可用报。
        return SILENT_MODEL_UNAVAILABLE
    return SILENT_NO_REPLY


class FirstPartyChatError(ValueError):
    """这一路不能继续的原因（文案面向普通用户，不含号码与内部字段名）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LocalMessage:
    """一条本机会话记录（只读投影）。"""

    id: int
    role: str
    content: str
    created_at: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at,
        }


class FirstPartyChatService:
    """本机第一方对话的存储与读取（不含 QQ 发送能力）。"""

    def __init__(self, bot: Bot, *, log: logging.Logger | None = None) -> None:
        self._bot = bot
        self._log = log or logging.getLogger("CatooBot.FirstPartyChat")

    # ------------------------------------------------------------- 主人与人物

    def resolve_owner(self) -> tuple[str, str]:
        """``(qq, person_id)`` —— 现在生效的主人映射 + 它落到的既有档案人物。

        三个人为空的理由要分开报，用户才知道该去改哪一处：没填主人、
        填了不止一位（不猜）、沙盒没起来（没有档案可对）。``verified`` 一并读：
        没有档案可对照时绑定按配置保留（H2 要求沙盒关着也能起），但这一路
        不再把"没有校验过"说成"已校验"（审计 2026-11-26）。
        """
        mapping = self._bot.core_friend_map()
        if not mapping:
            raise FirstPartyChatError(
                "chat.no_owner",
                "还没有设置主人：先在设置里填上主人 QQ 号和档案里的称呼",
            )
        if len(mapping) > 1:
            raise FirstPartyChatError(
                "chat.ambiguous_owner",
                "设置里有多位核心好友，这一页只认一位主人：先只留一个主人",
            )
        qq = next(iter(mapping))
        sandbox = getattr(self._bot, "sandbox", None)
        if sandbox is None:
            raise FirstPartyChatError(
                "chat.sandbox_disabled",
                "生活沙盒没起来，档案里的人对不上：启用沙盒后再试",
            )
        identity = sandbox.persons.for_qq(str(qq))  # 只读解析，不写库
        person_id = str(identity.person_id)
        binding = getattr(self._bot, "core_friend_binding", None) or {}
        verified = bool(binding.get("verified")) if isinstance(binding, dict) else False
        if not person_id.startswith("person_bible_"):
            if not verified:
                # 未校验是"对照不了"，不是"写错了"：两者该给不同的原因。
                raise FirstPartyChatError(
                    "chat.identity_unverified",
                    "这次主人绑定没经过档案校验（沙盒没开或档案没声明核心好友），"
                    "认不出档案里的人：修好档案后重启再试",
                )
            # 解析不到档案人物时绝不新建第二个人：宁可拒绝，让用户去修档案。
            raise FirstPartyChatError(
                "chat.not_archive_person",
                "主人这个号没有对上档案里的人：检查设置里的称呼是否和档案一致",
            )
        if not verified:
            # 结构说明，不带号码与称呼：日志不是私密信息的落点。
            self._log.warning(
                "[FirstPartyChat] owner binding unverified — no archive cross-check;"
                " serving the archive person that matched"
            )
        return str(qq), person_id

    @staticmethod
    def session_id(person_id: str) -> str:
        return f"{LOCAL_SESSION_PREFIX}{person_id}"

    # ------------------------------------------------------------------ 读写

    async def history(self, *, limit: int = 80) -> dict[str, Any]:
        """本机会话的历史（只读；不含 QQ 那边一行）。"""
        _qq, person_id = self.resolve_owner()
        limit = max(1, min(int(limit), LOCAL_READ_LIMIT_MAX))
        session_id = self.session_id(person_id)
        rows = await self._rows(session_id, limit=limit)
        return {
            "person_id": person_id,
            "session_id": session_id,
            "channel": "local",
            "messages": [row.as_dict() for row in rows],
        }

    async def send(
        self,
        text: str,
        *,
        sticker_id: str = "",
        attachment: LocalAttachment | None = None,
    ) -> dict[str, Any]:
        """用户说一句（可带一个表情或一个文件）→ 她回一句。

        三样至少要有一样：文字、表情、文件。识别结果只进提示（``media_context``），
        **不写进他这句话**——原话不可改写这条线，从这里也不能破。
        """
        content = str(text or "").strip()
        sticker_id = str(sticker_id or "").strip()
        if not content and not sticker_id and attachment is None:
            raise FirstPartyChatError("chat.empty_text", "说点什么再发吧")
        qq, person_id = self.resolve_owner()
        session_id = self.session_id(person_id)
        history = await self._model_history(session_id)

        # 识别放在落库之前：太大/读不出来要当场拒，不能先写一行再报错。
        media_context, attachment_info = await self._describe_media(attachment, sticker_id, qq)
        # 原话里带的链接：走**与 QQ 同一个**读取器（app/media/link_reader.py），
        # 结果只进 media_context，不写进他这句话。
        link_context, link_info = await self._describe_links(content)
        media_context = self._with_links(media_context, link_context)
        if link_info:
            # 状态（state / reason / reason_text）照这里回给页面：即使这次没读到，
            # 用户也要能看到为什么——不依赖模型主动解释。
            attachment_info["links"] = link_info

        # 用户这句先落库，再问模型：她没说话、模型抛错，都代表「问过了」，
        # 页面不能装作没发生（旧注释这么说、旧实现却在 ``_turn`` 之后写）。
        # 附件标记**总是**跟在原话后面（没有原话就单存标记）：只存正文的话，
        # 发「一句话 + 一张表情」刷新后那张表情就没了——他明明发了，记录里却没有
        # （审计 2026-12-11 指出的正是这一条）。标记是行内后缀，喂模型前会被剥掉。
        marker = self._marker_for(sticker_id, attachment)
        stored = f"{content}{marker}" if content else marker
        message_row_id = await self._append(session_id, _ROLE_USER, stored)
        # 学习（S5）：这句话是对**同一个人物**说的，所以记为与 QQ 私聊**同结构**的
        # 交互事实（关系增量、显著性、受众都走同一条链）。记账只写结构化事实：
        # 这一路仍然只落 ``local:`` 会话、不写 QQ 历史、不把原话搬进任何统计。
        #
        # 学习要有稳定消息标识：用**已落库那一行的 id**（同一行重投还是同一个键），
        # 所以同一条消息只学一次，而两次独立发言各带自己的行 id，不会被误去重。
        message_key = f"local:{person_id}:{int(message_row_id)}" if message_row_id else ""
        # 一次认领，覆盖关系与抽取：同一条已落库消息重投时，两边都不再发生。
        learned = await self._claim_learning(message_key)
        if learned:
            await self._learn(qq, person_id, content, message_key)
        reply, turn_id, silent_reason, reply_sticker = await self._turn(
            qq,
            person_id,
            content,
            history,
            media_context=media_context,
            sticker_candidates=await self._reply_sticker_candidates(),
        )
        if reply:
            # 她发出去的那条：正文 + 表情标记（只有服务端校验通过的 id 才会走到这里，
            # 模型凭空写的已经在校验里被丢掉）。界面按标记画图，取不到图就按原文显示。
            her_marker = (
                f"{STICKER_MARKER_PREFIX}{reply_sticker}{MARKER_SUFFIX}" if reply_sticker else ""
            )
            await self._append(session_id, _ROLE_ASSISTANT, f"{reply}{her_marker}")
        # 具体事实的学习：跟 QQ 那条链路**同一个**受控抽取器（同一份提示词、同一套
        # 去重与冲突四键），只是入口不同。只喂「他这句话」——识图结果、链接正文与
        # 她自己的回复都不算"他说过什么"。
        if learned:
            await self._extract_facts(qq, person_id, content, reply, turn_id, message_key)
        return {
            "person_id": person_id,
            "session_id": session_id,
            "channel": "local",
            "turn_id": turn_id,
            "reply": reply,
            "silent": not reply,
            # 只读原因码：只在 silent 为真时非空，界面据此说清这一轮为什么没有回复。
            "silent_reason": silent_reason,
            # 这一条带了什么、认没认出来：界面据此说清"看懂了/没看懂"。
            "attachment": attachment_info,
            # 她这条回的表情包（**另一个键**，不复用 attachment：那是用户发来的东西）。
            "reply_attachment": (
                {"kind": "sticker", "sticker_id": reply_sticker} if reply_sticker else None
            ),
        }

    # ------------------------------------------------------------ 媒体识别
    # 复用 QQ 那一套：图片 → ``ImageUnderstandingRuntime``（同一个 vision 实例、
    # 同一套 sha256 缓存），视频 → ``app.media.video.extract_frames`` 抽第一帧再喂
    # 同一个 vision。**不另写一份识别逻辑**，差别只在素材来源（本机字节 vs NapCat url）。

    def _marker_for(self, sticker_id: str, attachment: LocalAttachment | None) -> str:
        if sticker_id:
            return f"{STICKER_MARKER_PREFIX}{sticker_id}{MARKER_SUFFIX}"
        if attachment is not None:
            kind = sniff_media_kind(attachment.data, attachment.filename)
            return KIND_MARKERS.get(kind, KIND_MARKERS["file"])
        return ""

    def _cap_for(self, kind: str) -> int:
        return {
            "image": MAX_IMAGE_UPLOAD_BYTES,
            "video": MAX_VIDEO_UPLOAD_BYTES,
        }.get(kind, MAX_FILE_UPLOAD_BYTES)

    async def _describe_media(
        self, attachment: LocalAttachment | None, sticker_id: str, qq: str
    ) -> tuple[str, dict[str, Any]]:
        """返回 ``(喂提示的媒体描述, 给界面的结构化结果)``。"""
        info: dict[str, Any] = {
            "kind": "",
            "sticker_id": "",
            "recognized": False,
            "reason": "",
            "file_name": "",
            "file_size": 0,
        }
        bits: list[str] = []

        if sticker_id:
            info["kind"] = "sticker"
            info["sticker_id"] = sticker_id
            summary = await self._sticker_summary(sticker_id)
            if summary:
                info["recognized"] = True
                bits.append(f"他发来一个表情包：{summary}")
            else:
                info["reason"] = "sticker_unknown"
                bits.append("他发来一个表情包（你这边没有它的说明）")

        if attachment is not None:
            kind = sniff_media_kind(attachment.data, attachment.filename)
            info["kind"] = info["kind"] or kind
            info["file_name"] = str(attachment.filename or "")[:120]
            info["file_size"] = len(attachment.data)
            if not attachment.data:
                raise FirstPartyChatError("chat.file_empty", "这个文件是空的，换一个")
            cap = self._cap_for(kind)
            if len(attachment.data) > cap:
                raise FirstPartyChatError(
                    "chat.file_too_large",
                    f"文件太大了（上限 {cap // (1024 * 1024)} MB）",
                )
            if kind == "image":
                text, reason = await self._vision_text(attachment.data, qq)
            elif kind == "video":
                text, reason = await self._video_text(attachment.data, qq)
            else:
                text, reason = "", "unsupported_type"
                # 界面要能说清"这个我打不开"：原因码一定要落进 info，
                # 否则前端只能笼统说一句"没识别"，用户不知道是自己的文件类型不对。
                info["reason"] = reason
                bits.append(
                    f"他发来一个文件：{info['file_name'] or '未命名'}（"
                    f"{max(1, len(attachment.data) // 1024)} KB）；你看不到里面的内容"
                )
            if kind in ("image", "video"):
                if text:
                    info["recognized"] = True
                    what = "一张图片" if kind == "image" else "一个视频（抽了第一帧）"
                    bits.append(f"他发来{what}，你看懂了：{text}")
                else:
                    info["reason"] = info["reason"] or reason or "vision_failed"
                    what = "图片" if kind == "image" else "视频"
                    bits.append(f"他发来一个{what}，但这次没看成")

        return "；".join(bit for bit in bits if bit), info

    #: 一次最多给她几个表情候选（提示里只有 id 和一句短说明，不进正文）
    REPLY_STICKER_LIMIT = 12

    @staticmethod
    def _with_links(media_context: str, link_context: str) -> str:
        """把链接资料段并进媒体描述；``link_context`` 为空就**原样返回**。

        关闭态下 ``describe`` 回空串，于是这里一个字符都不加——同一条带链接的消息，
        旧版与新版拼出来的提示**逐字一致**（审计 2026-12-12「关闭时仍改变模型输入」）。
        混合附件也一样：附件那一段保留原样，链接段只在其后追加。
        """
        if not link_context:
            return media_context
        if not media_context:
            return link_context
        return f"{media_context}\n\n{link_context}"

    async def _describe_links(self, text: str) -> tuple[str, list[dict[str, Any]]]:
        """他这句话里的链接 → (喂提示的资料段, 给界面的明细)。

        读取器平时是关着的（``media.link_enabled=False`` 默认），关着时只说
        「没读到：网页读取没开」，绝不假装看过。任何异常都只算这次没读到——
        一个打不开的链接不该让她这轮说不出话。
        """
        reader = getattr(getattr(self._bot, "media", None), "links", None)
        if reader is None:
            return "", []
        try:
            return await reader.describe(text)
        except Exception as exc:  # noqa: BLE001 - 链接读取永不影响这一轮回复
            # 与 QQ 网关同一条口径：只记固定事件 + 异常类型，异常原文与堆栈都不写
            # （异常消息里可能带着网址与查询参数）。见审计 2026-12-12 的低风险。
            self._log.warning("[FirstParty] link read failed type=%s", type(exc).__name__)
            return "", []

    async def _reply_sticker_candidates(self) -> list[dict[str, str]]:
        """她这一轮能回的表情包：**只从库里 ``active`` 的取**，库不可用就是空表。

        两件事同时成立才算数：候选由服务端给（模型拿不到库，只能从这张表里挑），
        最终 id 还要在 ``_validate`` 里再验一次。空库照常说话，只是没有表情可选。
        """
        media = getattr(self._bot, "media", None)
        if media is None or not getattr(media, "enabled", False):
            return []
        try:
            assets = await media.library.all(status="active", limit=self.REPLY_STICKER_LIMIT)
        except Exception:  # noqa: BLE001 - 读不到库不该让她这轮说不出话
            self._log.warning("[FirstParty] sticker library unavailable")
            return []
        out: list[dict[str, str]] = []
        for asset in list(assets)[: self.REPLY_STICKER_LIMIT]:
            # 库里的字段叫 ``id``（``StickerAsset.id`` / ``sticker_assets.id``）。
            # 这里原来读的是 ``sticker_id``，真库上每条都取空 → 候选恒为 []，
            # 于是"她自己挑一张表情"在真实库上根本走不通（审计 2026-12-12）。
            # 假对象上带 ``sticker_id`` 会让离线用例照样绿，所以这里只认真字段。
            sticker_id = str(getattr(asset, "id", "") or "").strip()
            if not sticker_id:
                continue
            # hint 是**她挑表情时唯一看得到的说明**：只放描述的话，新加的「适合什么场合」
            # 就纯属给人看的装饰。所以名字/描述之外还要带上用途（Life与记忆 2026-12-12）。
            label = str(getattr(asset, "display_name", "") or "").strip()
            summary = str(
                getattr(asset, "visual_summary", "") or getattr(asset, "emoji_key", "") or ""
            ).strip()
            hint = (summary[:24] or label)[:24]
            if not hint:
                tags = [str(tag) for tag in (getattr(asset, "emotion_tags", []) or [])][:2]
                hint = "、".join(tags)
            # 库里存的是 id（comfort），给她看的是中文
            scenes = usage_scene_labels(
                [str(scene) for scene in (getattr(asset, "usage_scenes", []) or [])]
            )[:2]
            if hint and scenes:
                hint = f"{hint}｜{'、'.join(scenes)}"
            out.append({"id": sticker_id, "hint": hint})
        return out

    async def _sticker_summary(self, sticker_id: str) -> str:
        """表情包的说明文字（库里的结构化摘要，不是重新识别一遍）。"""
        media = getattr(self._bot, "media", None)
        if media is None or not getattr(media, "enabled", False):
            return ""
        try:
            asset = await media.library.get(sticker_id)
        except Exception:  # noqa: BLE001 - 读库失败只是没有说明
            self._log.warning("[FirstParty] sticker lookup failed")
            return ""
        if asset is None:
            return ""
        parts = [
            str(
                getattr(asset, "visual_summary", "") or getattr(asset, "emoji_key", "") or ""
            ).strip()
        ]
        tags = [str(tag) for tag in (getattr(asset, "emotion_tags", []) or [])][:3]
        if tags:
            parts.append("情绪：" + "、".join(tags))
        scenes = usage_scene_labels(
            [str(scene) for scene in (getattr(asset, "usage_scenes", []) or [])]
        )[:3]
        if scenes:
            parts.append("适合：" + "、".join(scenes))
        return "；".join(part for part in parts if part)

    async def _vision_text(self, data: bytes, qq: str) -> tuple[str, str]:
        """图片 → 与 QQ 同一个 vision 实例；返回 ``(描述, 失败原因码)``。"""
        media = getattr(self._bot, "media", None)
        vision = getattr(media, "vision", None)
        if vision is None or not getattr(vision, "enabled", False):
            return "", "vision_unavailable"
        from app.media.normalizer import sha256_bytes
        from app.media.vision import data_url_from_bytes

        try:
            result = await vision.analyze(
                data_url_from_bytes(data, sniff_mime(data)),
                sha256_hash=sha256_bytes(data),
                # 受众走 QQ 那套写法：``private:`` 不被记录层接受，要用 ``user:``。
                audience_scope=f"user:{qq}",
            )
        except Exception:  # noqa: BLE001 - 识别失败不该让这一轮发不出去
            self._log.warning("[FirstParty] vision failed")
            return "", "vision_failed"
        text = str(getattr(result, "as_text", lambda: "")() or "").strip()
        return text, "" if text else "vision_empty"

    async def _video_text(self, data: bytes, qq: str) -> tuple[str, str]:
        """视频 → 抽第一帧 → 同一个 vision（抽帧与 QQ 同源，缺 ffmpeg 就降级）。"""
        from app.media.video import extract_frames, ffmpeg_exe

        if ffmpeg_exe() is None:
            return "", "ffmpeg_unavailable"
        try:
            frames = await asyncio.to_thread(extract_frames, data, max_frames=1)
        except Exception:  # noqa: BLE001 - 抽帧是 subprocess，失败就降级
            self._log.warning("[FirstParty] frame extraction failed")
            return "", "frame_extract_failed"
        if not frames:
            return "", "frame_extract_failed"
        return await self._vision_text(frames[0], qq)

    async def clear(self) -> dict[str, Any]:
        """清空本机这段对话（QQ 那边一行不动，记忆与关系也不动）。

        会话 id 由服务端按当前主人**算出来**，不接受调用方指定——谁能清哪一段
        不靠前端克制（审计 2026-11-26）。
        """
        _qq, person_id = self.resolve_owner()
        session_id = self.session_id(person_id)
        row = await self._bot.database.fetchone(
            "SELECT COUNT(*) AS n FROM conversations WHERE session_id = ?", (session_id,)
        )
        removed = int(row["n"]) if row else 0
        await self._bot.database.execute(
            "DELETE FROM conversations WHERE session_id = ?", (session_id,)
        )
        # 只记结构（条数与会话名），不记正文。
        self._log.info("[FirstPartyChat] cleared local session rows=%d", removed)
        return {
            "person_id": person_id,
            "session_id": session_id,
            "cleared": True,
            "removed": removed,
        }

    # -------------------------------------------------------------- 内部实现

    def _learning_owner(self) -> dict[str, str]:
        """当前**唯一、已验证**的主人绑定；不成立就返回空（零学习）。

        两个来源都必须成立，缺一不学：

        * 进程侧 ``bot.core_friend_binding['verified']``（启动时按档案校验过）；
        * 运行时侧 ``app.memory.audience.owner_learning_binding``（现场重算，与读侧
          同一个答案）。

        只要其中一个说"没校验过"，这句话就只聊天、不入世界——"当时填对了"不能当成
        "现在还是主人"的通行证。
        """
        binding = getattr(self._bot, "core_friend_binding", None)
        if not isinstance(binding, dict) or binding.get("verified") is not True:
            return {}
        sandbox = getattr(self._bot, "sandbox", None)
        if sandbox is None:
            return {}
        try:
            from app.memory.audience import owner_learning_binding

            return owner_learning_binding(sandbox)
        except Exception:  # noqa: BLE001 - 判定失败等同于"没有合法主人"
            return {}

    def _extract_guard(self, qq: str, person_id: str) -> Any:
        """给后台抽取用的复验闭包：**每条落库前**再问一次"还是那一位主人吗"。

        两道都要过：进程侧/运行时侧判定没变，**且库里这个号仍然只认这一位**
        （换绑、或库里新长出第二个占着同号的人物，都算失效）。
        """

        async def _guard() -> bool:
            current = self._learning_owner()
            if not (
                current
                and str(current.get("qq") or "") == str(qq)
                and str(current.get("person_id") or "") == str(person_id)
            ):
                return False
            from app.memory.audience import learning_binding_is_unique

            return await learning_binding_is_unique(getattr(self._bot, "database", None), current)

        return _guard

    async def _claim_learning(self, message_key: str) -> bool:
        """一条已落库消息的学习认领：关系与抽取共用**同一个**键。

        认领在 ``send`` 里只做一次，成功之后才分别跑关系记账和事实抽取——所以
        同一条消息重投时两边都不再发生，而不是"关系只算一次、抽取又跑一次"。
        认领失败/出错都按"不学"处理：宁可漏一次，也不重复写。
        """
        if not message_key:
            # 没有稳定键就没有可去重的东西。**拒学**（不是照常学）：一条重投就会
            # 重复记账/重复抽取，宁可不学。聊天本身不受影响。
            return False
        sandbox = getattr(self._bot, "sandbox", None)
        claim = getattr(getattr(sandbox, "store", None), "claim_once", None)
        if claim is None:
            # 没有认领器同样拒学：拿不到"只学一次"的保证，就不写。
            return False
        try:
            return bool(await claim(f"first_party_learned:{message_key}"))
        except Exception:  # noqa: BLE001 - 认领出错就不学
            self._log.warning("[FirstParty] learning claim unavailable")
            return False

    async def _learn(self, qq: str, person_id: str, text: str, message_key: str) -> None:
        """本机这句话 → 一条与 QQ 私聊同结构的交互事实（S5）。

        三条硬边界：

        * **只认已验证的唯一主人**：``_learning_owner`` 不成立就整段跳过，聊天照常
          但零学习（审计 G9039）。
        * **同一条已落库消息只学一次**：由调用方先 ``_claim_learning`` 一次，
          关系与抽取共用那一次认领。
        * **失败不打断对话**：只记固定事件与异常类型（不记原话、不记堆栈）。
        """
        owner = self._learning_owner()
        if not owner or str(owner.get("qq") or "") != str(qq):
            return  # 未验证 / 不唯一 / 不是这一位：零学习
        sandbox = getattr(self._bot, "sandbox", None)
        if sandbox is None:
            return
        recorder = getattr(sandbox, "record_first_party_interaction", None)
        if recorder is None:
            return
        try:
            await recorder(
                person_id=str(person_id),
                actor_id=str(qq),
                text=str(text or ""),
                message_key=str(message_key or ""),
            )
        except Exception as exc:  # noqa: BLE001 - bookkeeping never breaks the turn
            self._log.warning("[FirstParty] interaction record failed type=%s", type(exc).__name__)

    async def _extract_facts(
        self,
        qq: str,
        person_id: str,
        user_text: str,
        reply: str,
        turn_id: str,
        message_key: str,
    ) -> None:
        """他这句话里的事实 → 受控抽取 → 结构化记忆（与 QQ 同一条抽取器）。

        四件事只在这一处对齐，别处不许再拼一遍：

        * **受众键**：``private:<qq>`` —— 与 QQ 私聊**同一个受众**，于是 ``user:<qq>``
          这份记忆两条入口都读得到（``retrieve_for_scope`` 按 ``user:<id>`` 取）。
          这里的 session_id 只是受众键，**不写任何聊天表**：本机会话仍只落 ``local:``。
        * **归属由服务端写**：``origin=first_party`` + 主人/人物/消息键，读侧据此在
          换绑后拒读；模型只能给内容，不能指定"这条记忆属于谁"。
        * **落库前复验**：后台任务排队期间可能换绑，复验不过整批不写（G9050）。
        * **只喂他的话与她的回复**：识图/抽帧/链接正文是外部资料，不参与"他说了什么"。
        """
        owner = self._learning_owner()
        if not owner or str(owner.get("qq") or "") != str(qq):
            return
        extractor = getattr(self._bot, "extractor", None)
        schedule = getattr(extractor, "schedule", None) if extractor is not None else None
        if schedule is None:
            return  # 没装配抽取器：这一路只做关系与经历，不编"事实记忆"
        if not str(user_text or "").strip():
            return  # 只有表情/文件、没有一句话：没有可抽取的陈述
        try:
            await schedule(
                f"private:{qq}",
                str(qq),
                None,
                str(user_text),
                str(reply or ""),
                parent_trace_id=str(turn_id or ""),
                origin="first_party",
                provenance={
                    "origin": "first_party",
                    "owner_qq": str(qq),
                    "person_id": str(person_id),
                    "message_key": str(message_key or ""),
                },
                guard=self._extract_guard(str(qq), str(person_id)),
            )
        except Exception as exc:  # noqa: BLE001 - 记账失败不打断对话
            self._log.warning(
                "[FirstParty] memory extraction schedule failed type=%s", type(exc).__name__
            )

    async def _turn(
        self,
        qq: str,
        person_id: str,
        text: str,
        history: list[ChatMessage],
        *,
        media_context: str = "",
        sticker_candidates: list[dict[str, str]] | None = None,
    ) -> tuple[str, str, str, str]:
        """跑一轮角色对话；返回 ``(回复文本, turn_id, 沉默原因码, 表情包 id)``。

        原因码只在没有回复时非空，取值见模块顶部的 ``SILENT_*`` 常量；它来自
        ``ConversationRuntime.take_turn_failure``（只记结构性失败码，不记模型原文），
        界面据此说清"模型没被调用 / 答了但不合格 / 她自己选择不说"，不替她猜。

        历史替换成**本会话**的历史：人物档案、记忆、生活状态照旧来自沙盒，
        但「最近说了什么」只看这一页，不把 QQ 那边的对话搬进来。
        """
        sandbox = self._bot.sandbox
        if sandbox is None:
            return "", "", SILENT_NOT_ALLOWED, ""
        context_service = getattr(self._bot, "qq_context", None)
        shared = None
        scope = None
        if context_service is not None:
            from dataclasses import replace as _replace

            from app.continuity.scope import ContinuityScope

            scope = ContinuityScope(session_id=f"private:{qq}", user_id=str(qq))
            # ``include_continuity=False``：连续性快照装的是 QQ 那边的**原话碎片**
            # （``last_response_context`` = 上一条回复前 200 字，渲染成「你上一句刚
            # 说过」）。共用的是记忆与人物，不是上一句原文——本机首句只带档案与
            # 结构化记忆（Chief 2026-11-26 定）。
            shared = await context_service.snapshot(scope, text, include_continuity=False)
            # **无条件**换成本会话历史：``snapshot`` 是按 ``private:<qq>`` 读的，
            # 本地还没有历史时（第一句）它就是 QQ 私聊那 12 条 —— 留着等于把 QQ
            # 那边的私聊内容搬进第一方上下文（审计 2026-11-26 高危）。
            local_history = tuple(history)
            role_snapshot = shared.role_snapshot
            if role_snapshot is not None:
                # ``authorized_history_count`` 说的是「她看到几条历史」：换过历史
                # 就得一起按本地算，否则 prompt 追踪记的仍是 QQ 的条数。
                shared = _replace(
                    shared,
                    history=local_history,
                    role_snapshot=role_snapshot.with_observed(
                        life=role_snapshot.life, history_count=len(local_history)
                    ),
                )
            else:
                shared = _replace(shared, history=local_history)
        response = await sandbox.conversation_turn(
            message=text,
            actor_id=str(qq),
            source="desktop",  # 第一方入口（与桌面壳同源），不是 QQ 传输
            request_scope=scope,
            shared_context=shared,
            mode_ceiling="reply",
            # 识别结果随这一轮走：不写进他原话，也不进历史。
            media_context=media_context,
            # 她这一轮能回哪些表情包：**由服务端从库里给**，模型只能从中挑；
            # 校验在 ``ConversationRuntime._validate`` 里再做一遍（两头都不许凭空造）。
            sticker_candidates=sticker_candidates,
        )
        committed = sandbox.commit_conversation_response(response)
        reply = str(committed.text or "") if committed.mode != "silent" else ""
        silent_reason = ""
        if not reply:
            runtime = getattr(sandbox, "conversation", None)
            failure = ""
            if runtime is not None and hasattr(runtime, "take_turn_failure"):
                failure = runtime.take_turn_failure(str(committed.turn_id))
            silent_reason = classify_silence(
                source=str(getattr(committed, "source", "") or ""),
                reason=str(getattr(committed, "reason", "") or ""),
                failure=failure,
            )
        return (
            reply,
            str(committed.turn_id),
            silent_reason,
            str(getattr(committed, "sticker_id", "") or ""),
        )

    async def _model_history(self, session_id: str) -> list[ChatMessage]:
        rows = await self._rows(session_id, limit=LOCAL_HISTORY_LIMIT)
        messages: list[ChatMessage] = []
        for row in rows:
            if row.role == _ROLE_ASSISTANT:
                # 她那行也可能带表情标记（服务端校验过才拼上去的）：同样剥掉再喂模型，
                # 否则模型会把内部的 ``[[sticker:…]]`` 当成她自己说的话学下去。
                text = strip_markers(row.content)
                if text:
                    messages.append(ChatMessage.assistant(text))
            elif row.role == _ROLE_USER:
                # 行内标记是给界面认"这条是表情/文件"的，不是他说的字——
                # 剥掉再喂模型，纯标记的那一行直接跳过。
                text = strip_markers(row.content)
                if text:
                    messages.append(ChatMessage.user(text))
        return messages

    async def _rows(self, session_id: str, *, limit: int) -> list[LocalMessage]:
        rows = await self._bot.database.fetchall(
            "SELECT id, role, content, created_at FROM conversations"
            " WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, int(limit)),
        )
        out = [
            LocalMessage(
                id=int(row["id"]),
                role=str(row["role"]),
                content=str(row["content"]),
                created_at=int(row["created_at"] or 0),
            )
            for row in reversed(list(rows))
        ]
        return out

    async def _append(self, session_id: str, role: str, content: str) -> int:
        """存一行聊天记录，返回它的行 id（0 = 拿不到）。

        行 id 是"这条消息"的稳定标识：学习用它做幂等键，所以必须和写入落在
        同一个事务里（``run_in_transaction`` 里取 ``lastrowid``），不能写完之后
        另开一次查询猜"刚才那条是哪一行"。
        """

        def _write(conn: Any) -> int:
            cursor = conn.execute(
                "INSERT INTO conversations (session_id, role, content, created_at)"
                " VALUES (?, ?, ?, ?)",
                (session_id, role, content, int(time.time())),
            )
            return int(getattr(cursor, "lastrowid", 0) or 0)

        database = self._bot.database
        runner = getattr(database, "run_in_transaction", None)
        if runner is not None:
            return int(await runner(_write) or 0)
        await database.execute(
            "INSERT INTO conversations (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (session_id, role, content, int(time.time())),
        )
        return 0
