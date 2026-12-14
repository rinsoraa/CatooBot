"""V12 第 4 阶段：手动导入的表情不该被视觉模型否决。

判据（示例朋友 2026-12-12 的真实反馈 + Chief 裁决）：他把一组正常图片放进
``data/stickers`` 点重扫，库是空的，文件全被挪进 ``rejected/``——原因是手动导入
也过了 ``sticker_like``（「这像不像梗图」）那道判定，而那道判定只该用于**从群聊里
自动收图**。

修后口径：
* 手动导入**不看** ``sticker_like``，模型说"不像梗图"照样入库；
* ``rejected/`` 只留给**真不是图片**（魔数不对）和**文件坏了**（解不开）；
* 自动采集那条判定不动（``runtime.consider_collect``）。
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from app.media.indexer import StickerLibraryIndexer, _decodable, _import_problem
from app.media.models import MediaContent, StickerAsset, VisionResult

#: 1×1 的真 PNG（PIL 能解码）——用来模拟"用户放进来的一张正常图"
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class _Library:
    def __init__(self) -> None:
        self.inserted: list[StickerAsset] = []
        self.updated: list[StickerAsset] = []

    async def by_sha256(self, sha: str):  # noqa: ANN201
        return None

    async def insert(self, asset: StickerAsset) -> StickerAsset:
        self.inserted.append(asset)
        return asset

    async def update(self, asset: StickerAsset) -> StickerAsset:
        self.updated.append(asset)
        return asset


class _Analyzer:
    def analyze(self, media, vision=None):  # noqa: ANN001, ANN201
        return StickerAsset(
            id="stk_imported",
            file_name=media.file.rsplit("\\", 1)[-1].rsplit("/", 1)[-1],
            mime_type=media.mime_type,
            status="active",
        )


class _Vision:
    """关键点：它**判"不像梗图"**，但手动导入不该因此被拒。"""

    enabled = True

    def __init__(self, result: VisionResult) -> None:
        self._result = result
        self.calls = 0

    async def analyze(self, image, *, sha256_hash="", audience_scope=""):  # noqa: ANN001
        self.calls += 1
        return self._result


def _indexer(tmp_path, *, vision, library=None) -> StickerLibraryIndexer:
    return StickerLibraryIndexer(
        library=library or _Library(),
        analyzer=_Analyzer(),
        vision=vision,
        import_dir=str(tmp_path),
    )


# --------------------------------------------------------------- 核心判据


async def test_model_saying_not_a_meme_does_not_reject_a_manual_import(tmp_path) -> None:
    """**这就是示例朋友遇到的那件事**：正常图 + 模型判"不像梗图" → 必须入库。"""
    (tmp_path / "cat.png").write_bytes(PNG_1X1)
    library = _Library()
    vision = _Vision(VisionResult(summary="一只猫", scene="室内", sticker_like=False))
    state = await _indexer(tmp_path, vision=vision, library=library).scan()

    assert state["done"] == 1, f"应当入库，实际 {state}"
    assert state["rejected"] == 0
    assert len(library.inserted) == 1
    assert not (tmp_path / "rejected").exists(), "不该动用户的文件"


async def test_import_still_works_when_vision_is_unavailable(tmp_path) -> None:
    (tmp_path / "cat.png").write_bytes(PNG_1X1)
    library = _Library()
    state = await _indexer(tmp_path, vision=None, library=library).scan()
    assert state["done"] == 1 and len(library.inserted) == 1


# ------------------------------------------------- rejected 只留两种真问题


async def test_non_image_is_rejected(tmp_path) -> None:
    """扩展名叫 .png 但字节不是图片——这种才该进 rejected/。"""
    (tmp_path / "fake.png").write_bytes(b"this is not an image at all")
    library = _Library()
    state = await _indexer(tmp_path, vision=None, library=library).scan()

    assert state["rejected"] == 1
    assert state["done"] == 0
    assert library.inserted == []
    moved = list((tmp_path / "rejected").iterdir())
    assert len(moved) == 1 and moved[0].name.endswith("fake.png")


async def test_undecodable_image_is_rejected(tmp_path) -> None:
    """魔数对、内容烂（下载中断之类）——这是"文件坏了"，不是"不像梗图"。"""
    if _decodable(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32) is None:
        pytest.skip("PIL 不可用，判不了损坏文件")
    (tmp_path / "broken.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    library = _Library()
    state = await _indexer(tmp_path, vision=None, library=library).scan()
    assert state["rejected"] == 1 and library.inserted == []


async def test_empty_file_is_rejected(tmp_path) -> None:
    (tmp_path / "empty.png").write_bytes(b"")
    library = _Library()
    state = await _indexer(tmp_path, vision=None, library=library).scan()
    assert state["rejected"] == 1 and library.inserted == []


async def test_rejected_files_are_not_rescanned(tmp_path) -> None:
    (tmp_path / "fake.png").write_bytes(b"nope")
    indexer = _indexer(tmp_path, vision=None)
    await indexer.scan()
    second = await indexer.scan()
    assert second["pending"] == 0, "被挪走的文件不该在下一轮又被当成待处理"


def test_import_problem_classification() -> None:
    assert _import_problem(b"") == "empty_file"
    assert _import_problem(b"hello world") == "not_an_image"
    assert _import_problem(PNG_1X1) == ""


# ------------------------------------------------ 被拒的原因要能说出口
# 示例朋友那次：文件凭空消失、库是空的、页面一句话没有。现在回包要带分类与明细。


async def test_rejection_reasons_are_reported(tmp_path) -> None:
    (tmp_path / "fake.png").write_bytes(b"not an image")
    (tmp_path / "empty.png").write_bytes(b"")
    library = _Library()
    state = await _indexer(tmp_path, vision=None, library=library).scan()

    assert state["rejected"] == 2
    assert state["rejected_reasons"] == {"not_an_image": 1, "empty_file": 1}
    names = {item["name"]: item for item in state["rejected_files"]}
    assert names["fake.png"]["reason"] == "not_an_image"
    assert names["empty.png"]["reason"] == "empty_file"
    assert all(item["moved"] is True for item in state["rejected_files"])


async def test_accepted_files_do_not_appear_in_rejection_lists(tmp_path) -> None:
    (tmp_path / "cat.png").write_bytes(PNG_1X1)
    library = _Library()
    state = await _indexer(tmp_path, vision=None, library=library).scan()
    assert state["rejected"] == 0
    assert state["rejected_reasons"] == {}
    assert state["rejected_files"] == []


async def test_rejected_files_list_is_bounded(tmp_path) -> None:
    """放一万个坏文件也不能把回包撑爆（总数看 rejected，明细有上限）。"""
    from app.media.indexer import REJECTED_FILES_LIMIT

    for index in range(REJECTED_FILES_LIMIT + 5):
        (tmp_path / f"bad{index}.png").write_bytes(b"x")
    state = await _indexer(tmp_path, vision=None).scan()
    assert state["rejected"] == REJECTED_FILES_LIMIT + 5
    assert len(state["rejected_files"]) == REJECTED_FILES_LIMIT


# ------------------------------------------- 文件名不能带安装目录（QA-S4-04）
# 质量与发布在 Windows 上抓到：卡片标题显示成整条绝对路径，既露了机器目录，
# 脏名字还进了库。根因是 analyzer 用 ``media.file.split("/")[-1]``，Windows 是 ``\``。


def test_analyzer_file_name_keeps_only_the_bare_name() -> None:
    from app.media.sticker import StickerAnalyzer

    analyzer = StickerAnalyzer(analysis_version="v1")

    windows = MediaContent(media_type="sticker", file=r"C:\Example\data\stickers\cat.png")
    assert analyzer.analyze(windows, None).file_name == "cat.png"

    posix = MediaContent(media_type="sticker", file="/var/tmp/example/data/stickers/dog.gif")
    assert analyzer.analyze(posix, None).file_name == "dog.gif"

    url = MediaContent(media_type="sticker", file="https://example.invalid/a/cat.gif?x=1")
    assert analyzer.analyze(url, None).file_name == "cat.gif"

    assert analyzer.analyze(MediaContent(media_type="sticker", file=""), None).file_name == ""


async def test_manual_import_stores_bare_file_name(tmp_path) -> None:
    """真实链路：``tmp_path`` 在 Windows 上是绝对路径，入库的只能是文件名。"""
    from app.media.sticker import StickerAnalyzer

    (tmp_path / "cat.png").write_bytes(PNG_1X1)
    library = _Library()
    indexer = StickerLibraryIndexer(
        library=library,
        analyzer=StickerAnalyzer(analysis_version="v1"),
        vision=None,
        import_dir=str(tmp_path),
    )
    state = await indexer.scan()

    assert state["done"] == 1
    assert library.inserted[0].file_name == "cat.png", library.inserted[0].file_name


async def test_move_failure_is_reported_as_not_moved(tmp_path) -> None:
    """挪不动（被占用之类）时要如实标 moved=false，不能假装搬走了。"""
    (tmp_path / "fake.png").write_bytes(b"nope")
    indexer = _indexer(tmp_path, vision=None)
    original = Path.replace

    def boom(self, target):  # noqa: ANN001
        raise OSError("locked")

    Path.replace = boom  # type: ignore[method-assign]
    try:
        state = await indexer.scan()
    finally:
        Path.replace = original  # type: ignore[method-assign]
    assert state["rejected"] == 1
    assert state["rejected_files"][0]["moved"] is False
    assert (tmp_path / "fake.png").exists(), "没挪走，文件应还在原地"
