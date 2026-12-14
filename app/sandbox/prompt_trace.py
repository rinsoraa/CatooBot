"""Prompt trace: the desensitized record of one conversational LLM request (V35-02).

Why this module exists
----------------------
The bible's ``coverage.levels`` fills ``runtime_connected`` and ``tested`` with
claims (``= seeded`` / ``= TESTED_ITEMS``), and the a2m evidence recorded the
delivered body as ``""`` because private text may not be written down (gap N2).
Neither side could show *what actually reached the model*.

This module is the frozen interface between the prompt assembly chain (owned by
QQ聊天) and the evidence layer: the assembly passes the segment texts and the
atomic ``item_id``s it injected, and gets back a record that carries **only**
lengths, hashes, ids and counts. No segment text, no memory text, no chat text
ever leaves.

Frozen interface (Chief, V35-02):
    record_prompt_trace(scope, sections, items, modes, ...) -> dict

Fields the evidence layer consumes: ``scope_hash``, ``system_len``,
``memory_count``, ``history_count``, ``modes_used``, ``examples_count``,
``chars``, ``sha256`` (per section), ``message_sha256`` / ``request_sha256``
(N2), plus Life's provenance requirement (``source=prose`` /
``covered_by=<id>``) so a prose fallback is never invisible.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from weakref import WeakKeyDictionary

#: salt for the audience hash: a hash of a 10-digit id alone is brute-forceable,
#: so operators set CTB_TRACE_SALT per install. The default keeps the field
#: stable in tests; it is documented, not secret.
DEFAULT_TRACE_SALT = "catoobot-prompt-trace-v1"
TRACE_SALT_ENV = "CTB_TRACE_SALT"

#: an atomic item shorter than this cannot be located reliably in free text
MIN_ITEM_CHARS = 2


@dataclass(frozen=True)
class AtomicEntry:
    """One atomic bible item; ``text`` is used only to test presence."""

    id: str
    kind: str
    text: str


# ------------------------------------------------------------------ hashing


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _flat(text: str) -> str:
    """Whitespace-insensitive form for containment checks."""
    return " ".join(str(text or "").split())


def scope_hash(scope: Any) -> str:
    """A salted, non-reversible label for the audience of this request.

    Only the canonical audience fields are hashed: re-identification needs the
    salt, and no plain id ever appears in a record.
    """
    if scope is None:
        return ""
    salt = str(os.environ.get(TRACE_SALT_ENV) or DEFAULT_TRACE_SALT)
    fields = (
        str(getattr(scope, "character_id", "") or ""),
        str(getattr(scope, "user_id", "") or ""),
        str(getattr(scope, "group_id", "") or ""),
    )
    return _sha(salt + "\x1f" + "\x1f".join(fields))[:32]


# ------------------------------------------------------------- the record


def _sections(sections: Mapping[str, str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name, text in sections.items():
        body = str(text or "")
        out.append({"name": str(name), "len": len(body), "sha256": _sha(body)})
    return out


def _messages(messages: Sequence[Any]) -> tuple[list[str], str]:
    """Per-message hashes of the request body (N2) — hashes only, never text."""
    hashes: list[str] = []
    pairs: list[str] = []
    for message in messages:
        role = str(getattr(message, "role", "") or "")
        content = str(getattr(message, "content", "") or "")
        digest = _sha(content)
        hashes.append(digest)
        pairs.append(f"{role}:{digest}")
    return hashes, (_sha("\n".join(pairs)) if pairs else "")


def record_prompt_trace(
    scope: Any,
    sections: Mapping[str, str],
    items: Sequence[str],
    modes: Sequence[str],
    *,
    examples: Sequence[str] = (),
    provenance: Mapping[str, str] | None = None,
    section_provenance: Mapping[str, str] | None = None,
    section_items: Mapping[str, Sequence[str]] | None = None,
    counts: Mapping[str, int] | None = None,
    messages: Sequence[Any] = (),
    purpose: str = "",
    model: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    """Record one request: section lengths/hashes, injected item ids, modes.

    ``sections`` maps a segment name (the assembly's own segment ids, e.g.
    ``S3``/``S7b``/``U1``) to that segment's text; only ``len`` and ``sha256``
    are kept. ``items`` are the atomic ``item_id``s that reached the prompt.
    ``provenance`` maps an ``item_id`` to where it came from — ``structured``,
    ``prose`` or ``covered_by:<id>`` — so Life's "prose downgraded" rule is
    verifiable instead of asserted. ``section_provenance`` is the assembly's
    per-**section** marker map (``{"S4": "structured", "S9": "covered_by:S4,S6,S7"}``),
    kept verbatim and separately: a section marker must never be mistaken for an
    item id. ``section_items`` maps each segment to the ``item_id``s that
    produced it (one-to-many), so every entry can be traced to its segment; the
    record's ``items.ids`` is the de-duplicated union of both inputs.
    ``counts`` may carry ``memory_count`` / ``history_count``.
    ``turn_id`` is the opaque turn key the evidence sink and ``ai_usage`` can be
    reconciled against (D13); it never contains chat content.
    """
    named = _sections(sections)
    # OI-01（V35-04）：段集合指纹。每段的 ``name:sha256`` 有序拼接后再取 sha，
    # 用来一眼判断“这一轮的段集合与上一轮是否同一套、被谁改过”。
    # 它可以由 ``sections[].sha256`` 逐段复算出来，所以是**投影**不是第二真值。
    segments_sha256 = (
        _sha("\n".join(f"{section['name']}:{section['sha256']}" for section in named))
        if named
        else ""
    )
    message_hashes, request_sha256 = _messages(messages)
    per_section = {
        str(key): [str(item) for item in (value or ())]
        for key, value in (section_items or {}).items()
    }
    for section in named:
        section["items"] = per_section.get(section["name"], [])
    unassigned = sorted(set(per_section) - {section["name"] for section in named})
    item_ids = list(
        dict.fromkeys(
            [str(item) for item in items] + [item for ids in per_section.values() for item in ids]
        )
    )
    example_ids = [str(item) for item in examples]
    mode_ids = [str(mode) for mode in modes]
    source_map = {str(key): str(value) for key, value in (provenance or {}).items()}
    record: dict[str, Any] = {
        # D13 (V35-04): the join key. The sink stamps ``captured_at`` at flush
        # time and ``ai_usage`` only carries a seconds-resolution ``ts``, so
        # without this the "one request, one trace" claim cannot be reconciled
        # per turn — only counted. It is an opaque id, never chat content.
        "turn_id": str(turn_id),
        "purpose": str(purpose),
        "model": str(model),
        "scope_hash": scope_hash(scope),
        "sections": named,
        "system_len": next((section["len"] for section in named if section["name"] == "system"), 0),
        "chars": sum(section["len"] for section in named),
        "modes_used": mode_ids,
        "items": {
            "count": len(item_ids),
            "ids": item_ids,
            "provenance": source_map,
            "prose_items": sorted(
                key
                for key, value in source_map.items()
                if value == "prose" or value.startswith("covered_by:")
            ),
            "unassigned_sections": unassigned,
        },
        "provenance_sections": {
            str(key): str(value) for key, value in (section_provenance or {}).items()
        },
        "examples": {"count": len(example_ids), "ids": example_ids},
        "message_sha256": message_hashes,
        "request_sha256": request_sha256,
        "sha256": [section["sha256"] for section in named],
        # OI-01: 段集合指纹（见上方计算处）。空段集合写 ``""``，不写空串的哈希，
        # 否则“没有段”和“段的哈希恰好是空串哈希”会混成同一个值。
        "segments_sha256": segments_sha256,
    }
    for key, value in (counts or {}).items():
        record[str(key)] = int(value)
    record.setdefault("memory_count", 0)
    record.setdefault("history_count", 0)
    return record


class _DetailScope:
    """Audience carrier rebuilt from a plain ``detail`` mapping (never an object)."""

    __slots__ = ("character_id", "group_id", "user_id")

    def __init__(self, *, character_id: str = "", group_id: str = "", user_id: str = "") -> None:
        self.character_id = str(character_id or "")
        self.group_id = str(group_id or "")
        self.user_id = str(user_id or "")


#: R-10-b：受众值空白时**只允许**这两类具名原因。QQ 回合永远有受众，
#: 所以 QQ 链路上的空没有可解释的余地——那就是缺陷。
AUDIENCE_ABSENT_REASONS = frozenset({"no_audience_context", "maintenance_offline"})

#: R-11：确无父回合时 ``trace_id`` 为空必须带的具名原因。
TRACE_ABSENT_REASONS = frozenset({"no_parent_turn_reference", "scheduler_without_turn"})


def detail_scope(detail: Mapping[str, Any]) -> _DetailScope:
    """Resolve the three fields ``scope_hash()`` needs from a detail mapping.

    ``detail`` carries plain strings (it travels inside request metadata, which is
    copied and may be recorded), so an object-scope never leaks into it.

    R-10-d：受众串**只认** ``user:<id>`` / ``group:<id>``。``private:<id>`` 一律不认——
    记忆层把 ``private:`` 翻成 ``user:``，两种写法一起比必然假绿，所以这里直接不放行，
    宁可判成“受众缺失”也不给一个看似有值的指纹。
    """
    character_id = str(detail.get("character_id", "") or "")
    group_id = str(detail.get("group_id", "") or "")
    user_id = str(detail.get("user_id", "") or "")
    if not (group_id or user_id):
        kind, _, value = str(detail.get("audience_scope", "") or "").partition(":")
        if kind == "group" and value:
            group_id = value
        elif kind == "user" and value:
            user_id = value
    return _DetailScope(character_id=character_id, group_id=group_id, user_id=user_id)


def canonical_audience(scope: _DetailScope, detail: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return ``(audience_scope, absent_reason, violation_reason)`` from **one** point.

    ``scope_hash`` 与 ``audience_scope`` 必须出自同一处（R-10-c）：这里只读
    ``detail_scope`` 解析出来的那两个 id，不再接受调用方另拼的字符串。
    """
    if scope.group_id:
        return f"group:{scope.group_id}", "", ""
    if scope.user_id:
        return f"user:{scope.user_id}", "", ""
    raw = str(detail.get("audience_scope", "") or "").strip()
    reason = str(detail.get("audience_scope_absent_reason", "") or "").strip()
    if raw.startswith("private:"):
        return "", "", "private_prefix_not_accepted"
    if raw:
        return "", "", "unparseable_audience_scope"
    if reason in AUDIENCE_ABSENT_REASONS:
        return "", reason, ""
    return "", "", "missing_audience_scope_without_reason"


def record_from_detail(
    detail: Mapping[str, Any],
    *,
    messages: Sequence[Any] = (),
    purpose: str = "",
    model: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    """Turn a caller-built ``detail`` into the one record shape (single truth).

    ``detail`` 是调用方**自己**的分段（段 id → 文本）、item/mode/example 集合，以及
    可选的 provenance / section_items / counts，加上要原样挂在记录上的 ``extras``
    （如 ``product_rules``、``s8_variant``）。记录与日志行都由这里产出，所以沙盒路径、
    真实 QQ 路径和引擎兜底粗粒度切段**不可能**漂成两种格式。
    """
    scope = detail_scope(detail)
    audience_scope, absent_reason, violation = canonical_audience(scope, detail)
    resolved_turn = str(turn_id or detail.get("turn_id") or "")
    parent_trace = str(detail.get("parent_trace_id", "") or "")
    record = record_prompt_trace(
        scope,
        dict(detail.get("sections") or {}),
        [str(item) for item in (detail.get("items") or ())],
        [str(mode) for mode in (detail.get("modes") or ())],
        examples=[str(item) for item in (detail.get("examples") or ())],
        provenance=detail.get("provenance"),
        section_provenance=detail.get("section_provenance"),
        section_items=detail.get("section_items"),
        counts=detail.get("counts"),
        messages=messages,
        purpose=str(purpose or detail.get("purpose") or ""),
        model=str(model or ""),
        turn_id=resolved_turn,
    )
    record["prompt_path"] = str(detail.get("prompt_path") or "engine")
    record["segment_attribution"] = str(detail.get("segment_attribution") or "")
    # R-10：受众与指纹同源。没有受众就没有可读的受众指纹——不拿全空字段算出一个
    # 看起来像样的 hash 去冒充“受众已证明”。
    record["audience_scope"] = audience_scope
    if not audience_scope:
        record["scope_hash"] = ""
        if absent_reason:
            record["audience_scope_absent_reason"] = absent_reason
        if violation:
            record["audience_scope_violation"] = violation
    # R-11：派生调用要么自带 trace_id，要么显式声明父回合，要么给出空白原因 + job_id。
    # 三年都要拦：原因不在白名单、空白缺 job_id、有父回合却没有 trace_id。
    if parent_trace:
        record["parent_trace_id"] = parent_trace
        if resolved_turn:
            record["trace_id_inherited_from_parent"] = True
        else:
            # 有父回合就说明归属可得，此时空 trace_id 不算“确无父回合”。
            record["trace_id_violation"] = "trace_id_missing_despite_parent"
    elif not resolved_turn:
        reason = str(detail.get("trace_id_absent_reason", "") or "").strip()
        job = str(detail.get("job_id", "") or "").strip()
        if reason:
            record["trace_id_absent_reason"] = reason
        if job:
            record["job_id"] = job
        if not reason:
            record["trace_id_violation"] = "trace_id_absent_without_reason"
        elif reason not in TRACE_ABSENT_REASONS:
            record["trace_id_violation"] = "trace_id_absent_reason_invalid"
        elif not job:
            record["trace_id_violation"] = "trace_id_absent_without_job_id"
    if detail.get("turn_id_absent_reason"):
        record["turn_id_absent_reason"] = str(detail["turn_id_absent_reason"])
    # C.3 injected_items：装配处给出的"这次到底注入了哪些条目"（只 id 与 kind）。
    # 显式搬运而不是塞进 extras —— 它是证据口径的一部分，不能被别的 extras 覆盖掉。
    if detail.get("injected_items") is not None:
        # 允许两种形态：装配处的原始条目列表，或已 summarize 过的摘要字典
        # （真实路径的 context_trace 里存的就是摘要；再 summar 一次会把它当条目迭代）。
        pending = detail["injected_items"]
        record["injected_items"] = (
            dict(pending) if isinstance(pending, Mapping) else summarize_injected(pending or [])
        )
    for key, value in dict(detail.get("extras") or {}).items():
        record[str(key)] = value
    return record


def emit_detail(
    logger: Any,
    detail: Mapping[str, Any],
    *,
    messages: Sequence[Any] = (),
    purpose: str = "",
    model: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    """Build the record and emit the one log line — the only place that does both."""
    record = record_from_detail(
        detail, messages=messages, purpose=purpose, model=model, turn_id=turn_id
    )
    log_record(logger, record)
    return record


_LOG_QQ_MASKS: WeakKeyDictionary[logging.Logger, Callable[[str], str]] = WeakKeyDictionary()


def core_friend_log_mask(ids: Iterable[object]) -> Callable[[str], str] | None:
    """One log-only projection of the Core's already resolved QQ bindings."""
    numbers = sorted({number for value in ids if re.fullmatch(r"[0-9]+", number := str(value))})
    if not numbers:
        return None
    pattern = re.compile(r"(?<![0-9])(?:" + "|".join(numbers) + r")(?![0-9])")
    return lambda text: pattern.sub("[redacted-qq]", text)


#: 名单取不到时的兜底：宁可多遮，也不把一串像 QQ 号的数字原样落进日志。
_UNBOUND_QQ = re.compile(r"(?<![0-9])[0-9]{5,12}(?![0-9])")


def _unbound_log_mask(text: str) -> str:
    return _UNBOUND_QQ.sub("[redacted-qq]", text)


def log_mask_for_bindings(ids: Iterable[object]) -> Callable[[str], str]:
    """The *one* log mask every exit uses: configured ids, fail-closed when empty.

    Resolved per call (never bound once at construction) so a 「主人」 saved while
    the process runs starts masking immediately, and an empty/unreadable list
    masks every QQ-shaped number instead of printing it in the clear. Router
    console lines, the sandbox relationship warnings and the prompt trace all go
    through this one function, so the exits cannot drift apart again
    (audit 2026-11-25 高危②).
    """
    mask = core_friend_log_mask(ids)
    return mask if mask is not None else _unbound_log_mask


def bind_trace_log_mask(logger: Any, mask: Callable[[str], str] | None) -> None:
    if isinstance(logger, logging.Logger):
        if mask is None:
            _LOG_QQ_MASKS.pop(logger, None)
        else:
            _LOG_QQ_MASKS[logger] = mask


def log_record(logger: Any, record: Mapping[str, Any]) -> None:
    """Emit the one line the evidence layer matches on (V35-04 OI-01).

    **唯一格式**：沙盒路径（``sandbox/conversation.py``）与真实 QQ 路径
    （``character/runtime.py``）都调用这里。之前两边各写一份格式串，一改就漂——
    而日志面与证据面靠的正是这个 token，格式一漂，M2 就恒为 0 命中。

    ``trace_id`` 就是 D13 的 ``turn_id``（同一个值，不另造 id）；``segments_sha256``
    是段集合指纹，可由 ``sections[].sha256`` 逐段复算。
    """
    logger.info(
        "[PromptTrace] prompt_trace trace_id=%s segments_sha256=%s %s",
        record.get("turn_id") or "-",
        record.get("segments_sha256") or "-",
        render(
            record, _mask=_LOG_QQ_MASKS.get(logger) if isinstance(logger, logging.Logger) else None
        ),
    )


def render(
    record: Mapping[str, Any], *, limit: int = 90, _mask: Callable[[str], str] | None = None
) -> str:
    """One compact projection; only the log emitter supplies a privacy mask."""

    def preview_id(value: Any) -> Any:
        return _mask(value) if _mask is not None and isinstance(value, str) else value

    audience = record.get("audience_scope", "")
    if _mask is not None and isinstance(audience, str) and audience.startswith("user:"):
        audience = _mask(audience)
    items = record.get("items") or {}
    compact = {
        # OI-01（V35-04）：这两面（证据件 / 运行日志）必须按**同一个键**能互相找到。
        # 日志面过去写的是类名 ``[PromptTrace]``，与证据面的 ``prompt_trace`` 拼写不同，
        # 于是 M2 双面扫描在日志侧恒为 0 命中——不是没落日志，是两面匹配不上。
        # 这里给出稳定的字面 token；``trace_id`` 即 D13 的 ``turn_id``（同一个值，不另造 id）。
        "event": "prompt_trace",
        "trace_id": record.get("turn_id", ""),
        "segments_sha256": record.get("segments_sha256", ""),
        # 受众与路径信息进日志面：Life 的 C3（受众一致）需要在**日志行**里就能读到
        # audience_scope，而不是只能去证据件里查。
        "audience_scope": audience,
        "prompt_path": record.get("prompt_path", ""),
        "segment_attribution": record.get("segment_attribution", ""),
        "turn_id": record.get("turn_id", ""),
        "purpose": record.get("purpose", ""),
        "request_sha256": record.get("request_sha256", ""),
        "scope_hash": record.get("scope_hash", ""),
        "sections": [
            [
                section.get("name", ""),
                section.get("len", 0),
                str(section.get("sha256", ""))[:16],
                len(section.get("items", []) or []),
            ]
            for section in record.get("sections", [])
        ],
        "chars": record.get("chars", 0),
        "modes": record.get("modes_used", []),
        "items": items.get("count", 0),
        "item_ids": [preview_id(item) for item in list(items.get("ids", []))[:limit]],
        "examples": (record.get("examples") or {}).get("count", 0),
        "prose_items": [preview_id(item) for item in list(items.get("prose_items", []))[:limit]],
        "unassigned_sections": list(items.get("unassigned_sections", [])),
    }
    # R-20：注入登记必须进**日志面**。以前它只落在记录里，于是生产日志里
    # `injected_items` 出现 0 次——"注入了哪几条"根本无法从运行日志证明。
    # 只给 kind:id 与计数，不带正文（与记录同一口径，脱敏方向不倒退）。
    injected = record.get("injected_items")
    if isinstance(injected, Mapping):
        preview = [
            # R-37：relationship 条目登记用 person_id（不是 id），preview 读错键会
            # 落成 "relationship:"。id 兜底 person_id，登记侧键名不动。
            f"{item.get('kind', '')}:{preview_id(item.get('id') or item.get('person_id'))}"
            for item in list(injected.get("items") or ())[:limit]
        ]
        compact["injected_items"] = {
            "total": int(injected.get("total", len(injected.get("items") or ())) or 0),
            "items": preview,
            "counts_by_kind": dict(injected.get("counts_by_kind") or {}),
            "truncated": bool(injected.get("truncated")),
        }
    # R-23：被受众挡下的承诺计数进日志面（只数字，无正文），
    # 让"发生过哪种原因"与"到底挡了几条"能同时核算。
    withheld = {
        str(key)[len("commitments_withheld_") :]: int(value)
        for key, value in record.items()
        if str(key).startswith("commitments_withheld_") and isinstance(value, (int, float))
    }
    if withheld:
        compact["counts"] = withheld
    # R-10/R-11：空白与归属必须在**日志面**可机读，而不是只写在记录里让人去翻件。
    for key in (
        "audience_scope_absent_reason",
        "audience_scope_violation",
        "parent_trace_id",
        "trace_id_inherited_from_parent",
        "trace_id_absent_reason",
        "trace_id_violation",
        "turn_id_absent_reason",
        "job_id",
    ):
        value = record.get(key)
        if value not in (None, "", False):
            compact[key] = value
    return json.dumps(compact, ensure_ascii=False, separators=(",", ":"))


# ------------------------------------------- bible → atomic items (coverage)


def atomic_entries(bible: Any) -> list[AtomicEntry]:
    """Every atomic item the bible carries, with a stable id per item.

    Ids never embed personal names (a relationship becomes ``relationship:0``),
    so a metering record can be archived as-is.
    """
    if bible is None:
        return []
    entries: list[AtomicEntry] = []
    if getattr(bible, "prose", ""):
        entries.append(AtomicEntry("persona_prose", "prose", str(bible.prose)))
    for key, value in dict(getattr(bible, "facts", {}) or {}).items():
        entries.append(AtomicEntry(f"fact:{key}", "fact", str(value)))
    for mode in list(getattr(bible, "modes", []) or []):
        mode_id = str(getattr(mode, "id", "") or "")
        style = str(getattr(mode, "style", "") or "")
        trigger = str(getattr(mode, "trigger", "") or "")
        entries.append(AtomicEntry(f"mode:{mode_id}:style", "mode", style or trigger))
        for index, behavior in enumerate(list(getattr(mode, "behavior", []) or [])):
            entries.append(AtomicEntry(f"mode:{mode_id}:behavior:{index}", "mode", str(behavior)))
    for rule in list(getattr(bible, "rules", []) or []):
        entries.append(AtomicEntry(f"rule:{getattr(rule, 'id', '')}", "rule", str(rule.text)))
    for index, boundary in enumerate(list(getattr(bible, "boundaries", []) or [])):
        boundary_text = str(boundary).split("：", 1)[-1]
        entries.append(AtomicEntry(f"boundary:{index}", "boundary", boundary_text))
    for index, relationship in enumerate(list(getattr(bible, "relationships", []) or [])):
        name = str(getattr(relationship, "name", ""))
        entries.append(AtomicEntry(f"relationship:{index}", "relationship", name))
    pet = getattr(bible, "pet", None)
    pet_name = pet.name if pet is not None else ""
    if pet_name:
        entries.append(AtomicEntry("pet", "pet", str(pet_name)))
    for index, value in enumerate(list(getattr(bible, "values", []) or [])):
        entries.append(AtomicEntry(f"value:{index}", "value", str(value)))
    for key, rows in dict(getattr(bible, "speech_examples", {}) or {}).items():
        for index, row in enumerate(list(rows or [])):
            entries.append(AtomicEntry(f"example:{key}:{index}", "example", str(row)))
    for key, rows in dict(getattr(bible, "preferences", {}) or {}).items():
        for index, row in enumerate(list(rows or [])):
            entries.append(AtomicEntry(f"preference:{key}:{index}", "preference", str(row)))
    return [entry for entry in entries if len(_flat(entry.text)) >= MIN_ITEM_CHARS]


def summarize(records: Iterable[Mapping[str, Any]], *, bible: Any = None) -> dict[str, Any]:
    """Aggregate observed requests into the two coverage levels.

    ``runtime_connected`` = atomic items seen in at least one observed request;
    ``tested`` is the same set — a request actually issued *is* the test.
    ``total`` stays the bible's item count so the remaining gap is visible.
    """
    total = len(atomic_entries(bible)) if bible is not None else 0
    seen: set[str] = set()
    requests = 0
    by_purpose: dict[str, int] = {}
    for record in records:
        requests += 1
        purpose = str(record.get("purpose", ""))
        by_purpose[purpose] = by_purpose.get(purpose, 0) + 1
        seen.update(str(item) for item in (record.get("items") or {}).get("ids", []))
    never = [entry.id for entry in atomic_entries(bible) if entry.id not in seen]
    return {
        "requests": requests,
        "total": total or len(seen),
        "runtime_connected": len(seen),
        "tested": len(seen),
        "never_injected": never,
        "purpose_counts": by_purpose,
    }


#: a section id must never appear in an item set (the denominator is item ids)
_SECTION_ID = re.compile(r"^(?:S\d+(?:\.[\w.]+)?|U\d+|DYN(?:\.[\w.]+)?)$")


def audit_records(
    records: Iterable[Mapping[str, Any]],
    *,
    required_segments: Sequence[str] = (),
    expected_purposes: Sequence[str] = (),
    require_turn_id: bool = False,
) -> dict[str, Any]:
    """Check the dry-run trace contract (Chief's gate) — structure only.

    Rules that must **fail**: a request with no item ids, a section id inside the
    item set, item-level provenance for an id that was never injected, a prose
    item that is not an injected id, a missing ``request_sha256`` /
    ``message_sha256`` / ``scope_hash``, and (when ``expected_purposes`` is
    given) a scenario that produced no trace at all.

    Rules that only **warn**: a required segment is absent, or present but
    carries no item id — a fixed rule block legitimately has no atomic item, so
    it must be visible instead of silently counted as coverage.

    ``require_turn_id`` adds D13's rule (``turn_id_missing``) for evidence that
    must be reconciled per turn; it stays off by default so older records stay
    auditable.
    """
    items_in = list(records)
    failures: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    purposes: list[str] = []

    def fail(rule: str, detail: Any) -> None:
        failures.append({"rule": rule, "detail": detail})

    for index, record in enumerate(items_in):
        tag = f"#{index}:{record.get('purpose', '')}"
        purposes.append(str(record.get("purpose", "")))
        item_block = record.get("items") or {}
        ids = [str(item) for item in item_block.get("ids", [])]
        if not ids:
            fail("no_items", tag)
        leaked = sorted(item for item in ids if _SECTION_ID.match(item))
        if leaked:
            fail("section_id_in_items", {"record": tag, "ids": leaked})
        source = {str(key) for key in (item_block.get("provenance") or {})}
        stray = sorted(source - set(ids))
        if stray:
            fail("provenance_without_item", {"record": tag, "ids": stray})
        prose = [str(item) for item in item_block.get("prose_items", [])]
        if not set(prose) <= set(ids):
            fail("prose_item_not_injected", {"record": tag, "ids": sorted(set(prose) - set(ids))})
        if not re.fullmatch(r"[0-9a-f]{64}", str(record.get("request_sha256") or "")):
            fail("request_sha256_missing", tag)
        if not list(record.get("message_sha256") or []):
            fail("message_sha256_missing", tag)
        if not str(record.get("scope_hash") or ""):
            fail("scope_hash_missing", tag)
        # D13: with ``require_turn_id`` on, a trace that cannot be joined to its
        # turn is not evidence of capture — the sink stamps at flush time, so a
        # missing id leaves nothing to reconcile against.
        if require_turn_id and not str(record.get("turn_id") or ""):
            fail("turn_id_missing", tag)
        by_name = {str(section.get("name", "")): section for section in record.get("sections", [])}
        # A claimed segment that is not in the request is a *declaration*, not an
        # observation: it must not inflate the item union/coverage.
        orphan = sorted(str(name) for name in (item_block.get("unassigned_sections") or []))
        if orphan:
            fail("orphan_section_items", {"record": tag, "segments": orphan})
        empty_with_items = sorted(
            name
            for name, section in by_name.items()
            if not section.get("len") and (section.get("items") or [])
        )
        if empty_with_items:
            fail("items_on_empty_segment", {"record": tag, "segments": empty_with_items})
        for name in required_segments:
            if name not in by_name:
                warnings.append(
                    {
                        "rule": "required_segment_missing",
                        "detail": {"record": tag, "segment": name},
                    }
                )
            elif not (by_name[name].get("items") or []):
                warnings.append(
                    {
                        "rule": "required_segment_empty",
                        "detail": {"record": tag, "segment": name},
                    }
                )

    if expected_purposes:
        missing = [purpose for purpose in expected_purposes if purpose not in purposes]
        if missing:
            fail("missing_scenario", missing)
    return {
        "records": len(items_in),
        "ok": not failures,
        "failures": failures,
        "warnings": warnings,
        "purposes": sorted(set(purposes)),
    }


#: ``injected_items`` 的预览上限（只 id 与 kind，不含正文；超量记前 N + 总数）
MAX_INJECTED_ITEMS_PREVIEW = 20


def summarize_injected(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """本回合**真正拼进提示词**的条目 id 摘要（C.3）。

    只回答"注入了哪些条目"，因此只有 ``kind`` + ``id``（关系类用 ``person_id``）：
    **不记正文**，否则等于把聊天内容抄进日志，脱敏方向就退了。

    超量时记前 ``MAX_INJECTED_ITEMS_PREVIEW`` 条 + 总数 + 按 kind 的计数——日志不会被
    写成几 MB，但"总数多少、都是什么类型"仍然可对账。

    抽取行（``purpose=extraction``）不涉及注入，调用方不会给它这个字段。
    """
    if isinstance(items, Mapping):  # 已经是摘要（真实路径的 context_trace）
        return dict(items)
    preview = [dict(item) for item in list(items)[:MAX_INJECTED_ITEMS_PREVIEW]]
    counts: dict[str, int] = {}
    for item in items:
        kind = str(item.get("kind", "") or "")
        counts[kind] = counts.get(kind, 0) + 1
    return {
        "items": preview,
        "total": len(items),
        "truncated": len(items) > len(preview),
        "counts_by_kind": counts,
    }
