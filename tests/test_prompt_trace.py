"""V35-02 prompt trace: the request record carries structure, never text.

The frozen interface is ``record_prompt_trace(scope, sections, items, modes, ...)``
— the prompt assembly chain passes segment texts and atomic item ids, and the
record that comes back may be logged and archived: lengths, hashes, ids, counts.
These tests pin that contract, including Life's provenance rule (a prose
fallback must be visible) and N2 (message hashes instead of bodies).
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

from app.sandbox.bible import BibleCompiler
from app.sandbox.prompt_trace import (
    atomic_entries,
    audit_records,
    record_prompt_trace,
    render,
    scope_hash,
    summarize,
)
from tests.conftest import BIBLE_PATH

MARKER = "SECRET-MARKER-正文不得出现"


def _messages() -> list:
    from app.ai.models import ChatMessage

    return [
        ChatMessage.system("系统段：" + MARKER),
        ChatMessage.user("历史一条"),
        ChatMessage.user("当前问题：" + MARKER),
    ]


def _record(**overrides) -> dict:
    kwargs = dict(
        sections={"S3": "身份段", "S7b": "样例段", "U1": "认知段" + MARKER},
        items=["rule:romance_avoidance", "value:0"],
        modes=["home", "deep_night"],
        examples=["example:深夜:0"],
        provenance={"value:0": "prose", "rule:romance_avoidance": "structured"},
        counts={"memory_count": 2, "history_count": 3},
        messages=_messages(),
        purpose="conversation_response",
        model="deepseek-v4.1-flash",
    )
    kwargs.update(overrides)
    return record_prompt_trace(SimpleNamespace(user_id="2017426379", group_id=""), **kwargs)


class TestRecordShape:
    def test_the_required_fields_are_present(self) -> None:
        record = _record()
        for key in (
            "scope_hash",
            "sections",
            "system_len",
            "chars",
            "modes_used",
            "items",
            "examples",
            "message_sha256",
            "request_sha256",
            "sha256",
            "memory_count",
            "history_count",
        ):
            assert key in record, key

    def test_sections_carry_length_and_hash(self) -> None:
        record = _record()
        by_name = {section["name"]: section for section in record["sections"]}
        assert by_name["S3"]["len"] == len("身份段")
        assert by_name["S3"]["sha256"] == hashlib.sha256("身份段".encode()).hexdigest()
        assert by_name["U1"]["len"] == len("认知段" + MARKER)
        assert record["chars"] == sum(section["len"] for section in record["sections"])

    def test_system_len_comes_from_the_system_section(self) -> None:
        record = _record(sections={"system": "系统内容", "U1": "问题"})
        assert record["system_len"] == len("系统内容")

    def test_counts_and_modes_are_kept_verbatim(self) -> None:
        record = _record()
        assert record["memory_count"] == 2 and record["history_count"] == 3
        assert record["modes_used"] == ["home", "deep_night"]
        assert record["examples"] == {"count": 1, "ids": ["example:深夜:0"]}


class TestNothingLeaks:
    def test_no_segment_text_appears_in_the_record(self) -> None:
        dumped = json.dumps(_record(), ensure_ascii=False)
        assert MARKER not in dumped
        assert "身份段" not in dumped
        assert "样例段" not in dumped

    def test_the_rendered_log_line_is_structure_only(self) -> None:
        line = render(_record())
        assert MARKER not in line
        parsed = json.loads(line)
        assert parsed["purpose"] == "conversation_response"
        assert parsed["chars"] == _record()["chars"]
        assert set(parsed) >= {"sections", "items", "item_ids", "modes", "examples"}


class TestMessageHashes:
    def test_each_message_is_hashed_and_the_request_hash_is_derived(self) -> None:
        messages = _messages()
        record = _record(messages=messages)
        assert (
            record["message_sha256"][0] == hashlib.sha256(messages[0].content.encode()).hexdigest()
        )
        assert len(record["message_sha256"]) == 3
        assert (
            record["request_sha256"]
            == record_prompt_trace(
                SimpleNamespace(user_id="2017426379", group_id=""),
                {"S3": "身份段", "S7b": "样例段", "U1": "认知段" + MARKER},
                ["rule:romance_avoidance", "value:0"],
                ["home", "deep_night"],
                examples=["example:深夜:0"],
                provenance={"value:0": "prose", "rule:romance_avoidance": "structured"},
                counts={"memory_count": 2, "history_count": 3},
                messages=messages,
                purpose="conversation_response",
                model="deepseek-v4.1-flash",
            )["request_sha256"]
        )

    def test_the_request_hash_changes_with_the_body(self) -> None:
        from app.ai.models import ChatMessage

        first = _record(messages=[ChatMessage.user("一")])
        second = _record(messages=[ChatMessage.user("二")])
        assert first["request_sha256"] != second["request_sha256"]

    def test_no_message_body_is_stored(self) -> None:
        record = _record()
        assert all(len(digest) == 64 for digest in record["message_sha256"])


class TestProvenance:
    def test_prose_fallbacks_are_visible(self) -> None:
        record = _record()
        assert record["items"]["prose_items"] == ["value:0"]

    def test_covered_by_is_treated_as_a_downgrade(self) -> None:
        record = _record(provenance={"rule:x": "covered_by:fact:0"})
        assert record["items"]["prose_items"] == ["rule:x"]

    def test_section_markers_never_mix_with_item_ids(self) -> None:
        """The assembly's per-section map is not an item map (two namespaces)."""
        record = _record(
            section_provenance={"S4": "structured", "S9": "covered_by:S4,S6,S7"},
            provenance={"rule:x": "covered_by:S6"},
        )
        assert record["provenance_sections"] == {
            "S4": "structured",
            "S9": "covered_by:S4,S6,S7",
        }
        assert record["items"]["prose_items"] == ["rule:x"]
        assert "S9" not in json.dumps(record["items"], ensure_ascii=False)

    def test_structured_items_are_not_flagged(self) -> None:
        record = _record(provenance={"rule:y": "structured"})
        assert record["items"]["prose_items"] == []


class TestSectionItems:
    """Segment → item ids (one-to-many): every entry can name its segment."""

    def test_each_section_carries_the_items_that_produced_it(self) -> None:
        record = _record(section_items={"S3": ["M2", "M3"], "S7b": ["E:宅家模式#1"], "U1": []})
        by_name = {section["name"]: section for section in record["sections"]}
        assert by_name["S3"]["items"] == ["M2", "M3"]
        assert by_name["S7b"]["items"] == ["E:宅家模式#1"]
        assert by_name["U1"]["items"] == []

    def test_the_item_union_covers_flat_and_per_section_inputs(self) -> None:
        record = _record(items=["B1"], section_items={"S3": ["M2"], "S7b": ["M2", "V5"]})
        assert record["items"]["ids"] == ["B1", "M2", "V5"]
        assert record["items"]["count"] == 3

    def test_an_unknown_section_is_reported_not_dropped(self) -> None:
        record = _record(section_items={"S3": ["M2"], "NOPE": ["X1"]})
        assert record["items"]["unassigned_sections"] == ["NOPE"]
        assert "X1" in record["items"]["ids"]

    def test_the_log_line_shows_how_many_items_each_section_carries(self) -> None:
        record = _record(section_items={"S3": ["M2", "M3"], "S7b": ["E:1"], "U1": []})
        sections = json.loads(render(record))["sections"]
        counts = {row[0]: row[3] for row in sections}
        assert counts["S3"] == 2 and counts["S7b"] == 1 and counts["U1"] == 0
        assert MARKER not in render(record)


class TestScopeHash:
    def test_the_same_audience_hashes_the_same(self) -> None:
        assert scope_hash(SimpleNamespace(user_id="42", group_id="")) == scope_hash(
            SimpleNamespace(user_id="42", group_id="")
        )

    def test_another_audience_hashes_differently(self) -> None:
        assert scope_hash(SimpleNamespace(user_id="42", group_id="")) != scope_hash(
            SimpleNamespace(user_id="43", group_id="")
        )

    def test_the_raw_id_is_not_recoverable_from_the_field(self) -> None:
        plain = hashlib.sha256(b"42").hexdigest()
        assert scope_hash(SimpleNamespace(user_id="42", group_id="")) != plain


class TestBibleEntriesAndCoverage:
    def test_entries_have_stable_ids_and_no_personal_names(self) -> None:
        bible = BibleCompiler(BIBLE_PATH).compile()
        entries = atomic_entries(bible)
        assert entries, "the fixture bible must carry atomic items"
        ids = [entry.id for entry in entries]
        assert len(ids) == len(set(ids))
        assert "persona_prose" in ids
        relationship = [entry for entry in entries if entry.kind == "relationship"]
        for entry in relationship:
            assert entry.id.startswith("relationship:")
            assert entry.text not in entry.id

    def test_summarize_counts_what_was_actually_injected(self) -> None:
        bible = BibleCompiler(BIBLE_PATH).compile()
        first = _record(items=["a", "b"], modes=["home"])
        second = _record(items=["b", "c"], modes=["deep_night"])
        summary = summarize([first, second], bible=bible)
        assert summary["requests"] == 2
        assert summary["runtime_connected"] == 3
        assert summary["tested"] == 3
        assert summary["total"] == len(atomic_entries(bible))
        assert summary["purpose_counts"]["conversation_response"] == 2
        assert set(summary["never_injected"]).isdisjoint({"a", "b", "c"})

    def test_summarize_without_a_bible_uses_the_observed_total(self) -> None:
        summary = summarize([_record(items=["only"])])
        assert summary["total"] == 1 and summary["tested"] == 1


SEGMENTS = ("S3", "S4", "S6", "S7", "S7b", "S8", "U1")


def _clean_record(scene: str, **overrides) -> dict:
    kwargs = dict(
        sections={name: f"段{name}" for name in SEGMENTS},
        items=[],
        modes=["home"],
        examples=["E:宅家模式#1"],
        provenance={"M2": "structured", "P1": "covered_by:S4,S6,S7"},
        section_provenance={"S4": "structured", "S9": "covered_by:S4,S6,S7"},
        section_items={
            "S3": ["M2"],
            "S4": ["F1", "F7"],
            "S6": ["B1", "V5", "P1"],
            "S7": ["M2"],
            "S7b": ["E:宅家模式#1"],
            "S8": ["B1"],
            "U1": [],
        },
        messages=_messages(),
        purpose=scene,
        model="deepseek-v4.1-flash",
    )
    kwargs.update(overrides)
    return record_prompt_trace(SimpleNamespace(user_id="2017426379", group_id=""), **kwargs)


class TestDryRunAudit:
    """Chief's dry-run gate: structure only, and a scenario cannot be skipped."""

    def test_a_clean_request_passes_without_failures(self) -> None:
        audit = audit_records(
            [_clean_record("scene-01")],
            required_segments=("S4", "S6", "S7b"),
            expected_purposes=("scene-01",),
        )
        assert audit["ok"] is True
        assert audit["failures"] == []
        assert audit["warnings"] == []
        assert audit["purposes"] == ["scene-01"]

    def test_a_section_id_inside_the_item_set_fails(self) -> None:
        audit = audit_records([_clean_record("scene-01", items=["S9"])])
        assert audit["ok"] is False
        assert [item["rule"] for item in audit["failures"]] == ["section_id_in_items"]

    def test_a_missing_scenario_fails(self) -> None:
        audit = audit_records(
            [_clean_record("scene-01")], expected_purposes=("scene-01", "scene-02")
        )
        assert audit["ok"] is False
        assert audit["failures"][0]["rule"] == "missing_scenario"
        assert audit["failures"][0]["detail"] == ["scene-02"]

    def test_provenance_for_a_non_injected_item_fails(self) -> None:
        audit = audit_records(
            [_clean_record("scene-01", provenance={"M2": "structured", "ZZ": "prose"})]
        )
        assert audit["ok"] is False
        rules = [item["rule"] for item in audit["failures"]]
        assert "provenance_without_item" in rules

    def test_an_empty_required_segment_is_a_warning_not_a_pass_of_coverage(self) -> None:
        record = _clean_record(
            "scene-01",
            provenance={"M2": "structured"},
            section_items={
                "S3": ["M2"],
                "S4": ["F1"],
                "S6": [],
                "S7": ["M2"],
                "S7b": [],
                "S8": [],
                "U1": [],
            },
        )
        audit = audit_records([record], required_segments=("S6",))
        assert audit["ok"] is True  # structure is valid...
        assert audit["warnings"] == [
            {
                "rule": "required_segment_empty",
                "detail": {"record": "#0:scene-01", "segment": "S6"},
            }
        ]

    def test_a_request_without_hashes_fails(self) -> None:
        record = _clean_record("scene-01")
        record["request_sha256"] = ""
        record["message_sha256"] = []
        audit = audit_records([record])
        rules = [item["rule"] for item in audit["failures"]]
        assert rules == ["request_sha256_missing", "message_sha256_missing"]

    def test_items_claimed_for_an_absent_segment_fail(self) -> None:
        """A declaration is not an observation: an absent segment must not add items."""
        record = _clean_record(
            "scene-01",
            section_items={
                "S3": ["M2"],
                "S4": ["F1"],
                "S6": ["B1"],
                "S7": ["M2"],
                "S7b": ["E:1"],
                "S8": ["B1"],
                "U1": [],
                "S9": ["P1", "P2"],  # this record has no S9 segment at all
            },
        )
        audit = audit_records([record])
        assert audit["ok"] is False
        failure = next(item for item in audit["failures"] if item["rule"] == "orphan_section_items")
        assert failure["detail"]["segments"] == ["S9"]

    def test_items_on_an_empty_segment_fail(self) -> None:
        record = _clean_record("scene-01")
        record["sections"].append({"name": "S9", "len": 0, "sha256": "0" * 64, "items": ["P1"]})
        audit = audit_records([record])
        assert audit["ok"] is False
        failure = next(
            item for item in audit["failures"] if item["rule"] == "items_on_empty_segment"
        )
        assert failure["detail"]["segments"] == ["S9"]
