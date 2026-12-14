"""R-19：根级入口 manifest 的回归（启动器换字节，四份 manifest 看不见、这一份看得见）。

这组用例只碰临时目录，不读真实仓库，也不写冻结副本。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.root_manifest import (
    ROOT_ENTRIES,
    ROOT_RECIPE,
    root_manifest,
    verify_root_entries,
)


def make_tree(root: Path) -> Path:
    for index, rel in enumerate(ROOT_ENTRIES):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"# entry {index}: {rel}\n".encode())
    return root


def test_the_closed_list_covers_the_launcher_and_the_deploy_scripts() -> None:
    assert "run.py" in ROOT_ENTRIES
    assert "scripts/migrate_db.py" in ROOT_ENTRIES
    assert "scripts/start_bot_visible.ps1" in ROOT_ENTRIES
    assert len(ROOT_ENTRIES) == 16  # 与 11-04 补记同一集合；改集合必须同时改这条
    assert "ROOT_ENTRIES" in ROOT_RECIPE


def test_a_launcher_swap_changes_the_root_manifest(tmp_path: Path) -> None:
    make_tree(tmp_path)
    before, count, entries = root_manifest(tmp_path)
    assert count == len(ROOT_ENTRIES)

    launcher = tmp_path / "run.py"
    launcher.write_bytes(launcher.read_bytes() + b"\n# one extra byte-jump\n")

    after, _, changed = root_manifest(tmp_path)
    assert after != before
    assert changed["run.py"] != entries["run.py"]
    # 其它 15 项一分不动，指纹变化只能来自启动器
    assert {k: v for k, v in changed.items() if k != "run.py"} == {
        k: v for k, v in entries.items() if k != "run.py"
    }


def test_verification_names_the_changed_entry(tmp_path: Path) -> None:
    make_tree(tmp_path)
    _, _, entries = root_manifest(tmp_path)
    assert verify_root_entries(tmp_path, entries) == []

    (tmp_path / "scripts/start_bot_visible.ps1").write_bytes(b"# replaced launcher wrapper\n")
    problems = verify_root_entries(tmp_path, entries)
    assert [item["problem"] for item in problems] == ["changed"]
    assert problems[0]["path"] == "scripts/start_bot_visible.ps1"
    assert problems[0]["expected"] != problems[0]["actual"]


def test_a_disappeared_entry_is_an_error_not_a_blank(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "run.py").unlink()
    with pytest.raises(FileNotFoundError) as caught:
        root_manifest(tmp_path)
    assert "run.py" in str(caught.value)

    _, _, entries = root_manifest(make_tree(tmp_path / "again"))
    (tmp_path / "again" / "pyproject.toml").unlink()
    problems = verify_root_entries(tmp_path / "again", entries)
    assert [item["problem"] for item in problems] == ["missing"]
    assert problems[0]["path"] == "pyproject.toml"


def test_the_list_is_closed_so_stray_files_do_not_move_the_fingerprint(tmp_path: Path) -> None:
    make_tree(tmp_path)
    before, _, _ = root_manifest(tmp_path)
    (tmp_path / "run.py.bak").write_bytes(b"# stray copy\n")
    (tmp_path / "notes.md").write_bytes(b"# not an entry\n")
    after, _, _ = root_manifest(tmp_path)
    assert after == before
