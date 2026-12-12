"""Tests for department list, fork, diff, and checkin lifecycle."""

import json
import os

from cartograph.departments import (
    checkin_department,
    diff_department,
    fork_department,
    list_departments,
)


def test_dept_full_lifecycle(tmp_path):
    depts = tmp_path / "Departments"
    music = depts / "music"
    music.mkdir(parents=True)
    (music / "DEPARTMENT.md").write_text("# Music\n", encoding="utf-8")
    (music / "doctor.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")

    # List
    listed = list_departments(str(depts))
    assert listed["departments"] == ["music"]

    # Fork into project
    proj = tmp_path / "proj"
    proj.mkdir()
    forked = fork_department("music", str(proj), str(depts))
    assert forked["status"] == "success"
    fork_dir = proj / "departments" / "music"
    assert (fork_dir / "DEPARTMENT.md").is_file()

    # Diff before edits -> no changes
    d0 = diff_department(str(fork_dir), str(depts))
    assert d0["has_changes"] is False

    # No-op checkin
    noop = checkin_department(str(fork_dir), str(depts), reason="nothing")
    assert noop["status"] == "noop"

    # Modify + add file in fork
    (fork_dir / "DEPARTMENT.md").write_text("# Music v2\n", encoding="utf-8")
    (fork_dir / "helper.py").write_text("def tune(): return 1\n", encoding="utf-8")

    d1 = diff_department(str(fork_dir), str(depts))
    assert d1["has_changes"] is True
    assert d1["files_modified"] == ["DEPARTMENT.md"]
    assert d1["files_added"] == ["helper.py"]
    assert "+# Music v2" in d1["diff"]

    # Checkin promotes changes + archives snapshot in .history + writes changelog
    res = checkin_department(str(fork_dir), str(depts), reason="Added helper")
    assert res["status"] == "success"
    assert res["action"] == "updated"
    assert (music / "DEPARTMENT.md").read_text(encoding="utf-8") == "# Music v2\n"
    assert (music / "helper.py").is_file()
    hist_entries = os.listdir(music / ".history")
    assert len(hist_entries) == 1
    assert (music / ".history" / hist_entries[0] / "DEPARTMENT.md").read_text(encoding="utf-8") == "# Music\n"
    clog = json.loads((music / "changelog.json").read_text(encoding="utf-8"))
    assert len(clog) == 1
    assert clog[0]["reason"] == "Added helper"


def test_dept_checkin_blocks_on_failing_doctor(tmp_path):
    depts = tmp_path / "Departments"
    local = tmp_path / "mydept"
    local.mkdir()
    (local / "doctor.py").write_text("import sys; sys.exit(1)\n", encoding="utf-8")

    blocked = checkin_department(str(local), str(depts), reason="bad env")
    assert blocked["status"] == "error"
    assert not (depts / "mydept").exists()

    # Bypass with skip_doctor=True
    ok = checkin_department(str(local), str(depts), reason="force", skip_doctor=True)
    assert ok["status"] == "success"
    assert ok["action"] == "registered"
