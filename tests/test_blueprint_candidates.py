"""Tests for blueprint candidate detection (3-tier scoring, dampening, CLI)."""

import json
import os
import textwrap

import pytest

from cartograph.blueprint_candidates import (
    find_blueprint_candidates,
    format_candidates_table,
)
from cartograph.engine import Cartograph


def _install_widget(project, widget_id, language="python", version="1.0.0"):
    dir_name = widget_id.replace("-", "_") if language == "python" else widget_id
    wdir = project / "cg" / dir_name
    (wdir / "src").mkdir(parents=True, exist_ok=True)
    manifest = {
        "meta": {"id": widget_id, "version": version, "domain": "backend"},
        "tech_stack": {"language": language},
    }
    (wdir / "widget.json").write_text(json.dumps(manifest), encoding="utf-8")
    return wdir


def _install_blueprint(project, bp_id, deps, language="python", version="0.1.0"):
    dir_name = bp_id.replace("-", "_")
    bp_dir = project / "cg" / dir_name
    (bp_dir / "src").mkdir(parents=True, exist_ok=True)
    manifest = {
        "id": bp_id,
        "language": language,
        "version": version,
        "dependencies": deps,
    }
    (bp_dir / "blueprint.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bp_dir


def _write_file(project, relpath, content):
    full = project / relpath
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(textwrap.dedent(content), encoding="utf-8")
    return full


def test_empty_project_returns_no_candidates(tmp_path):
    res = find_blueprint_candidates(str(tmp_path))
    assert res["status"] == "success"
    assert res["installed_widgets"] == 0
    assert res["candidates"] == []


def test_three_tier_scoring_order(tmp_path):
    """Scope-level co-usage > cohesive facade module > repeated tuple."""
    for wid in (
        "backend-a-python",
        "backend-b-python",
        "backend-c-python",
        "backend-d-python",
    ):
        _install_widget(tmp_path, wid)

    # (a, b): scope-level co-usage inside a cohesive facade module -> 3.0 + 2.0 = 5.0
    _write_file(
        tmp_path,
        "app_logic/auth.py",
        """
        def login():
            from cg.backend_a_python.src.a import run_a
            from cg.backend_b_python.src.b import run_b
            return run_a(), run_b()
        """,
    )

    # (c, d): cohesive facade module at module scope only -> 2.0
    _write_file(
        tmp_path,
        "app_logic/billing.py",
        """
        from cg.backend_c_python.src.c import run_c
        from cg.backend_d_python.src.d import run_d
        """,
    )

    res = find_blueprint_candidates(str(tmp_path))
    cands = res["candidates"]
    assert len(cands) == 2
    assert cands[0]["widgets"] == ["backend-a-python", "backend-b-python"]
    assert cands[0]["score"] == 5.0
    assert cands[0]["scopes"] == ["app_logic/auth.py::login"]
    assert cands[1]["widgets"] == ["backend-c-python", "backend-d-python"]
    assert cands[1]["score"] == 2.0
    assert cands[1]["scopes"] == []


def test_repeated_tuple_across_files_boosts_score(tmp_path):
    for wid in ("backend-a-python", "backend-b-python"):
        _install_widget(tmp_path, wid)

    _write_file(
        tmp_path,
        "svc/one.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        """,
    )
    _write_file(
        tmp_path,
        "svc/two.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        """,
    )

    res = find_blueprint_candidates(str(tmp_path))
    assert len(res["candidates"]) == 1
    cand = res["candidates"][0]
    # 2 cohesive files (4.0) + repeated across 2 files (1.2 * 1 = 1.2) = 5.2
    assert cand["score"] == 5.2
    assert cand["file_count"] == 2
    assert cand["files"] == ["svc/one.py", "svc/two.py"]


def test_entry_point_dampening(tmp_path):
    for wid in (
        "backend-a-python",
        "backend-b-python",
        "backend-c-python",
        "backend-d-python",
    ):
        _install_widget(tmp_path, wid)

    # Normal cohesive module: 2.0
    _write_file(
        tmp_path,
        "svc/worker.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        """,
    )
    # Entry-point basename cli.py: 2.0 * 0.25 = 0.5
    _write_file(
        tmp_path,
        "cli.py",
        """
        from cg.backend_c_python.src.c import c
        from cg.backend_d_python.src.d import d
        """,
    )

    res = find_blueprint_candidates(str(tmp_path))
    by_tuple = {tuple(c["widgets"]): c["score"] for c in res["candidates"]}
    assert by_tuple[("backend-a-python", "backend-b-python")] == 2.0
    assert by_tuple[("backend-c-python", "backend-d-python")] == 0.5


def test_hub_file_with_six_module_widgets_is_dampened(tmp_path):
    wids = [f"backend-w{i}-python" for i in range(6)]
    for wid in wids:
        _install_widget(tmp_path, wid)

    # 6 distinct widgets imported at module scope -> hub, not cohesive facade
    imports = "\n".join(
        f"from cg.backend_w{i}_python.src.m import fn{i}" for i in range(6)
    )
    _write_file(tmp_path, "svc/mega_hub.py", imports + "\n")

    res = find_blueprint_candidates(str(tmp_path))
    # Pure hub with no scope co-usage and no other files is suppressed (score 0)
    assert res["candidates"] == []


def test_maximal_tuple_consolidation(tmp_path):
    for wid in (
        "backend-a-python",
        "backend-b-python",
        "backend-c-python",
    ):
        _install_widget(tmp_path, wid)

    # Single file uses (a, b, c) together: sub-pairs (a, b) must not appear.
    _write_file(
        tmp_path,
        "svc/auth.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        from cg.backend_c_python.src.c import c
        """,
    )

    res = find_blueprint_candidates(str(tmp_path))
    assert len(res["candidates"]) == 1
    assert res["candidates"][0]["widgets"] == [
        "backend-a-python",
        "backend-b-python",
        "backend-c-python",
    ]

    # Now add a second file using only (a, b): (a, b) has extra file support
    # so both (a, b) and (a, b, c) should appear!
    _write_file(
        tmp_path,
        "svc/other.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        """,
    )

    res2 = find_blueprint_candidates(str(tmp_path))
    tuples = [c["widgets"] for c in res2["candidates"]]
    assert ["backend-a-python", "backend-b-python"] in tuples
    assert ["backend-a-python", "backend-b-python", "backend-c-python"] in tuples


def test_excludes_test_files(tmp_path):
    for wid in ("backend-a-python", "backend-b-python"):
        _install_widget(tmp_path, wid)

    _write_file(
        tmp_path,
        "tests/test_flow.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        """,
    )
    _write_file(
        tmp_path,
        "svc/test_helper.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        """,
    )
    _write_file(
        tmp_path,
        "svc/flow_test.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        """,
    )

    res = find_blueprint_candidates(str(tmp_path))
    assert res["candidates"] == []


def test_excludes_already_covered_blueprint_tuples(tmp_path):
    for wid in ("backend-a-python", "backend-b-python", "backend-c-python"):
        _install_widget(tmp_path, wid)

    _install_blueprint(
        tmp_path,
        "bp-ab-python",
        deps=[
            {"id": "backend-a-python", "version": "1.0.0"},
            {"id": "backend-b-python", "version": "1.0.0"},
        ],
    )

    _write_file(
        tmp_path,
        "svc/one.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        """,
    )
    _write_file(
        tmp_path,
        "svc/two.py",
        """
        from cg.backend_b_python.src.b import b
        from cg.backend_c_python.src.c import c
        """,
    )

    res = find_blueprint_candidates(str(tmp_path))
    tuples = [c["widgets"] for c in res["candidates"]]
    assert ["backend-a-python", "backend-b-python"] not in tuples
    assert tuples == [["backend-b-python", "backend-c-python"]]


def test_filters_language_min_widgets_and_limit(tmp_path):
    for wid in ("backend-a-python", "backend-b-python", "backend-c-python"):
        _install_widget(tmp_path, wid, language="python")
    for wid in ("ui-x-javascript", "ui-y-javascript"):
        _install_widget(tmp_path, wid, language="javascript")

    _write_file(
        tmp_path,
        "svc/py_mod.py",
        """
        from cg.backend_a_python.src.a import a
        from cg.backend_b_python.src.b import b
        from cg.backend_c_python.src.c import c
        """,
    )
    _write_file(
        tmp_path,
        "web/view.js",
        """
        import { x } from '../cg/ui-x-javascript/src/x.js';
        import { y } from '../cg/ui-y-javascript/src/y.js';
        """,
    )

    res_py = find_blueprint_candidates(str(tmp_path), language="python")
    assert all(c["language"] == "python" for c in res_py["candidates"])
    assert len(res_py["candidates"]) == 1

    res_min3 = find_blueprint_candidates(str(tmp_path), min_widgets=3)
    assert len(res_min3["candidates"]) == 1
    assert len(res_min3["candidates"][0]["widgets"]) == 3

    res_lim = find_blueprint_candidates(str(tmp_path), limit=1)
    assert len(res_lim["candidates"]) == 1


def test_engine_and_table_formatting(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()

    for wid in ("backend-a-python", "backend-b-python"):
        _install_widget(proj, wid)
    _write_file(
        proj,
        "svc/auth.py",
        """
        def run():
            from cg.backend_a_python.src.a import a
            from cg.backend_b_python.src.b import b
            return a(), b()
        """,
    )

    carto = Cartograph(library_path=str(lib))
    res = carto.blueprint_candidates(str(proj))
    assert res["status"] == "success"
    assert len(res["candidates"]) == 1

    table = format_candidates_table(res)
    assert "backend-a-python" in table
    assert "backend-b-python" in table
    assert "#1" in table
    assert "\u2014" not in table


def test_cli_blueprint_candidates_json_and_human(tmp_path, capsys, monkeypatch):
    from cartograph import cli as cli_mod

    lib = tmp_path / "lib"
    lib.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()

    for wid in ("backend-a-python", "backend-b-python"):
        _install_widget(proj, wid)
    _write_file(
        proj,
        "svc/auth.py",
        """
        def run():
            from cg.backend_a_python.src.a import a
            from cg.backend_b_python.src.b import b
            return a(), b()
        """,
    )

    monkeypatch.setattr(cli_mod, "_carto", lambda: Cartograph(library_path=str(lib)))

    # --json mode
    monkeypatch.setattr(
        "sys.argv",
        ["cartograph", "blueprint", "candidates", "--target", str(proj), "--json"],
    )
    cli_mod.main()
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["status"] == "success"
    assert data["installed_widgets"] == 2
    assert len(data["candidates"]) == 1
    assert data["candidates"][0]["widgets"] == ["backend-a-python", "backend-b-python"]

    # Human-readable mode
    monkeypatch.setattr(
        "sys.argv",
        ["cartograph", "blueprint", "candidates", "--target", str(proj)],
    )
    cli_mod.main()
    captured_human = capsys.readouterr()
    assert "Blueprint candidates" in captured_human.out
    assert "backend-a-python" in captured_human.out
    assert "\u2014" not in captured_human.out
