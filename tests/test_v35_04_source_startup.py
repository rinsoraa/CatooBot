"""Offline source_manifest startup contract; no Bot/QQ startup."""

import ast
import inspect
import logging

from app import main
from app.utils import manifest


def test_source_helper_uses_repository_implementation():
    assert main._startup_source_manifest(logging.getLogger(__name__)) == manifest.source_manifest()


def test_source_failure_warns_without_blocking(monkeypatch, caplog):
    def fail():
        raise OSError("synthetic_manifest_failure")

    monkeypatch.setattr(manifest, "source_manifest", fail)
    with caplog.at_level(logging.WARNING):
        assert main._startup_source_manifest(logging.getLogger(__name__)) == (
            manifest.MANIFEST_UNAVAILABLE,
            0,
        )
    assert "source_manifest unavailable" in caplog.text


def test_starting_line_contains_both_named_digests():
    tree = ast.parse(inspect.getsource(main.run))
    messages = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("Starting CatooBot")
    ]
    assert len(messages) == 1
    assert "app_manifest=%s files=%s source_manifest=%s source_files=%s" in messages[0]
