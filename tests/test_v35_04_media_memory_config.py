"""Regression for post-reply media config lookup; not a D30-C injection proof."""

from types import SimpleNamespace

import pytest

from plugins.chat.plugin import CharacterPlugin


@pytest.mark.parametrize(
    "media, expected",
    [
        (None, False),
        (SimpleNamespace(config=SimpleNamespace(remote_media_memory_trusted=True)), True),
    ],
)
async def test_remember_images_reads_bot_media_config_without_name_error(
    monkeypatch, media, expected
):
    from app.media import memory_bridge

    calls = []

    async def record(*args, **kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(memory_bridge, "record_image_memories", record)
    bot = SimpleNamespace(memory=object(), media=media)
    plugin = SimpleNamespace(bot=bot)
    turn = SimpleNamespace(
        meta={"image_vision": [(object(), object())]},
        text="",
        group_id="synthetic-group",
        user_id="synthetic-user",
    )
    await CharacterPlugin._remember_images(plugin, turn)
    assert len(calls) == 1
    assert calls[0]["trusted"] is expected
    assert calls[0]["audience_scope"] == "group:synthetic-group"
