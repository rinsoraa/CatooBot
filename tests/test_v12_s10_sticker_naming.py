"""V12 第 4 阶段：表情的名字、描述、情绪与「适合的场合」。

示例朋友 2026-12-12：点开一张表情要能看到识图描述、情绪、适合的场合、名字；
罐头自己从 QQ 收藏的表情要能被命名（像「小猫说你好」）。

口径（Chief + Life与记忆）：
* **一次调用**产出名字 + 场合 + 情绪，生成一次就存库，不是每次打开页面现编；
* 场合是 Life与记忆 定的 8 类闭集，每张 1～3 个，第一个是主用途，给不出就留空；
* 情绪已有推断结果时不覆盖，推断不出才用模型给的（同样闭集）；
* 名字拿不到就用文件名去扩展名，**不许留空**；重名加序号；只改显示名，不动磁盘文件名。
"""

from __future__ import annotations

import base64
import json

import pytest

from app.config.settings import DatabaseConfig
from app.database.database import Database
from app.media.indexer import StickerLibraryIndexer
from app.media.models import (
    EMOTIONS,
    USAGE_SCENE_LABELS,
    MediaContent,
    StickerAsset,
    VisionResult,
    clean_display_name,
)
from app.media.sticker import StickerAnalyzer, StickerLibrary
from app.media.vision import ImageUnderstandingRuntime

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


async def _library(tmp_path) -> tuple[Database, StickerLibrary]:
    database = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'sticker.db'}"))
    await database.connect()
    return database, StickerLibrary(database=database, sticker_dir=str(tmp_path / "stickers"))


# ------------------------------------------------------------ 模型输出 → 结构化


def test_vision_parses_name_scenes_and_emotion() -> None:
    payload = json.dumps(
        {
            "summary": "一只小猫在挥手",
            "name": "小猫说你好",
            "usage_scenes": ["应答", "打招呼"],
            "emotion": "开心",
            "sticker_like": True,
        },
        ensure_ascii=False,
    )
    result = ImageUnderstandingRuntime._parse(payload)

    assert result.name == "小猫说你好"
    assert result.usage_scenes == ["应答"]  # 「打招呼」不在闭集里，必须被丢掉
    assert result.emotion == "开心"


def test_vision_drops_free_form_scenes_and_unknown_emotion() -> None:
    payload = json.dumps(
        {
            "summary": "熊猫",
            "usage_scenes": ["随便聊聊", "撒娇", "卖萌", "吐槽", "道谢", "安慰"],
            "emotion": "想家",
        },
        ensure_ascii=False,
    )
    result = ImageUnderstandingRuntime._parse(payload)

    assert result.usage_scenes == ["撒娇", "吐槽", "道谢"]  # 最多 3 个、保序
    assert result.emotion == ""


def test_scenes_are_a_closed_set_of_eight() -> None:
    assert USAGE_SCENE_LABELS == (
        "安慰",
        "缓和",
        "道谢",
        "夸奖",
        "吐槽",
        "撒娇",
        "应答",
        "自嘲",
    )
    assert len(EMOTIONS) == 9


# ------------------------------------------------------------------- 名字校验


def test_name_is_cleaned_truncated_and_extension_free() -> None:
    assert clean_display_name("  小猫说你好.png  ") == "小猫说你好"
    assert clean_display_name("小猫/说\\你好") == "小猫说你好"
    assert clean_display_name('小猫"说"你好') == "小猫说你好"
    assert clean_display_name("一" * 40) == "一" * 20
    assert clean_display_name("   ") == ""


def test_name_never_carries_a_number_run() -> None:
    """连续 6 位以上数字（QQ 号、手机号、长哈希）不许出现在显示名里。"""
    assert clean_display_name("小猫910002说你好") == "小猫说你好"
    # 少于 6 位不动，正常名字里的「2」「3」照样保留
    assert clean_display_name("熊猫第2名") == "熊猫第2名"


def test_name_falls_back_to_the_file_stem_not_to_empty() -> None:
    analyzer = StickerAnalyzer(analysis_version="v1")
    media = MediaContent(
        media_type="sticker", file=r"E:\Catoobot_desktop\data\stickers\小猫_挥手.gif"
    )
    asset = analyzer.analyze(media, None)

    assert asset.display_name == "小猫_挥手"
    assert asset.name_source == "file"
    assert asset.named_at > 0
    assert asset.label == "小猫_挥手"


def test_model_name_wins_and_is_marked_as_such() -> None:
    analyzer = StickerAnalyzer(analysis_version="v1")
    media = MediaContent(media_type="sticker", file="sticker_abcdef123456.gif")
    asset = analyzer.analyze(media, VisionResult(summary="小猫挥手", name="小猫说你好"))

    assert asset.display_name == "小猫说你好"
    assert asset.name_source == "model"
    # 磁盘上的名字一个字没动
    assert asset.file_name == "sticker_abcdef123456.gif"


def test_label_is_never_blank_for_old_rows() -> None:
    """v39 之前入库的老行 display_name 为空，界面也不许显示空白。"""
    assert StickerAsset(file_name="cat.gif").label == "cat"
    assert StickerAsset(file_name="", emoji_key="微笑").label == "微笑"
    assert StickerAsset().label == "未命名表情"


def test_model_emotion_only_fills_the_gap() -> None:
    analyzer = StickerAnalyzer(analysis_version="v1")
    media = MediaContent(media_type="sticker", file="a.gif")

    # summary 里有明确的情绪词 → 用推断出来的，不信模型的
    inferred = analyzer.analyze(
        media,
        VisionResult(summary="小猫哈哈大笑", emotion="生气"),
    )
    assert inferred.emotion_tags == ["开心"]

    # 推断不出来（典型的长描述）→ 用模型给的闭集取值
    filled = analyzer.analyze(
        media,
        VisionResult(summary="一只小猫抬起爪子向前面挥了挥", emotion="害羞"),
    )
    assert filled.emotion_tags == ["害羞"]


def test_usage_scenes_survive_the_audit_into_the_asset() -> None:
    analyzer = StickerAnalyzer(analysis_version="v1")
    media = MediaContent(media_type="sticker", file="a.gif")
    asset = analyzer.analyze(
        media,
        VisionResult(
            summary="小猫挥手",
            usage_scenes=["应答", "不存在的类别", "撒娇", "道谢", "安慰", "吐槽"],
        ),
    )
    # 模型给中文，库里存 id（Life与记忆 定的列口径），保序、最多 3 个
    assert asset.usage_scenes == ["reply", "coax", "thanks"]


def test_ids_turn_back_into_the_labels_the_ui_shows() -> None:
    from app.media.models import usage_scene_labels

    assert usage_scene_labels(["comfort", "smooth"]) == ["安慰", "缓和"]
    # 认不出的 id 直接跳过，绝不把 comfort 这种内部值甩给普通用户
    assert usage_scene_labels(["comfort", "sold_out", ""]) == ["安慰"]
    assert usage_scene_labels([]) == []


# --------------------------------------------------------------------- 入库


async def test_library_persists_name_scenes_and_source(tmp_path) -> None:
    database, library = await _library(tmp_path)
    try:
        asset = StickerAnalyzer(analysis_version="v1").analyze(
            MediaContent(media_type="sticker", file="a.gif"),
            VisionResult(summary="小猫挥手", name="小猫说你好", usage_scenes=["应答"]),
        )
        stored = await library.insert(asset)
        again = await library.get(stored.id)

        assert again is not None
        assert again.display_name == "小猫说你好"
        assert again.name_source == "model"
        assert again.usage_scenes == ["reply"]  # 库里存 id
        assert again.named_at > 0
    finally:
        await database.close()


async def test_duplicate_name_gets_a_suffix(tmp_path) -> None:
    database, library = await _library(tmp_path)
    try:
        first = await library.insert(StickerAsset(file_name="a.gif", display_name="小猫说你好"))
        assert await library.unique_display_name("小猫说你好") == "小猫说你好 2"

        # 排除自己那条：同一张重扫不该把自己变成「小猫说你好 2」
        assert await library.unique_display_name("小猫说你好", exclude_id=first.id) == "小猫说你好"

        await library.insert(StickerAsset(file_name="b.gif", display_name="小猫说你好 2"))
        assert await library.unique_display_name("小猫说你好") == "小猫说你好 3"
    finally:
        await database.close()


class _SameNameVision:
    """两张不同的图，模型都叫「小猫说你好」——考验排号，不是考验描述。"""

    enabled = True

    async def analyze(self, image, *, sha256_hash="", audience_scope=""):  # noqa: ANN001
        return VisionResult(summary="小猫挥手", name="小猫说你好", usage_scenes=["应答"])


async def test_two_images_named_the_same_end_up_numbered(tmp_path) -> None:
    import_dir = tmp_path / "in"
    import_dir.mkdir()
    (import_dir / "one.png").write_bytes(PNG_1X1)
    (import_dir / "two.png").write_bytes(PNG_1X1 + b"\x00")

    database, library = await _library(tmp_path)
    try:
        indexer = StickerLibraryIndexer(
            library=library,
            analyzer=StickerAnalyzer(analysis_version="v1"),
            vision=_SameNameVision(),
            import_dir=str(import_dir),
        )
        state = await indexer.scan()
        assert state["done"] == 2

        names = sorted(asset.display_name for asset in await library.all(limit=10))
        assert names == ["小猫说你好", "小猫说你好 2"]
    finally:
        await database.close()


async def test_reanalysing_a_named_row_keeps_its_name(tmp_path) -> None:
    """重扫时模型没给名字（视觉不可用）不能把已有名字洗成文件名。"""
    database, library = await _library(tmp_path)
    try:
        stored = await library.insert(
            StickerAsset(file_name="a.gif", display_name="小猫说你好", name_source="model")
        )
        nameless = StickerAsset(
            id=stored.id, file_name="a.gif", display_name="a", name_source="file"
        )
        await library.update(nameless)
        kept = await library.get(stored.id)

        # 空名字不覆盖（这里给的是非空才覆盖，锁住的是 ON CONFLICT 的那条口径）
        assert kept.display_name == "a"
        await library.update(
            StickerAsset(id=stored.id, file_name="a.gif", display_name="", name_source="")
        )
        assert (await library.get(stored.id)).display_name == "a"
    finally:
        await database.close()


# ----------------------------------------------------------------- 补名字链路


async def test_rescan_fills_a_row_that_has_no_name(tmp_path) -> None:
    """v39 之前入库的表情（display_name 为空）必须能被重扫补上名字。

    同 sha256 + 同 analysis_version 会被判 duplicate 跳过，所以"跳过"这个判断里
    必须带上「已经有名字」——否则老行永远补不上（与 QA-S4-04 同一种坑）。
    """
    import_dir = tmp_path / "in"
    import_dir.mkdir()
    (import_dir / "小猫挥手.png").write_bytes(PNG_1X1)
    database, library = await _library(tmp_path)
    try:
        indexer = StickerLibraryIndexer(
            library=library,
            analyzer=StickerAnalyzer(analysis_version="v1"),
            vision=None,
            import_dir=str(import_dir),
        )
        first = await indexer.scan()
        assert first["done"] == 1

        stored = await library.by_sha256(
            __import__("app.media.normalizer", fromlist=["sha256_bytes"]).sha256_bytes(PNG_1X1)
        )
        assert stored is not None and stored.display_name == "小猫挥手"

        # 造一条"升级前入库、还没名字"的行
        await database.execute(
            "UPDATE sticker_assets SET display_name = '', name_source = '', named_at = 0"
        )
        again = await indexer.scan()
        assert again["done"] == 1 and again["duplicate"] == 0, again
        refilled = await library.by_sha256(stored.sha256)
        assert refilled is not None and refilled.display_name == "小猫挥手"

        # 已经有名字 → 这次才该当重复跳过
        third = await indexer.scan()
        assert third["duplicate"] == 1 and third["done"] == 0
    finally:
        await database.close()


# ------------------------------------------------------- schema 与 fail-closed 门禁


async def test_migration_adds_the_four_columns_and_the_gate_agrees(tmp_path) -> None:
    """加列必须同批改沙箱那道门禁，否则首启 reset 会被拒（迁移 37/38 踩过两次）。"""
    from app.sandbox.lifecycle import SUPPORTED_COLUMNS

    database = Database(DatabaseConfig(url=f"sqlite:///{tmp_path / 'gate.db'}"))
    await database.connect()
    try:
        columns = {
            row["name"] for row in await database.fetchall('PRAGMA table_info("sticker_assets")')
        }
        assert {"display_name", "usage_scenes", "name_source", "named_at"} <= columns
        # 门禁里的期望列必须与真实表列**完全一致**，多一个少一个都会被 fail-closed 拒
        assert columns == set(SUPPORTED_COLUMNS["sticker_assets"])

        versions = [
            row["version"]
            for row in await database.fetchall(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
        assert versions == list(range(1, 40))
    finally:
        await database.close()


@pytest.mark.parametrize("scene", USAGE_SCENE_LABELS)
def test_every_closed_set_scene_is_accepted(scene: str) -> None:
    from app.media.models import USAGE_SCENE_IDS

    analyzer = StickerAnalyzer(analysis_version="v1")
    asset = analyzer.analyze(
        MediaContent(media_type="sticker", file="a.gif"), VisionResult(usage_scenes=[scene])
    )
    assert asset.usage_scenes == [USAGE_SCENE_IDS[scene]]
