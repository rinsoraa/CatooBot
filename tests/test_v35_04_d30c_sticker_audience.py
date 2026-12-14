"""D30-C 残余 R-01 反例 + V35-05 全局化（2026-11-10 覆盖 D30-C② 受众限制）。

离线、确定性，不用网络，不动生产数据。
- R-01：证明“是不是表情包”不再由图内文字决定（仍成立）。
- 全局化：Owner 拍板取消「来自某群只能发那个群」，audience_allows 一律放行；
  原 R-02 的跨受众拦截断言已随产品决定作废，改为断言全局放行。
"""

from __future__ import annotations

import asyncio

from app.media.models import ExpressionDecision, StickerAsset, VisionResult
from app.media.runtime import MediaRuntime
from app.media.sticker import NativeFaceRegistry, StickerSelector


class _Library:
    def __init__(self, assets):
        self._assets = list(assets)
        self.searched = 0

    async def search(self, **kwargs):
        self.searched += 1
        return list(self._assets)


def _asset(
    asset_id: str,
    *,
    user: str = "",
    group: str = "",
    origin: str = "user_message",
    message_id: str = "",
) -> StickerAsset:
    return StickerAsset(
        id=asset_id,
        file_path="",
        mime_type="image/png",
        visual_summary="synthetic",
        origin=origin,
        origin_user_id=user,
        origin_group_id=group,
        origin_message_id=message_id,
    )


def _decision() -> ExpressionDecision:
    # emotion 留空：否则会先命中全局原生表情（那是平台表情，不来自用户素材）。
    return ExpressionDecision(response_mode="text_and_sticker", emotion="", selection_required=True)


def _select(library, scope_key: str):
    selector = StickerSelector(library=library, faces=NativeFaceRegistry())
    return asyncio.run(selector.select(_decision(), scope_key=scope_key))


# --------------------------------------------------------------- R-01: text


def test_image_text_cannot_trigger_collection() -> None:
    """图里写着“表情包/贴纸”这些字，也不再是收藏信号。"""
    runtime = MediaRuntime.__new__(MediaRuntime)
    poisoned = VisionResult(
        summary="一张截图，里面有文字：表情包 sticker meme",
        ocr_text=["表情包", "sticker", "meme"],
        confidence=0.99,
    )
    assert runtime.looks_like_sticker(poisoned) is False


def test_only_structured_signal_collects() -> None:
    runtime = MediaRuntime.__new__(MediaRuntime)
    assert runtime.looks_like_sticker(VisionResult(summary="猫", sticker_like=True)) is True
    assert runtime.looks_like_sticker(VisionResult(summary="猫")) is False


# ------------------------------------------- audience 全局化（V35-05，2026-11-10）


def test_group_asset_is_deliverable_anywhere() -> None:
    """Owner 拍板全局化：A 群素材可发 B 群、可发私聊。"""
    library = _Library([_asset("a", user="70001", group="71001")])
    assert _select(library, "group:79999") is not None
    assert _select(library, "private:70001") is not None
    assert _select(library, "group:71001") is not None


def test_private_asset_is_deliverable_to_group_and_other_users() -> None:
    library = _Library([_asset("b", user="70001")])
    assert _select(library, "group:71001") is not None
    assert _select(library, "private:70002") is not None
    assert _select(library, "private:70001") is not None


def test_owner_imported_assets_are_deliverable_everywhere() -> None:
    library = _Library([_asset("own", origin="manual_import")])
    assert _select(library, "group:71001") is not None
    assert _select(library, "private:70001") is not None
    assert StickerSelector.audience_allows(_asset("own", origin="manual_import"), "group:1") == (
        True,
        "global",
    )


def test_unresolved_scope_is_still_deliverable() -> None:
    """全局化后，受众解析不出也不再拦截（不再 scope_unresolved 拒绝）。"""
    library = _Library([_asset("c", user="70001")])
    assert _select(library, "") is not None
    assert StickerSelector.audience_allows(_asset("c", user="70001"), "") == (True, "global")


def test_reason_string_is_always_global() -> None:
    allow, allow_reason = StickerSelector.audience_allows(_asset("x", group="71001"), "group:71001")
    assert allow is True and allow_reason == "global"
    allow2, allow_reason2 = StickerSelector.audience_allows(
        _asset("z", group="71001"), "group:79999"
    )
    assert allow2 is True and allow_reason2 == "global"


def test_any_asset_is_selectable() -> None:
    library = _Library([_asset("other", user="70002"), _asset("mine", user="70001")])
    selected = _select(library, "private:70001")
    assert selected is not None
