"""V35-02 G12: every Values entry must reach ``S6`` in full.

The archive has 8 Values today; a hard cap (``traits[:5]``, then ``[:8]``) used to
drop the tail silently. This test fails the moment a cap returns or the archive
grows without the prompt growing with it.
"""

from __future__ import annotations

from pathlib import Path

from app.sandbox.bible import BibleCompiler
from app.sandbox.definition import CharacterDefinition
from app.sandbox.persona import build_persona_payload

BIBLE = Path(__file__).resolve().parent / "fixtures" / "public_character_bible.md"


def _payload():
    bible = BibleCompiler(BIBLE).compile()
    bible = bible.model_copy(
        update={
            "values": [*bible.values, *(f"测试立场 {i}：保留这个合成态度 {i}" for i in range(1, 6))]
        }
    )
    definition = CharacterDefinition.from_bible(bible)
    return bible, build_persona_payload(bible, definition, active_modes=["home"])


def test_every_value_reaches_s6_in_full() -> None:
    bible, payload = _payload()
    assert len(bible.values) >= 8, "the archive is expected to carry the 8 Values"
    section = payload["prompt_sections"]["S6"]
    missing = [value for value in bible.values if str(value).strip() not in section]
    assert missing == [], f"Values dropped from S6: {missing}"


def test_traits_keep_the_attitude_after_the_colon() -> None:
    bible, payload = _payload()
    traits = payload["personality"]["traits"]
    with_colon = [value for value in bible.values if "：" in str(value) or ":" in str(value)]
    assert with_colon, "the archive should carry stance lines with a colon"
    for value in with_colon:
        assert str(value).strip() in traits, f"truncated stance: {value}"


def test_no_value_count_cap_in_the_persona_traits() -> None:
    _bible, payload = _payload()
    assert len(payload["personality"]["traits"]) >= 8
