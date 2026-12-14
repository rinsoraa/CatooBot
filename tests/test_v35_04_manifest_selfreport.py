"""V35-04 批次 B / ①：启动自报字节（manifest）。

为什么需要：R4（V35-03 延期门残余）——soak 覆盖的是 pinned ``17f218b8``，而生产那次启动
**没有记录 manifest**、dev 树之后又被写过，于是“这一轮到底跑的是哪份字节”事后不可复算，
本轮任何“生产已验证”都不成立。修法不是再去人肉复算，而是**让进程自己报**。

本文件钉四件事：

1. 算法只有一份（``app/utils/manifest.py``），且与历史证据件的配方逐位一致；
2. 启动行带 ``app_manifest=<16位> files=<n>``，这一行同时是 run 边界；
3. 取不到就降级成 ``unavailable``，**绝不拖停启动**；
4. 结果写进 ``sandbox_state``，且写入失败不致命。
"""

from __future__ import annotations

import logging
import types
from pathlib import Path

import pytest

from app.utils import manifest as manifest_mod
from app.utils.manifest import (
    MANIFEST_UNAVAILABLE,
    RECIPE,
    app_manifest,
    app_manifest_or_unavailable,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestManifestAlgorithm:
    def test_shape_and_count(self) -> None:
        digest, count = app_manifest()
        assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
        assert count == len(sorted((REPO_ROOT / "app").rglob("*.py")))
        assert count > 0

    def test_matches_the_documented_recipe(self) -> None:
        """用文件里写着的配方独立复算一遍，必须逐位相等。"""
        import hashlib

        parts = []
        for path in sorted((REPO_ROOT / "app").rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            parts.append(f"{rel} {hashlib.sha256(path.read_bytes()).hexdigest()}\n")
        expected = hashlib.sha256("".join(parts).encode("utf-8")).hexdigest()
        assert app_manifest()[0] == expected
        assert "sorted(app/**/*.py)" in RECIPE

    def test_is_deterministic(self) -> None:
        assert app_manifest() == app_manifest()

    def test_changes_when_a_file_changes(self, tmp_path) -> None:
        tree = tmp_path / "tree"
        (tree / "app").mkdir(parents=True)
        target = tree / "app" / "a.py"
        target.write_text("x = 1\n", encoding="utf-8")
        before = app_manifest(tree)
        target.write_text("x = 2\n", encoding="utf-8")
        assert app_manifest(tree) != before

    def test_empty_or_missing_tree_is_an_error_not_a_manifest(self, tmp_path) -> None:
        """空树不能冒充“算出结果是空的”——静默的零正是本阶段反复抓到的失效。"""
        with pytest.raises(FileNotFoundError):
            app_manifest(tmp_path)
        (tmp_path / "app").mkdir()
        with pytest.raises(RuntimeError):
            app_manifest(tmp_path)

    def test_or_unavailable_never_raises(self, tmp_path) -> None:
        assert app_manifest_or_unavailable(tmp_path) == (MANIFEST_UNAVAILABLE, 0)


class TestStartupSelfReport:
    def test_degrades_to_unavailable_and_still_starts(self, monkeypatch, caplog) -> None:
        from app import main as main_mod

        def boom(*args, **kwargs):
            raise OSError("disk gone")

        monkeypatch.setattr(manifest_mod, "app_manifest", boom)
        log = logging.getLogger("CatooBot.TestManifest")
        with caplog.at_level(logging.WARNING, logger="CatooBot.TestManifest"):
            sha, files = main_mod._startup_manifest(log)  # noqa: SLF001
        assert (sha, files) == (MANIFEST_UNAVAILABLE, 0)
        assert any("app_manifest unavailable" in r.getMessage() for r in caplog.records)

    async def test_state_write_is_best_effort(self) -> None:
        from app import main as main_mod

        written: list[tuple[str, str]] = []

        class Store:
            async def state_set(self, key: str, value: str) -> None:
                written.append((key, value))

        bot = types.SimpleNamespace(sandbox=types.SimpleNamespace(store=Store()))
        await main_mod._record_manifest_state(bot, "a" * 64, 365)  # noqa: SLF001
        assert written == [("app_manifest", f"{'a' * 64} files=365")]

        # 没有 sandbox（关掉时）不得抛错
        await main_mod._record_manifest_state(types.SimpleNamespace(sandbox=None), "a" * 64, 1)  # noqa: SLF001


class TestRunEmitsTheLine:
    async def test_startup_line_carries_manifest_and_file_count(self, monkeypatch, caplog) -> None:
        """跑真实的 ``run()`` 接线，只替换外部依赖（配置、adapter、Bot、信号）。"""
        from app import main as main_mod

        recorded: dict[str, object] = {}

        class FakeStory:
            def note(self, *args, **kwargs) -> None:
                return None

            def boot_step(self, *args, **kwargs) -> None:
                return None

            def quiet(self, *args, **kwargs) -> None:
                return None

        class FakeLifecycle:
            async def wait_for_signal(self) -> None:
                recorded["waited"] = True

        class FakeBot:
            def __init__(self, config, adapter) -> None:
                self.sandbox = None
                self.lifecycle = FakeLifecycle()
                recorded["bot"] = self

            async def start(self) -> None:
                recorded["started"] = True

            async def handle_event(self, event) -> None:
                return None

            async def print_ready_panel(self) -> None:
                return None

            async def shutdown(self) -> None:
                recorded["shutdown"] = True

        config = types.SimpleNamespace(
            bot=types.SimpleNamespace(debug=False),
            logging=types.SimpleNamespace(
                level="INFO",
                log_dir=str(Path(caplog.handler.baseFilename).parent)
                if hasattr(caplog.handler, "baseFilename")
                else ".",
                color=False,
                narrate=False,
                narrate_thinking=False,
            ),
            ai=types.SimpleNamespace(enabled=False),
            tools=types.SimpleNamespace(enabled=False),
            agent=types.SimpleNamespace(enabled=False),
            sandbox=types.SimpleNamespace(enabled=False),
            onebot=types.SimpleNamespace(url="ws://127.0.0.1:0"),
        )

        monkeypatch.setattr(main_mod, "load_config", lambda: config)
        monkeypatch.setattr(main_mod, "setup_logging", lambda *a, **k: None)
        monkeypatch.setattr(main_mod, "print_banner", lambda: None)
        monkeypatch.setattr(main_mod, "narrate", lambda: FakeStory())
        monkeypatch.setattr(main_mod, "Bot", FakeBot)
        monkeypatch.setattr(
            main_mod,
            "OneBotV11Server",
            lambda cfg: types.SimpleNamespace(set_event_handler=lambda handler: None),
        )

        with caplog.at_level(logging.INFO):
            code = await main_mod.run()

        assert code == 0
        assert recorded.get("started") is True and recorded.get("shutdown") is True
        lines = [r.getMessage() for r in caplog.records if "Starting CatooBot" in r.getMessage()]
        assert lines, "启动行必须存在（它同时是 run 边界）"
        line = lines[-1]
        assert "app_manifest=" in line and "files=" in line
        digest, count = app_manifest()
        assert digest[:16] in line, line
        assert f"files={count}" in line, line
