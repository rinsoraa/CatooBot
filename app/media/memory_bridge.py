"""Image memory bridge (Task 21 / D30): "I have seen this" becomes recallable.

Vision results used to live only in the sha256 cache and the prompt of the turn
they arrived in, so she could never remember what she had seen. This module
turns *worthwhile* photo understanding into one episodic memory per turn.

Boundaries, all deliberate (see docs/v3.0_图像进记忆.md):

* stickers are assets, not memories — they stay in the sticker library;
* a photo only earns a memory when it carries information (text, people, two or
  more objects, or a scene the vision model was sure about);
* the content is the existing vision text, never raw bytes, URLs or thinking;
* one memory per turn (up to three photos summarised), fingerprinted so the same
  image never becomes a second memory.

D30（记忆层，2026-11-03 契约）
----------------------------
**远端媒体不得直写持久记忆。** 一张来自 QQ 的图片，字节本身是“陌生人给我的、我下载来的”，
它和“她自己看到/聊出来的事”不是同一类来源。所以：

1. 远端来源（``qq_image`` / ``qq_mface`` / ``vision_meme`` / 带 URL 的条目）进记忆必须
   **两道都过**：① 显式信任判定（``trusted=True``，配置默认关）；② ``audience_scope`` 非空
   （与 V35-04 §12 同一套受众规则）。缺任一 → **fail-closed 不写**，并留下具名原因；
2. ``audience_scope`` 必须与写入的 ``scope:ref`` **是同一个受众**，不一致按越界拒绝；
3. 写入时 ``source="vision"``（``Memory.source`` 的既有枚举），远端身份记在
   ``provenance.origin="media_remote"`` 与 ``audience_scope`` 里。**不新造 source 值**：
   枚举里没有的值会让 pydantic 校验失败，而失败的写会被 outbox 当成暂时故障永久重放——
   一条非法请求不该有机会在将来枚举放宽时真的落盘；
3. 非远端条目（本地/手动导入）保持原语义，不受影响。

不要把这条与“视觉分析”本身混为一谈：理解 ≠ 收藏 ≠ 记住。这是第三道边界。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("CatooBot.Media.Memory")

#: at most this many photos are summarised individually; more becomes a count
MAX_IMAGES_PER_TURN = 3

#: neither of these ever becomes a memory
SKIPPED_TYPES = frozenset({"sticker", "native_face"})

#: 远端来源标记：这些条目来自网络下载，进记忆前必须过 D30 的两道门。
REMOTE_SOURCE_TYPES = frozenset({"qq_image", "qq_mface", "vision_meme", "media_remote"})

#: 远端条目进记忆的具名拒绝原因（写日志、进证据；不得只写“已跳过”）。
REMOTE_REFUSAL_UNTRUSTED = "untrusted_remote_media"
REMOTE_REFUSAL_NO_AUDIENCE = "audience_scope_missing"
#: 受众与写入边界不一致：内容会被写进别人的记忆，必须拒绝而不是纠正。
REMOTE_REFUSAL_AUDIENCE_MISMATCH = "audience_scope_mismatch"


def deserves_memory(vision: Any) -> bool:
    """Information threshold — a blurry landscape deserves nothing."""
    if vision is None:
        return False
    if not str(getattr(vision, "summary", "") or "").strip():
        return False
    if list(getattr(vision, "ocr_text", []) or []):
        return True
    if int(getattr(vision, "people_count", 0) or 0) > 0:
        return True
    if len(list(getattr(vision, "objects", []) or [])) >= 2:
        return True
    scene = str(getattr(vision, "scene", "") or "").strip()
    return bool(scene) and float(getattr(vision, "confidence", 0.0) or 0.0) >= 0.6


def is_remote(item: Any) -> bool:
    """True when this media item came from the network (QQ image / downloaded URL)."""
    if str(getattr(item, "source_type", "") or "") in REMOTE_SOURCE_TYPES:
        return True
    return bool(str(getattr(item, "url", "") or "").strip())


def memory_admission(*, remote: bool, trusted: bool, audience_scope: str) -> tuple[bool, str]:
    """D30 记忆层准入判定：返回 ``(allowed, reason)``，默认拒绝。"""
    if not remote:
        return True, "local_media"
    if not trusted:
        return False, REMOTE_REFUSAL_UNTRUSTED
    if not str(audience_scope or "").strip():
        return False, REMOTE_REFUSAL_NO_AUDIENCE
    return True, "trusted_remote_media"


def audience_matches(*, scope: str, ref: str, audience_scope: str) -> bool:
    """True only when ``audience_scope`` names the very boundary being written.

    ``scope="user", ref="70001"`` may only be written with ``audience_scope="user:70001"``;
    anything else would put one audience's media into another audience's memory.
    """
    expected = f"{str(scope or '').strip()}:{str(ref or '').strip()}"
    return str(audience_scope or "").strip() == expected


def fingerprint(item: Any) -> str:
    """Short content fingerprint so the same image cannot be remembered twice."""
    sha = str(getattr(item, "sha256", "") or "")
    if sha:
        return f"[img:{sha[:16]}]"
    url = str(getattr(item, "url", "") or "")
    return f"[img:{abs(hash(url)) & 0xFFFFFFFF:08x}]" if url else ""


def compose(texts: list[str], *, total: int) -> str:
    """One turn's photos as a single memory line (never a list of everything)."""
    shown = [text.strip() for text in texts[:MAX_IMAGES_PER_TURN] if text.strip()]
    if not shown:
        return ""
    if total > len(shown):
        head = f"看过 {total} 张图片（记下前 {len(shown)} 张）"
    elif len(shown) == 1:
        head = "看过一张图片"
    else:
        head = f"看过 {len(shown)} 张图片"
    body = "；".join(f"第{i + 1}张：{text}" for i, text in enumerate(shown))
    return f"{head}：{body}"


async def record_image_memories(
    manager: Any,
    *,
    scope: str,
    ref: str,
    entries: list[tuple[Any, Any]],
    user_id: str | None = None,
    group_id: str | None = None,
    trusted: bool = False,
    audience_scope: str = "",
) -> Any:
    """Store one episodic image memory for a turn (``None`` when not worth it).

    ``entries`` are ``(media_item, vision_result)`` pairs. Photos only — the
    caller is expected to have filtered stickers already, and they are filtered
    again here. Failures never propagate: this runs after a reply was sent.

    ``trusted`` / ``audience_scope`` are the D30 memory gate: remote media
    (QQ images, downloaded URLs) is **refused by default** — see the module
    docstring. Local/manual items are unaffected.
    """
    if manager is None or not entries:
        return None
    worth: list[tuple[Any, Any]] = []
    refused: dict[str, int] = {}
    for item, vision in entries:
        if str(getattr(item, "media_type", "")) in SKIPPED_TYPES:
            continue
        if not deserves_memory(vision):
            continue
        remote_item = is_remote(item)
        allowed, reason = memory_admission(
            remote=remote_item, trusted=trusted, audience_scope=audience_scope
        )
        if (
            allowed
            and remote_item
            and not audience_matches(scope=scope, ref=ref, audience_scope=audience_scope)
        ):
            # 受众与写入边界不是同一个：这是越界，不接受“纠正后照写”。
            allowed, reason = False, REMOTE_REFUSAL_AUDIENCE_MISMATCH
        if not allowed:
            refused[reason] = refused.get(reason, 0) + 1
            continue
        worth.append((item, vision))
    if refused:
        # 拒绝必须具名留痕：不写记忆是产品决定，不是“没发生”。
        logger.info(
            "[Media.Memory] remote media not remembered (%s)",
            ", ".join(f"{reason}={count}" for reason, count in sorted(refused.items())),
        )
    if not worth:
        return None
    texts = [f"{vision.as_text()} {fingerprint(item)}".strip() for item, vision in worth]
    content = compose(texts, total=len(texts))
    if not content:
        return None
    confidence = max(float(getattr(vision, "confidence", 0.0) or 0.0) for _item, vision in worth)
    remote = any(is_remote(item) for item, _vision in worth)
    # 枚举里只认既有值；远端身份放 provenance，不让一条非法 source 进重放队列。
    source = "vision"
    provenance: dict[str, Any] = {"origin": "media_remote" if remote else "vision"}
    if remote:
        # 远端记忆必须能回答“给谁看”：缺失/不一致时上面的判定已经拒了，这里只是落盘。
        provenance["audience_scope"] = str(audience_scope)
    try:
        return await manager.remember(
            scope,
            ref,
            content,
            category="event",
            layer="episodic",
            importance=0.3 + 0.1 * min(3, len(worth)),
            confidence=min(0.8, 0.4 + confidence * 0.4),
            summary=str(getattr(worth[0][1], "summary", "") or ""),
            source=source,
            user_id=user_id,
            group_id=group_id,
            provenance=provenance,
        )
    except Exception:  # noqa: BLE001 - a memory is never worth breaking a reply
        logger.exception("[Media.Memory] could not store an image memory")
        return None
