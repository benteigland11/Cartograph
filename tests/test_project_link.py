"""Tests for .cartograph/library project link helper."""

import os

from cartograph.project_link import ensure_project_library_link


def test_ensure_link_creates_symlink_and_gitignore(tmp_path):
    lib = tmp_path / "Widget_Library"
    lib.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()

    res = ensure_project_library_link(str(proj), str(lib))
    assert res["status"] == "ok"
    assert res["created"] is True
    assert res["gitignore_updated"] is True

    link = proj / ".cartograph" / "library"
    assert link.is_symlink()
    assert os.path.realpath(link) == os.path.realpath(lib)
    assert ".cartograph/" in (proj / ".gitignore").read_text(encoding="utf-8")

    # Idempotent on second call
    res2 = ensure_project_library_link(str(proj), str(lib))
    assert res2["status"] == "ok"
    assert res2["created"] is False
    assert res2["updated"] is False
    assert res2["gitignore_updated"] is False


def test_ensure_link_updates_stale_symlink(tmp_path):
    lib1 = tmp_path / "lib1"
    lib2 = tmp_path / "lib2"
    lib1.mkdir()
    lib2.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()

    ensure_project_library_link(str(proj), str(lib1))
    res = ensure_project_library_link(str(proj), str(lib2))
    assert res["status"] == "ok"
    assert res["updated"] is True
    assert os.path.realpath(proj / ".cartograph" / "library") == os.path.realpath(lib2)


def test_ensure_link_preserves_real_directory(tmp_path):
    lib = tmp_path / "Widget_Library"
    lib.mkdir()
    proj = tmp_path / "proj"
    real_dir = proj / ".cartograph" / "library"
    real_dir.mkdir(parents=True)
    sentinel = real_dir / "keep.txt"
    sentinel.write_text("safe", encoding="utf-8")

    res = ensure_project_library_link(str(proj), str(lib))
    assert res["status"] == "skipped"
    assert sentinel.read_text(encoding="utf-8") == "safe"


def test_ensure_link_creates_departments_symlink(tmp_path):
    lib = tmp_path / "Widget_Library"
    lib.mkdir()
    depts = tmp_path / "Departments"
    proj = tmp_path / "proj"
    proj.mkdir()

    res = ensure_project_library_link(str(proj), str(lib), departments_path=str(depts))
    assert res["status"] == "ok"
    assert res["departments"]["status"] == "ok"
    dept_link = proj / ".cartograph" / "departments"
    assert dept_link.is_symlink()
    assert os.path.realpath(dept_link) == os.path.realpath(depts)
