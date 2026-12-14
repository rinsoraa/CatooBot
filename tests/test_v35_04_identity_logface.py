"""OI-02（V35-04）：``identity_background`` 的**日志面**（随 D25 persona 面）。

问题陈述：M2 双面扫描在 ``identity_background`` 上是 ``410/0``——证据面反复讨论身份文本，
日志面一次都没出现。D25 原有两行只在“重建发生且确实丢了字段”时才打，**绝大多数启动
没有可对照的日志面**，于是“重建会不会把身份文本弄丢”只能靠声明。

本文件守三件事：

1. 每次启动都留一行 ``[Persona] identity_background source=… fields=… bible=…``；
2. 只写**来源与字段名**，绝不写值（身份文本是私人内容）——用可搜的标记串验证；
3. 这行能被 M2 的模式命中（``identity\\.background|身份背景|background``）。
"""

from __future__ import annotations

import re
from pathlib import Path

from app.character.persona import (
    IDENTITY_SOURCE_BIBLE,
    IDENTITY_SOURCE_STORED,
    CharacterIdentity,
    Persona,
    identity_fields_present,
    identity_log_line,
)

BIBLE_PATH = Path(__file__).resolve().parent / "fixtures" / "public_character_bible.md"

#: 与 M2 双面扫描器里的 ``identity_background`` 模式逐字一致
M2_PATTERN = r"identity\.background|身份背景|background"


def _persona(**identity: str) -> Persona:
    return Persona(identity=CharacterIdentity(**identity))


class TestIdentityFields:
    def test_only_non_empty_fields_and_prompt_order(self) -> None:
        persona = _persona(name="杏仁罐头", occupation="学生", background="")
        assert identity_fields_present(persona) == ["name", "occupation"]

    def test_all_fields_when_everything_is_set(self) -> None:
        persona = _persona(
            name="a",
            nickname="b",
            age="c",
            birthday="d",
            gender="e",
            occupation="f",
            location="g",
            background="h",
        )
        assert identity_fields_present(persona) == [
            "name",
            "nickname",
            "age",
            "birthday",
            "gender",
            "occupation",
            "location",
            "background",
        ]


class TestLineIsStructureOnly:
    def test_names_source_and_fields_not_values(self) -> None:
        marker = "这是一段绝不能出现在日志里的身份背景文本"
        persona = _persona(name="杏仁罐头", background=marker)
        line = identity_log_line(
            persona, source=IDENTITY_SOURCE_BIBLE, bible_version="bible-1dae9716f5a567e1"
        )
        assert "identity_background" in line
        assert "source=bible" in line
        assert "fields=name,background" in line
        assert "bible=bible-1dae9716f5a567e1" in line
        assert marker not in line, "身份正文绝不能进日志"
        assert "杏仁罐头" not in line, "字段值同样不能进日志"
        assert re.search(M2_PATTERN, line) is not None

    def test_stored_persona_source_is_distinguishable(self) -> None:
        persona = _persona(name="杏仁罐头")
        line = identity_log_line(persona, source=IDENTITY_SOURCE_STORED)
        assert "source=stored_persona" in line
        assert "bible=-" in line

    def test_empty_identity_is_explicit_not_blank(self) -> None:
        """没有身份字段时要写 ``-``：空白本身也是事实，不能与“没打这一行”混同。"""
        line = identity_log_line(_persona(), source=IDENTITY_SOURCE_STORED)
        assert "fields=-" in line


class TestBootEmitsTheLine:
    async def test_every_boot_logs_identity_source(self, tmp_path, caplog) -> None:
        from app.config.settings import AppConfig
        from app.core.bot import Bot
        from tests.conftest import FakeAdapter

        config = AppConfig(
            bot={"name": "IdentityProbe", "debug": False},
            database={"url": f"sqlite:///{tmp_path / 'data' / 'identity.db'}"},
            logging={"log_dir": str(tmp_path / "logs")},
            behavior={"reply": {"enabled": False}},
            media={"sticker_dir": str(tmp_path / "st"), "media_dir": str(tmp_path / "md")},
            sandbox={"enabled": True, "bible_path": str(BIBLE_PATH)},
        )
        bot = Bot(config, FakeAdapter())
        try:
            await bot.database.connect()
            import logging as _logging

            with caplog.at_level(_logging.INFO):
                await bot._boot_sandbox()  # noqa: SLF001
        finally:
            await bot.database.close()

        lines = [r.getMessage() for r in caplog.records if "identity_background" in r.getMessage()]
        assert lines, "启动必须留一行身份来源与字段名"
        line = lines[-1]
        assert re.search(M2_PATTERN, line) is not None
        assert "source=" in line and "fields=" in line and "bible=" in line
        # 首启会从 bible 重建 persona
        assert "source=bible" in line, line
