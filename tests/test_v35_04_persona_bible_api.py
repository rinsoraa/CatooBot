"""V35-04 gate C —— 人设档案卡片的后端契约（看状态 / 编译校验 / 一键应用）。

三条产品契约（Owner 2026-11-02 裁定，档案是身份唯一权威）：

* 状态如实反映磁盘档案：路径 / 字节数 / mtime / 编译版本 / 运行版本；
* 版本变化可能重置世界（D19 fail-closed）→ 结果里必须带 `world_reset_required`
  与可读警告，且应用前先备份、备份路径可见；
* 应用是危险动作 → 必须带 `{"confirm": "apply_bible"}`（与 reset/reinitialize 同一规矩）。

这里只测不需要真 Bot 的部分：状态投影与路由注册。应用路径的前半段（备份+校验失败
fail-closed）由 `test_persona_bible_apply_refuses_without_confirm` 覆盖到确认门槛，
真跑一次「应用」要重建 persona，属于生产/仿真场景，不在这里伪造。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

from app.config.settings import PROJECT_ROOT
from app.sandbox.bible import BibleCompiler
from app.web.api.domain import DomainApiRoutes

PUBLIC_BIBLE = "tests/fixtures/public_character_bible.md"
BIBLE_VERSION = BibleCompiler(PROJECT_ROOT / PUBLIC_BIBLE).compile().version


def _routes(bible_version: str = "") -> DomainApiRoutes:
    """A DomainApiRoutes with just the two collaborators ``_bible_status`` needs.

    Real wiring (R-40): the Web server's own config (``_config``, a WebConfig) has
    no ``sandbox``; the sandbox settings live on the Bot's top-level AppConfig
    (``_bot.config.sandbox``). The code must read the latter — reading
    ``_config.sandbox`` raises AttributeError (the production 500).
    """
    routes = DomainApiRoutes.__new__(DomainApiRoutes)
    routes._config = SimpleNamespace()  # WebConfig has no `sandbox`
    routes._bot = SimpleNamespace(
        config=SimpleNamespace(
            sandbox=SimpleNamespace(bible_path=PUBLIC_BIBLE, reset_on_bible_change=True)
        ),
        sandbox=SimpleNamespace(
            bible=SimpleNamespace(version=bible_version) if bible_version else None
        ),
    )
    return routes


def test_bible_status_reports_the_real_file_and_version() -> None:
    status = _routes()._bible_status()
    expected = PROJECT_ROOT / PUBLIC_BIBLE
    assert status["path"] == str(expected)
    assert status["relative_path"] == PUBLIC_BIBLE
    assert status["exists"] is True
    assert status["bytes"] == expected.stat().st_size > 0
    assert status["mtime"] > 0
    assert len(status["sha256"]) == 64
    # compiling the on-disk file is part of the status (a broken file is reported, not raised)
    assert status["compiled_version"] == BIBLE_VERSION
    assert status["compile_error"] == ""
    assert status["running_version"] == ""
    # D19 fail-closed must be visible to the operator, not only in logs
    assert "重置" in status["world_reset_warning"]
    assert Path(status["backup_dir"]) == PROJECT_ROOT / "config" / ".bible-backups"


def test_bible_status_flags_a_version_change_against_the_running_world() -> None:
    status = _routes(bible_version="bible-older")._bible_status()
    assert status["version_changed_since_start"] is True
    assert status["world_reset_required"] is True  # reset_on_bible_change is on


def test_bible_status_is_quiet_when_versions_match() -> None:
    status = _routes(bible_version=BIBLE_VERSION)._bible_status()
    assert status["version_changed_since_start"] is False
    assert status["world_reset_required"] is False


def test_bible_status_reads_sandbox_from_bot_config_not_web_config() -> None:
    """R-40: sandbox settings come from the Bot's AppConfig, not the WebConfig.

    The Web server's own config (``_config``) has no ``sandbox``; if the code
    reads ``_config.sandbox`` it raises AttributeError (the production 500 on
    /character). ``_bible_status`` must read ``_bot.config.sandbox`` and return a
    status dict with ``path``/``exists``, never crash.
    """
    status = _routes()._bible_status()
    assert isinstance(status, dict)
    assert status["relative_path"] == PUBLIC_BIBLE
    assert "path" in status
    assert "exists" in status
    assert status["reset_on_bible_change"] is True


def test_persona_bible_endpoints_are_registered() -> None:
    app = web.Application()
    _routes()._register_v1_domain(app)
    routes = {f"{route.method} {route.get_info().get('path', '')}" for route in app.router.routes()}
    assert "GET /api/v1/persona/bible" in routes
    assert "POST /api/v1/persona/bible/validate" in routes
    assert "POST /api/v1/persona/bible/apply" in routes


@pytest.mark.parametrize("body", [b"{}", b'{"confirm": ""}', b'{"confirm": "apply"}'])
async def test_apply_endpoint_requires_an_explicit_confirm(body: bytes) -> None:
    """应用必须带 ``{"confirm": "apply_bible"}``；否则 409（绝不静默生效）。"""
    from app.web.api.common import ApiError

    routes = _routes(BIBLE_VERSION)
    request = _FakeRequest(body)
    with pytest.raises(ApiError) as excinfo:
        await routes._v1_persona_bible_apply(request)  # type: ignore[arg-type]
    assert excinfo.value.status == 409


class _FakeRequest:
    """Just enough of aiohttp's Request for ``read_json`` (no server needed)."""

    def __init__(self, body: bytes) -> None:
        self.content_length = len(body)
        self._body = body

    async def read(self) -> bytes:
        return self._body
