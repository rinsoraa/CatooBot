"""QQ 富消息卡片（Ark）解析：``type=json`` 段的 ``data.data`` → 结构化字段。

NapCat v4 把音乐/分享/小程序卡片都上报成 ``type=json`` 段，内层是 QQ Ark 结构
（实测口径，2026-11-09 抓包）：

* ``data.data`` 是 JSON 字符串（也可能直接是对象，NapCat v4 JSON5）；
* 键名随 ``app`` 类型分派，**字段可缺、可多、可空**，一律容忍：
  - ``com.tencent.tuwen.lua``  → ``meta.news.*``（图文/网页/QQ音乐分享）
  - ``com.tencent.music.lua``  → ``meta.music.*``（音乐卡，多 ``musicUrl``）
  - ``com.tencent.miniapp_01`` → ``meta.detail_1.*``（小程序）
* ``title``/``desc`` 语义随类型反转：小程序卡 ``detail_1.title`` 是 app 名（如
  「哔哩哔哩」），真正的分享标题在 ``detail_1.desc``。
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.memory.patterns import _INJECTION_PATTERNS


@dataclass
class CardFields:
    """一张卡片解析出来的结构化字段（键名随 app 分派，字段可缺）。"""

    app: str = ""
    title: str = ""
    body: str = ""
    url: str = ""  # 跳转/点击链接
    image: str = ""  # 预览图/图标
    source: str = ""  # 来源 app 名（tag）
    media_url: str = ""  # music.lua 的直接音乐文件 url
    kind: str = ""  # news / music / miniapp / <未知 app>
    injection: bool = False  # 标题/正文命中注入模式

    @property
    def readable(self) -> str:
        """给角色看的可读文本；命中注入则返回空（不进上下文）。"""
        if self.injection:
            return ""
        return self.title or ""


def _str(value: object) -> str:
    return str(value).strip() if value else ""


def _has_injection(*parts: str) -> bool:
    return any(_INJECTION_PATTERNS.search(p) for p in parts if p)


def parse_ark_card(data: object) -> CardFields | None:
    """Parse a ``json`` 段的 ``data.data``（字符串或对象）into :class:`CardFields`."""
    if isinstance(data, str):
        data = data.strip()
        if not data:
            return None
        try:
            obj = json.loads(data)
        except (ValueError, TypeError):
            return None
    elif isinstance(data, dict):
        obj = data
    else:
        return None
    if not isinstance(obj, dict):
        return None

    app = _str(obj.get("app"))
    if not app:
        return None
    meta = obj.get("meta")
    meta = meta if isinstance(meta, dict) else {}

    card = CardFields(app=app)
    if app == "com.tencent.tuwen.lua":
        card.kind = "news"
        news = meta.get("news") or {}
        card.title = _str(news.get("title"))
        card.body = _str(news.get("desc"))
        card.url = _str(news.get("jumpUrl"))
        card.image = _str(news.get("preview"))
        card.source = _str(news.get("tag"))
    elif app == "com.tencent.music.lua":
        card.kind = "music"
        music = meta.get("music") or {}
        card.title = _str(music.get("title"))
        card.body = _str(music.get("desc"))
        card.url = _str(music.get("jumpUrl"))
        card.image = _str(music.get("preview"))
        card.source = _str(music.get("tag"))
        card.media_url = _str(music.get("musicUrl"))
    elif app == "com.tencent.miniapp_01":
        card.kind = "miniapp"
        d1 = meta.get("detail_1") or {}
        # 反转：detail_1.title 是 app 名，真正的分享标题在 desc
        card.title = _str(d1.get("desc"))
        card.body = _str(d1.get("title"))
        card.url = _str(d1.get("qqdocurl")) or _str(d1.get("url"))
        card.image = _str(d1.get("preview")) or _str(d1.get("icon"))
        card.source = ""
    else:
        # 未知 app：从 meta 第一个 dict 子结构尽力取，不硬编码
        card.kind = app
        for sub in meta.values():
            if isinstance(sub, dict):
                card.title = _str(sub.get("title"))
                card.body = _str(sub.get("desc"))
                card.url = (
                    _str(sub.get("jumpUrl")) or _str(sub.get("qqdocurl")) or _str(sub.get("url"))
                )
                card.image = _str(sub.get("preview")) or _str(sub.get("icon"))
                card.source = _str(sub.get("tag"))
                break

    card.injection = _has_injection(card.title, card.body)
    return card
