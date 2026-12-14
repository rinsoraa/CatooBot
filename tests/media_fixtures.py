"""媒体相关用例共用的小工具：真图片字节。

索引器现在按魔数判"是不是图片"（2026-12-12 起的口径：手动导入不再过
``sticker_like``，但"真不是图片"仍然要挡）。所以用例里需要真的图片字节，
不能再拿 ``b"not-a-real-png"`` 冒充——那会被正确地当成非图片挡下来。
"""

from __future__ import annotations

import base64

#: 1×1 的真 PNG
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
