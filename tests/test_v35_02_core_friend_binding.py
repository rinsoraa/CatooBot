"""V35-02 G3: the configured core friend must belong to the archive (fail-closed).

Identity-boundary negative: a QQ id mapped to a name the bible never declares
would silently promote a stranger to "core friend". These tests pin that the
binding raises instead of degrading, and that a legitimate binding still passes.
"""

from __future__ import annotations

import pytest

from app.config.settings import (
    CoreFriendBindingError,
    SandboxConfig,
    explicit_core_friends,
    validate_core_friend_binding,
)


def _config(**kwargs) -> SandboxConfig:
    return SandboxConfig(**kwargs)


def test_bound_core_friend_passes() -> None:
    config = _config(core_friend_ids={"10001": "示例朋友"})
    binding = validate_core_friend_binding(config, bible_core_names=["示例朋友"])
    assert binding["bound"] == {"10001": "示例朋友"}
    assert binding["unbound_archive_names"] == []


def test_unknown_core_friend_name_is_refused() -> None:
    config = _config(core_friend_ids={"10001": "陌生人"})
    with pytest.raises(CoreFriendBindingError) as excinfo:
        validate_core_friend_binding(config, bible_core_names=["示例朋友"])
    message = str(excinfo.value)
    assert "core_friend_identities" in message
    assert "10001" not in message and "陌生人" not in message


def test_legacy_single_id_list_binds_to_the_single_archive_name() -> None:
    config = _config(core_friend_ids=["10002"])
    binding = validate_core_friend_binding(config, bible_core_names=["示例朋友"])
    assert binding["bound"] == {"10002": "示例朋友"}


def test_archive_name_without_id_is_reported_not_raised() -> None:
    config = _config(core_friend_ids={"10001": "示例朋友"})
    binding = validate_core_friend_binding(config, bible_core_names=["示例朋友", "示例好友"])
    assert binding["unbound_archive_names"] == ["示例好友"]


def test_no_configuration_passes_and_reports_archive_gap() -> None:
    config = _config()
    binding = validate_core_friend_binding(config, bible_core_names=["示例朋友"])
    assert binding["bound"] == {}
    assert binding["unbound_archive_names"] == ["示例朋友"]
    assert explicit_core_friends(config, core_names=["示例朋友"]) == {}
