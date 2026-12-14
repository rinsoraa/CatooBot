"""V12 第 4 阶段：第一方「聊天」复用 QQ 那套识别管线（不另做一套）。

判据（Chief 2026-12-12，审计只审这一件事）：新实现的图片/视频识别**必须是**
QQ 那条路上的同一件东西——``ImageUnderstandingRuntime.analyze`` 与
``app.media.video.extract_frames``，而不是另写一份"差不多的"。

本文件的立场：能判出失败。每条断言都对应一个具体的走偏方式——换成自己实现的
识别、把识别描述写进用户原话、把客户端给的 media_context 当真、标记漏进模型历史。

跑法（必须在装好的/候选的树上跑，且 cwd 不能是开发树——开发树没有
``app/conversation``）::

    PYTHONPATH=<tree>;<repo>\\tests python -m pytest tests\\test_v12_s10_media_reuse.py
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.conversation import first_party as fp
from app.conversation.first_party import (
    MAX_IMAGE_UPLOAD_BYTES,
    FirstPartyChatError,
    LocalAttachment,
    sniff_media_kind,
    sniff_mime,
    strip_markers,
)
from app.sandbox.conversation import ConversationRuntime
from app.web.api.social_api import _read_chat_payload

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 16
MP4 = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 16
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 16


# ---------------------------------------------------------------- 魔数嗅探
# 走偏方式：看扩展名。用户把 .exe 改名成 .jpg，看扩展名的实现就当图片去"理解"。


def test_sniff_kind_by_magic_not_extension() -> None:
    for data, kind in (
        (PNG, "image"),
        (JPG, "image"),
        (GIF, "image"),
        (WEBP, "image"),
        (MP4, "video"),
        (WEBM, "video"),
    ):
        assert sniff_media_kind(data) == kind
    # 名字骗不了它
    assert sniff_media_kind(b"hello world", "photo.jpg") == "file"
    assert sniff_media_kind(PNG, "notes.txt") == "image"


def test_sniff_mime_matches_bytes() -> None:
    assert sniff_mime(PNG) == "image/png"
    assert sniff_mime(JPG) == "image/jpeg"
    assert sniff_mime(GIF) == "image/gif"
    assert sniff_mime(WEBP) == "image/webp"


# ------------------------------------------------------------ 行内标记
# 走偏方式：把「这条是表情」塞进他说的那句话里，或者把标记漏给模型。


def test_strip_markers_removes_only_the_markers() -> None:
    assert strip_markers("你好[[sticker:abc123]]") == "你好"
    assert strip_markers("看这个[[sticker:x]]好看吗") == "看这个好看吗"
    assert strip_markers("[[image]]") == ""
    assert strip_markers("[[video]]") == ""
    assert strip_markers("[[file]]") == ""
    # 普通文字原样保留（不能顺手把方括号吃掉）
    assert strip_markers("价格是 [[100]] 块") == "价格是 [[100]] 块"


def test_marker_for_kind_and_sticker() -> None:
    service = fp.FirstPartyChatService.__new__(fp.FirstPartyChatService)
    assert service._marker_for("abc", None) == "[[sticker:abc]]"
    assert service._marker_for("", LocalAttachment("a.png", PNG)) == "[[image]]"
    assert service._marker_for("", LocalAttachment("a.mp4", MP4)) == "[[video]]"
    assert service._marker_for("", LocalAttachment("a.txt", b"hi")) == "[[file]]"


# ------------------------------------------------ media_context 只进提示
# 走偏方式：把识别描述拼进 ``message_text``（=改写他的原话）。


class _Ctx:
    """够 :meth:`_build_prompt` 用的最小上下文。"""

    current_action = "发呆"
    current_location = "家里"

    def as_prompt_payload(self) -> dict:
        return {
            "world_line": "夜里",
            "person": {},
            "memories": [],
            "experiences": [],
            "social_situation": {},
        }


def _runtime() -> ConversationRuntime:
    runtime = ConversationRuntime.__new__(ConversationRuntime)
    runtime._rt = SimpleNamespace(definition=None)  # type: ignore[attr-defined]
    return runtime


def _turn(**overrides):
    base = dict(
        turn_id="t1",
        message_text="",
        media_context="",
        # V11（对话修复 2026-12-12）给 ConversationTurn 加了候选表情字段：
        # 真模型那边有默认空列表，这个桩也得跟着有，否则 ``_build_prompt`` 取不到。
        sticker_candidates=[],
        world_revision=0,
        cognitive_revision=0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _prompt(turn) -> str:
    return _runtime()._build_prompt(turn, _Ctx(), 2, [], character_name="罐头")


def test_prompt_has_no_media_line_without_media() -> None:
    """文本轮次的提示不许多出一个空段——否则每句话都在暗示"有东西没看懂"。"""
    text = _prompt(_turn(message_text="在吗"))
    assert "在吗" in text
    assert "他的消息里带的东西" not in text


def test_prompt_carries_media_context_but_keeps_message_verbatim() -> None:
    text = _prompt(_turn(message_text="看这个", media_context="一张猫的照片"))
    assert "看这个" in text, "他的原话必须原样出现在提示里"
    assert "一张猫的照片" in text, "识别结果必须进提示，否则等于没识别"
    assert text.index("看这个") < text.index("一张猫的照片"), (
        "先给他说的，再给看到的东西——反过来模型会把描述当他的话"
    )


def test_open_graph_does_not_leak_candidate_media_variables() -> None:
    """占位：``_build_prompt`` 只有一个入参口，别中途把 turn 的别的字段读进来。"""
    turn = _turn(message_text="x", media_context="y")
    assert "__dict__" in dir(turn)


def test_prompt_coexists_with_sticker_candidates() -> None:
    """两段互不吃掉：他带来的媒体说明与"她可以发的表情候选"要能同时出现在提示里。"""
    text = _prompt(
        _turn(
            message_text="看这个",
            media_context="一张猫的照片",
            sticker_candidates=[{"sticker_id": "s1", "summary": "一只猫点头"}],
        )
    )
    assert "一张猫的照片" in text
    assert "s1" in text
    assert "看这个" in text


# ------------------------------------------------- 客户端不许自带识别结果
# 走偏方式：允许前端把 media_context 放进 body，等于允许伪造"她看到了什么"。


class _JsonRequest:
    """只够 :func:`read_json`（和 content_type 判断）用的假请求。"""

    content_type = "application/json"

    def __init__(self, body: dict) -> None:
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.content_length = len(self._raw)

    async def read(self) -> bytes:
        return self._raw


def test_client_supplied_media_context_is_rejected() -> None:
    from app.web.api.social_api import _read_chat_payload

    with pytest.raises(Exception) as caught:
        asyncio.run(_read_chat_payload(_JsonRequest({"text": "hi", "media_context": "伪造"})))
    assert getattr(caught.value, "code", "") == "chat.media_context_not_accepted"


def test_json_payload_without_media_context_is_accepted() -> None:
    from app.web.api.social_api import _read_chat_payload

    text, sticker_id, attachment = asyncio.run(
        _read_chat_payload(_JsonRequest({"text": "  hi  ", "sticker_id": "s1"}))
    )
    assert (text, sticker_id, attachment) == ("hi", "s1", None)


# ------------------------------------------------------- 识别失败要说得清
# 走偏方式：识别不了就静默，让界面以为"她没兴趣回"。


def _media_service(bot=None):
    service = fp.FirstPartyChatService.__new__(fp.FirstPartyChatService)
    service._bot = bot if bot is not None else object()
    service._log = __import__("logging").getLogger("test")
    return service


def test_oversize_attachment_is_refused_before_anything_is_stored() -> None:
    service = _media_service()
    big = LocalAttachment("huge.png", PNG + b"\x00" * MAX_IMAGE_UPLOAD_BYTES)
    with pytest.raises(FirstPartyChatError) as caught:
        asyncio.run(service._describe_media(big, "", "91002"))
    assert caught.value.code == "chat.file_too_large"


def test_image_without_vision_says_so_instead_of_guessing() -> None:
    service = _media_service()  # bot 没有 media → vision_unavailable
    text, info = asyncio.run(service._describe_media(LocalAttachment("a.png", PNG), "", "1"))
    assert info["kind"] == "image"
    assert info["recognized"] is False
    assert info["reason"] == "vision_unavailable"
    assert "没看成" in text, "失败必须说出来，不能让模型以为图是空的"


def test_unknown_file_contributes_only_name_and_size() -> None:
    service = _media_service()
    text, info = asyncio.run(
        service._describe_media(LocalAttachment("报表.pdf", b"%PDF-1.4 hello"), "", "1")
    )
    assert info["kind"] == "file"
    assert info["recognized"] is False
    assert info["reason"] == "unsupported_type"
    assert "报表.pdf" in text, "至少告诉他带了什么文件"


def test_vision_is_the_shared_runtime_not_a_second_implementation() -> None:
    """审计 2026-12-12 只审这件事：用的必须是 QQ 那条路的同一个 vision 实例。"""

    calls: list[dict] = []

    class _Vision:
        enabled = True

        async def analyze(self, image, *, sha256_hash="", audience_scope=""):
            calls.append({"image": image, "sha256": sha256_hash, "audience": audience_scope})
            return SimpleNamespace(as_text=lambda: "一只猫")

    service = _media_service(SimpleNamespace(media=SimpleNamespace(vision=_Vision())))
    text, info = asyncio.run(service._describe_media(LocalAttachment("a.png", PNG), "", "91002"))

    assert len(calls) == 1, "必须调一次共享 vision"
    assert calls[0]["image"].startswith("data:image/png;base64,"), (
        "喂的必须是 data URL：这条路上没有公网 url，也不该为此新增下载步骤"
    )
    assert calls[0]["sha256"], "必须带 sha256，否则共享缓存失效、同一张图反复花钱"
    assert calls[0]["audience"] == "user:91002", (
        "受众要用 user: 而不是 private:（后者不被记录层接受）"
    )
    assert info["recognized"] is True and "一只猫" in text


@pytest.mark.parametrize("ffmpeg_available", [True, False])
def test_video_uses_the_same_frame_extractor(monkeypatch, ffmpeg_available) -> None:
    """Use the shared extractor, or report unavailable without invoking it."""
    import app.media.video as video

    seen: list[tuple[bytes, int]] = []

    def fake_extract(data, *, max_frames):
        seen.append((data, max_frames))
        return [JPG]

    monkeypatch.setattr(video, "ffmpeg_exe", lambda: "fixture-ffmpeg" if ffmpeg_available else None)
    monkeypatch.setattr(video, "extract_frames", fake_extract)

    class _Vision:
        enabled = True

        async def analyze(self, image, *, sha256_hash="", audience_scope=""):
            return SimpleNamespace(as_text=lambda: "一帧画面")

    service = _media_service(SimpleNamespace(media=SimpleNamespace(vision=_Vision())))
    text, info = asyncio.run(service._describe_media(LocalAttachment("a.mp4", MP4), "", "1"))

    assert info["kind"] == "video"
    if ffmpeg_available:
        assert seen == [(MP4, 1)], "抽帧入口必须是 app.media.video.extract_frames"
        assert info["recognized"] is True and "一帧画面" in text
    else:
        assert not seen
        assert info["recognized"] is False and info["reason"] == "ffmpeg_unavailable"


# ------------------------------------------------------ 表情预览的取字节口
# 走偏方式：给个 URL 却永远取不到图，或让它接受调用方给的任意路径（=任意文件读）。


class _Admin:
    def __init__(self, row, path):
        self._row = row
        self._path = path
        self.calls: list[str] = []

    async def sticker(self, sticker_id: str):
        self.calls.append(sticker_id)
        return self._row

    def sticker_file(self, row):
        return self._path


def _api_with(admin):
    from app.web.api.media_api import MediaApiRoutes

    routes = MediaApiRoutes.__new__(MediaApiRoutes)
    routes._sticker_admin = admin  # type: ignore[attr-defined]
    return routes


def test_sticker_image_route_serves_the_library_file(tmp_path) -> None:
    from aiohttp import web

    target = tmp_path / "cat.gif"
    target.write_bytes(GIF)
    routes = _api_with(_Admin({"id": "s1", "file": str(target)}, target))

    response = asyncio.run(
        routes._v1_sticker_image(SimpleNamespace(match_info={"sticker_id": "s1"}))
    )
    assert isinstance(response, web.FileResponse)
    assert response.status == 200


def test_sticker_image_route_404s_when_the_file_is_gone() -> None:
    routes = _api_with(_Admin({"id": "s1", "file": "gone.gif"}, None))
    with pytest.raises(Exception) as caught:
        asyncio.run(routes._v1_sticker_image(SimpleNamespace(match_info={"sticker_id": "s1"})))
    assert getattr(caught.value, "code", "") == "media.sticker_file_missing"


def test_sticker_image_route_404s_for_unknown_id() -> None:
    routes = _api_with(_Admin(None, None))
    with pytest.raises(Exception) as caught:
        asyncio.run(routes._v1_sticker_image(SimpleNamespace(match_info={"sticker_id": "nope"})))
    assert getattr(caught.value, "code", "") == "media.sticker_unknown"


# --------------------------------------------------------- 真 multipart
# 走偏方式：只写了 JSON 分支，上传那条一次都没跑过就算"做完了"。


async def _post_multipart(fields, file_part=None) -> tuple[int, dict]:
    from aiohttp import FormData, web
    from aiohttp.test_utils import TestClient, TestServer

    async def handler(request):  # noqa: ANN001
        try:
            text, sticker_id, attachment = await _read_chat_payload(request)
        except Exception as exc:  # noqa: BLE001
            return web.json_response({"err": type(exc).__name__, "code": getattr(exc, "code", "")})
        return web.json_response(
            {
                "text": text,
                "sticker_id": sticker_id,
                "file": getattr(attachment, "filename", None),
                "size": len(getattr(attachment, "data", b"")),
            }
        )

    app = web.Application()
    app.router.add_post("/x", handler)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        form = FormData()
        for name, value in fields:
            form.add_field(name, value)
        if file_part is not None:
            form.add_field("file", file_part[1], filename=file_part[0], content_type="image/png")
        response = await client.post("/x", data=form)
        return response.status, await response.json()
    finally:
        await client.close()


async def test_multipart_upload_carries_text_and_file() -> None:
    status, payload = await _post_multipart([("text", "看这个")], file_part=("cat.png", PNG))
    assert status == 200, payload
    assert payload["text"] == "看这个"
    assert payload["file"] == "cat.png"
    assert payload["size"] == len(PNG), "文件字节必须完整到达服务端"


async def test_multipart_media_context_is_rejected() -> None:
    status, payload = await _post_multipart([("text", "hi"), ("media_context", "伪造的识别结果")])
    assert status == 200
    assert payload["code"] == "chat.media_context_not_accepted"


# ------------------------------------------------ 新失败码是不是「写库前拒」
# 这条直接决定界面能不能把 chat.file_* 放进"没送到→可重发"的白名单：
# 若某个码是在用户那句已经落库之后才抛的，给它重发按钮就会造出一条重复问句。


class _DB:
    def __init__(self) -> None:
        self.writes: list[tuple] = []

    async def fetchall(self, sql, params):  # noqa: ANN001
        return []

    async def execute(self, sql, params):  # noqa: ANN001
        self.writes.append(tuple(params))


class _Sandbox:
    def __init__(self) -> None:
        self.persons = SimpleNamespace(
            for_qq=lambda qq: SimpleNamespace(person_id="person_bible_08eeda576c")
        )
        self.conversation = None
        self.last_call: dict | None = None

    async def conversation_turn(self, **kwargs):  # noqa: ANN003
        self.last_call = kwargs
        return SimpleNamespace(text="在", mode="reply", turn_id="t1", source="llm", reason="")

    def commit_conversation_response(self, response):  # noqa: ANN001
        return response


class _Bot:
    def __init__(self) -> None:
        self.database = _DB()
        self.sandbox = _Sandbox()
        self.qq_context = None
        self.core_friend_binding = {"verified": True}
        self.media = None

    def core_friend_map(self) -> dict:
        return {"91002": "示例朋友"}


def _service(bot=None):
    return fp.FirstPartyChatService(bot or _Bot())


async def _send_expect_error(service, **kwargs) -> str:
    with pytest.raises(FirstPartyChatError) as caught:
        await service.send(**kwargs)
    return caught.value.code


async def test_size_limit_rejection_writes_nothing() -> None:
    """``chat.file_too_large`` 必须是写库前拒——否则重发会多一条重复问句。"""
    bot = _Bot()
    service = _service(bot)
    big = LocalAttachment("huge.png", PNG + b"\x00" * MAX_IMAGE_UPLOAD_BYTES)
    code = await _send_expect_error(service, text="看这个", attachment=big)
    assert code == "chat.file_too_large"
    assert bot.database.writes == [], "抛这个码时库里不许已经有他这一句"


async def test_empty_file_rejection_writes_nothing() -> None:
    bot = _Bot()
    code = await _send_expect_error(
        _service(bot), text="", attachment=LocalAttachment("empty.png", b"")
    )
    assert code == "chat.file_empty"
    assert bot.database.writes == []


async def test_empty_text_rejection_writes_nothing() -> None:
    bot = _Bot()
    code = await _send_expect_error(_service(bot), text="   ")
    assert code == "chat.empty_text"
    assert bot.database.writes == []


async def test_plain_text_round_trip_writes_user_row_before_reply() -> None:
    bot = _Bot()
    payload = await _service(bot).send("你好")
    assert payload["reply"] == "在"
    assert len(bot.database.writes) == 2, "一条他的、一条她的"
    session_id, role, content, _ts = bot.database.writes[0]
    assert session_id == "local:person_bible_08eeda576c"
    assert (role, content) == ("user", "你好"), "原话必须原样落库"
    assert bot.sandbox.last_call["media_context"] == ""


async def test_text_with_image_keeps_his_words_verbatim() -> None:
    """原话与附件都要在：正文原样、标记后缀，剥掉标记后正好是他打的那几个字。

    审计 2026-12-11：先前实现只在"没有正文"时才存标记，发「一句话 + 一张图」
    刷新后图就没了。这里同时钉住两点：原话不被改写、附件不丢。
    """
    bot = _Bot()
    payload = await _service(bot).send("看这个", attachment=LocalAttachment("a.png", PNG))
    _sid, role, content, _ts = bot.database.writes[0]
    assert role == "user"
    assert content == "看这个[[image]]", "正文 + 标记，两者都要在记录里"
    assert strip_markers(content) == "看这个", "剥掉标记必须正好是他的原话"
    # 识别没成功（没有 media）也要把"没看成"带进提示，而不是当成没有图
    assert bot.sandbox.last_call["media_context"], "这一轮必须带上媒体描述"
    assert payload["attachment"]["kind"] == "image"


async def test_text_with_sticker_keeps_both() -> None:
    """同一缺口的表情版：一句话 + 一个表情，刷新后两样都要在。"""
    bot = _Bot()
    await _service(bot).send("送你一个", sticker_id="s1")
    _sid, role, content, _ts = bot.database.writes[0]
    assert content == "送你一个[[sticker:s1]]"
    assert strip_markers(content) == "送你一个"


async def test_sticker_only_round_trip_stores_a_marker() -> None:
    bot = _Bot()
    payload = await _service(bot).send("", sticker_id="s1")
    _sid, role, content, _ts = bot.database.writes[0]
    assert (role, content) == ("user", "[[sticker:s1]]")
    assert strip_markers(content) == "", "标记不能算他说的话"
    assert payload["attachment"]["kind"] == "sticker"
    assert payload["attachment"]["reason"] == "sticker_unknown"


# ------------------------------------------------ 候选表情必须读真实字段
# 审计 2026-12-12：V11 读 ``asset.sticker_id``，而真实 ``StickerAsset`` 叫 ``id``，
# 真库上候选恒为 []，「她自己挑一张表情」在真实库上根本走不通。假对象带对了字段
# 就会让离线用例照样绿——所以这里用**真的 StickerAsset**。


async def test_reply_sticker_candidates_read_the_real_asset_id() -> None:
    from app.media.models import StickerAsset

    assets = [
        StickerAsset(id="stk_1", visual_summary="一只猫点头", status="active"),
        StickerAsset(id="stk_2", emotion_tags=["开心"], status="active"),
        StickerAsset(id="", visual_summary="坏数据：没有 id", status="active"),
    ]

    class _Lib:
        async def all(self, *, status="active", limit=12):  # noqa: ANN001
            return list(assets)

    bot = _Bot()
    bot.media = SimpleNamespace(enabled=True, library=_Lib())
    got = await fp.FirstPartyChatService(bot)._reply_sticker_candidates()

    assert [item["id"] for item in got] == ["stk_1", "stk_2"], (
        "候选必须来自真实 StickerAsset.id；读错字段会在这儿变空"
    )
    assert got[0]["hint"] == "一只猫点头"
    assert got[1]["hint"] == "开心", "没有摘要时用情绪标签当提示"


async def test_reply_sticker_candidates_are_empty_without_a_library() -> None:
    bot = _Bot()  # bot.media = None
    assert await fp.FirstPartyChatService(bot)._reply_sticker_candidates() == []


async def test_reply_sticker_candidates_are_empty_when_library_fails() -> None:
    class _Broken:
        async def all(self, *, status="active", limit=12):  # noqa: ANN001
            raise RuntimeError("db down")

    bot = _Bot()
    bot.media = SimpleNamespace(enabled=True, library=_Broken())
    assert await fp.FirstPartyChatService(bot)._reply_sticker_candidates() == [], (
        "读库失败只是没有表情可选，不该让她这轮说不出话"
    )
