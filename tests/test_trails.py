"""Unit and CLI integration tests for local cross-project widget trails."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys

import pytest

from cartograph.trails import (
    auto_link_if_active,
    begin_trail,
    end_trail,
    erase_trails,
    link_widget,
    open_trail,
    prior_for_search,
    prior_use_for,
    search_trails,
    trail_status,
    trails_store_paths,
    unlink_widget,
)


def _cli_env(tmp_library: str, tmp_path) -> dict[str, str]:
    env = dict(os.environ)
    env["WIDGET_LIBRARY_PATH"] = tmp_library
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg-data")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg-config")
    env["CARTOGRAPH_TRAILS"] = str(tmp_path / "trails-state")
    repo_root = os.path.dirname(os.path.dirname(__file__))
    repo_src = os.path.join(repo_root, "src")
    env["PYTHONPATH"] = os.pathsep.join([repo_src, repo_root, env.get("PYTHONPATH", "")])
    return env


def _run_cli(args: list[str], env: dict[str, str], cwd: str) -> tuple[int, dict, str]:
    cmd = [sys.executable, "-m", "cartograph"] + args
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=cwd,
        timeout=60,
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        pytest.fail(f"Non-JSON stdout ({exc}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return proc.returncode, payload, proc.stderr


@pytest.fixture
def tmp_library(fixture_library, tmp_path):
    dst = tmp_path / "Widget_Library"
    shutil.copytree(fixture_library, dst)
    return str(dst)


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    monkeypatch.setattr("cartograph.config._config_path", lambda: str(cfg))
    return cfg


# ---------------------------------------------------------------------------
# Storage & path isolation
# ---------------------------------------------------------------------------

def test_trails_store_paths_dir_and_jsonl_override(tmp_path, monkeypatch):
    monkeypatch.setenv("CARTOGRAPH_TRAILS", str(tmp_path / "my-trails"))
    t_path, w_path, l_path = trails_store_paths()
    assert t_path == os.path.join(str(tmp_path / "my-trails"), "trails.jsonl")
    assert w_path == os.path.join(str(tmp_path / "my-trails"), "walks.json")
    assert l_path == os.path.join(str(tmp_path / "my-trails"), ".trails.lock")

    jsonl = str(tmp_path / "custom.jsonl")
    monkeypatch.setenv("CARTOGRAPH_TRAILS", jsonl)
    t_path, w_path, l_path = trails_store_paths()
    assert t_path == jsonl
    assert w_path == jsonl + ".walks.json"
    assert l_path == jsonl + ".lock"


# ---------------------------------------------------------------------------
# Core trail lifecycle
# ---------------------------------------------------------------------------

def test_begin_link_status_end_and_search(tmp_path):
    repo_a = str(tmp_path / "repo-a")
    repo_b = str(tmp_path / "repo-b")
    os.makedirs(repo_a)
    os.makedirs(repo_b)

    started = begin_trail("Build JWT auth API", project_root=repo_a)
    assert started["status"] == "success"
    tid = started["trail"]["id"]
    assert tid.startswith("build-jwt-auth-api-")
    assert started["similar_trails"] == []

    # Second begin in the same repo must fail naming active trail and end options
    conflict = begin_trail("Another task", project_root=repo_a)
    assert "error" in conflict
    assert tid in conflict["error"]
    assert "trail end" in conflict["error"]
    assert "--pause" in conflict["error"]
    assert "--abandon" in conflict["error"]
    assert conflict["active_trail_id"] == tid

    # Linking a widget stages it
    linked = link_widget("auth-middleware", note="JWT verification", version="1.0.0", project_root=repo_a)
    assert linked["status"] == "success"
    assert linked["widget"]["widget_id"] == "auth-middleware"
    assert linked["widget"]["note"] == "JWT verification"

    st = trail_status(project_root=repo_a)
    assert st["active"]["id"] == tid
    assert len(st["active"]["staged_links"]) == 1
    assert st["paused"] == []

    # Commit walk
    ended = end_trail(summary="Wired JWT auth middleware", project_root=repo_a)
    assert ended["status"] == "success"
    assert ended["action"] == "committed"
    assert ended["trail"]["walk_count"] == 1
    assert ended["trail"]["summary"] == "Wired JWT auth middleware"
    assert ended["warnings"] == []

    # Cross-project search from repo_b finds the committed trail
    found = search_trails("JWT auth", project_root=repo_b)
    assert found["status"] == "success"
    assert found["count"] == 1
    row = found["trails"][0]
    assert row["id"] == tid
    assert row["walk_count"] == 1
    assert row["summary"] == "Wired JWT auth middleware"
    assert row["same_project"] is False
    assert [w["widget_id"] for w in row["widgets"]] == ["auth-middleware"]

    # New begin with similar intent surfaces similar_trails
    started_b = begin_trail("JWT authentication service", project_root=repo_b)
    assert started_b["status"] == "success"
    assert any(t["id"] == tid for t in started_b["similar_trails"])


def test_begin_from_seeds_widgets(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    b1 = begin_trail("HTTP scraper", project_root=repo)
    tid1 = b1["trail"]["id"]
    link_widget("http-client", version="1.2.0", note="GET requests", project_root=repo)
    end_trail(project_root=repo)

    b2 = begin_trail("JSON scraper", from_id=tid1, project_root=repo)
    assert b2["status"] == "success"
    assert b2["trail"]["seeded_from"] == tid1
    assert [w["widget_id"] for w in b2["trail"]["widgets"]] == ["http-client"]

    # Missing --from id fails cleanly
    end_trail(abandon=True, project_root=repo)
    bad = begin_trail("Missing seed", from_id="nonexistent-1234", project_root=repo)
    assert "error" in bad


def test_end_drops_empty_new_trail(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    started = begin_trail("Empty experiment", project_root=repo)
    tid = started["trail"]["id"]

    ended = end_trail(project_root=repo)
    assert ended["status"] == "success"
    assert ended["action"] == "dropped"
    assert ended["trail_id"] == tid
    assert ended["warnings"]

    # Not indexed in search
    found = search_trails("Empty experiment", project_root=repo)
    assert found["count"] == 0


def test_zero_edit_walk_on_existing_trail_emits_warning(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    b = begin_trail("API service", project_root=repo)
    tid = b["trail"]["id"]
    link_widget("http-client", version="1.2.0", project_root=repo)
    end_trail(project_root=repo)

    # Re-open and end with zero edits
    opened = open_trail(tid, project_root=repo)
    assert opened["status"] == "success"
    ended = end_trail(project_root=repo)
    assert ended["status"] == "success"
    assert ended["action"] == "committed"
    assert ended["trail"]["walk_count"] == 2
    assert len(ended["warnings"]) == 1
    assert "trail link" in ended["warnings"][0]


def test_unlink_prunes_on_end_and_abandon_preserves_committed(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    b = begin_trail("Parser pipeline", project_root=repo)
    tid = b["trail"]["id"]
    link_widget("http-client", version="1.2.0", project_root=repo)
    link_widget("json-parser", version="1.0.0", project_root=repo)
    end_trail(project_root=repo)

    # Open, unlink json-parser, then abandon -> committed trail untouched
    open_trail(tid, project_root=repo)
    un = unlink_widget("json-parser", project_root=repo)
    assert un["status"] == "success"
    assert un["staged_unlinks"] == ["json-parser"]
    ab = end_trail(abandon=True, project_root=repo)
    assert ab["action"] == "abandoned"

    found = search_trails("Parser pipeline", project_root=repo)
    assert [w["widget_id"] for w in found["trails"][0]["widgets"]] == ["http-client", "json-parser"]

    # Open, unlink json-parser, commit -> pruned
    open_trail(tid, project_root=repo)
    unlink_widget("json-parser", project_root=repo)
    committed = end_trail(project_root=repo)
    assert [w["widget_id"] for w in committed["trail"]["widgets"]] == ["http-client"]


def test_fork_leaves_original_untouched(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    b = begin_trail("Base auth flow", project_root=repo)
    old_id = b["trail"]["id"]
    link_widget("auth-middleware", version="1.0.0", project_root=repo)
    end_trail(project_root=repo)

    open_trail(old_id, project_root=repo)
    link_widget("http-client", version="1.2.0", project_root=repo)
    forked = end_trail(fork_intent="OAuth proxy flow", summary="Added HTTP client", project_root=repo)
    assert forked["status"] == "success"
    assert forked["action"] == "forked"
    assert forked["forked_from"] == old_id
    new_trail = forked["trail"]
    assert new_trail["id"] != old_id
    assert new_trail["forked_from"] == old_id
    assert [w["widget_id"] for w in new_trail["widgets"]] == ["auth-middleware", "http-client"]

    # Original trail still has only auth-middleware and walk_count 1
    orig = search_trails("Base auth flow", project_root=repo)["trails"][0]
    assert orig["id"] == old_id
    assert orig["walk_count"] == 1
    assert [w["widget_id"] for w in orig["widgets"]] == ["auth-middleware"]


def test_pause_and_resume_new_trail_hidden_from_search(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    b = begin_trail("Paused feature work", project_root=repo)
    tid = b["trail"]["id"]
    link_widget("json-parser", version="1.0.0", note="parse payloads", project_root=repo)

    paused = end_trail(pause=True, project_root=repo)
    assert paused["status"] == "success"
    assert paused["action"] == "paused"

    # Repo is now free; status shows active=None and 1 paused trail
    st = trail_status(project_root=repo)
    assert st["active"] is None
    assert len(st["paused"]) == 1
    assert st["paused"][0]["id"] == tid

    # Paused brand-new trail stays out of trail search until committed
    assert search_trails("Paused feature work", project_root=repo)["count"] == 0

    # Resume with open_trail preserves staged edits
    resumed = open_trail(tid, project_root=repo)
    assert resumed["status"] == "success"
    assert resumed["resumed"] is True
    assert [w["widget_id"] for w in resumed["widgets"]] == ["json-parser"]

    # Commit makes it searchable
    committed = end_trail(project_root=repo)
    assert committed["action"] == "committed"
    assert search_trails("Paused feature work", project_root=repo)["count"] == 1


def test_end_mutually_exclusive_modes(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)
    begin_trail("Conflict modes", project_root=repo)

    err1 = end_trail(pause=True, abandon=True, project_root=repo)
    assert "error" in err1
    err2 = end_trail(fork_intent="New", pause=True, project_root=repo)
    assert "error" in err2


def test_erase_single_and_all(tmp_path):
    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    b1 = begin_trail("Trail one", project_root=repo)
    id1 = b1["trail"]["id"]
    link_widget("http-client", version="1.2.0", project_root=repo)
    end_trail(project_root=repo)

    b2 = begin_trail("Trail two", project_root=repo)
    id2 = b2["trail"]["id"]
    link_widget("json-parser", version="1.0.0", project_root=repo)
    end_trail(project_root=repo)

    assert "error" in erase_trails()
    assert "error" in erase_trails(trail_id=id1, everything=True)
    assert "error" in erase_trails(trail_id="no-such-trail")

    r1 = erase_trails(trail_id=id1)
    assert r1["status"] == "success"
    assert r1["removed"] == 1
    assert r1["kept"] == 1

    r_all = erase_trails(everything=True)
    assert r_all["status"] == "success"
    assert r_all["removed"] == 1
    assert r_all["kept"] == 0


# ---------------------------------------------------------------------------
# Search prior pool, inspect prior_use, and config trails toggle
# ---------------------------------------------------------------------------

def test_prior_for_search_and_prior_use_respect_config(tmp_path, isolated_config):
    from cartograph.config import get_value, set_value

    repo = str(tmp_path / "repo")
    os.makedirs(repo)

    b = begin_trail("Weather telemetry fetcher", project_root=repo)
    tid = b["trail"]["id"]
    link_widget("http-client", version="1.0.0", note="fetch weather endpoint", project_root=repo)
    end_trail(summary="Polls forecast API", project_root=repo)

    prior = prior_for_search(
        "weather",
        project_root=repo,
        library_versions={"http-client": "1.2.0"},
        registry_rows=[],
        prefixes=["cg"],
    )
    assert prior is not None
    assert prior["block"]["count"] == 1
    row = prior["block"]["widgets"][0]
    assert row["widget_id"] == "http-client"
    assert row["trail_id"] == tid
    assert row["version_status"] == "older"
    assert row["same_project"] is True

    pu = prior_use_for("http-client", project_root=repo)
    assert pu is not None
    assert pu["trail_id"] == tid
    assert pu["note"] == "fetch weather endpoint"

    # Disabling config trails turns off prior reads and auto-linking
    assert get_value("trails")[0] is True
    set_value("trails", "false")
    assert get_value("trails")[0] is False

    assert prior_for_search(
        "weather",
        project_root=repo,
        library_versions={"http-client": "1.2.0"},
        registry_rows=[],
        prefixes=["cg"],
    ) is None
    assert prior_use_for("http-client", project_root=repo) is None
    assert auto_link_if_active(action="install", widget_id="json-parser", project_root=repo) is None


# ---------------------------------------------------------------------------
# CLI end-to-end tests (JSON contract, open --install, trail install, auto-link)
# ---------------------------------------------------------------------------

def test_cli_open_status_annotation_install_and_autolink(tmp_library, tmp_path):
    env = _cli_env(tmp_library, tmp_path)
    repo_a = str(tmp_path / "proj-a")
    repo_b = str(tmp_path / "proj-b")
    os.makedirs(repo_a)
    os.makedirs(repo_b)

    # 1. Begin trail in repo_a
    rc, started, _ = _run_cli(["trail", "begin", "Backend API toolkit"], env, repo_a)
    assert rc == 0
    tid = started["trail"]["id"]

    # 2. Auto-link on install
    rc, inst1, _ = _run_cli(["install", "http-client"], env, repo_a)
    assert rc == 0
    assert inst1["trail"]["linked"] is True
    assert inst1["trail"]["trail_id"] == tid
    assert inst1["trail"]["action"] == "install"

    rc, inst2, _ = _run_cli(["install", "json-parser"], env, repo_a)
    assert rc == 0
    assert inst2["trail"]["linked"] is True

    # 3. Auto-link on create
    rc, created, _ = _run_cli(
        ["create", "backend-helper-python", "--language", "python", "--domain", "backend", "--name", "Helper"],
        env,
        repo_a,
    )
    assert rc == 0
    assert created["trail"]["linked"] is True
    assert created["trail"]["action"] == "create"

    # Unlink created widget before committing so repo_b tests library widgets
    rc, unlinked, _ = _run_cli(["trail", "unlink", "backend-helper-python"], env, repo_a)
    assert rc == 0

    # 4. End (commit) trail
    rc, ended, _ = _run_cli(["trail", "end", "--summary", "HTTP + JSON stack"], env, repo_a)
    assert rc == 0
    assert ended["action"] == "committed"

    # 5. In repo_b, install json-parser at an older version (simulate outdated)
    rc, _, _ = _run_cli(["install", "json-parser"], env, repo_b)
    assert rc == 0
    from cartograph.engine import find_installed_widget_dir
    jp_dir = find_installed_widget_dir(os.path.join(repo_b, "cg"), "json-parser")
    assert jp_dir is not None
    # Downgrade installed manifest version to 0.5.0 to test 'outdated' annotation
    jp_manifest = os.path.join(jp_dir, "widget.json")
    with open(jp_manifest, encoding="utf-8") as f:
        data = json.load(f)
    data["meta"]["version"] = "0.5.0"
    with open(jp_manifest, "w", encoding="utf-8") as f:
        json.dump(data, f)

    # 6. Open trail in repo_b: http-client=missing, json-parser=outdated
    rc, opened, _ = _run_cli(["trail", "open", tid], env, repo_b)
    assert rc == 0
    by_wid = {w["widget_id"]: w for w in opened["widgets"]}
    assert by_wid["http-client"]["status"] == "missing"
    assert by_wid["json-parser"]["status"] == "outdated"
    assert by_wid["json-parser"]["installed_version"] == "0.5.0"
    assert by_wid["json-parser"]["library_version"] == "1.0.0"

    # 7. `trail install` installs missing (http-client) and skips already-installed (json-parser)
    rc, tinst, _ = _run_cli(["trail", "install"], env, repo_b)
    assert rc == 0
    assert tinst["status"] == "success"
    assert [w["widget_id"] for w in tinst["installed"]] == ["http-client"]
    assert [w["widget_id"] for w in tinst["skipped"]] == ["json-parser"]
    from cartograph.engine import find_installed_widget_dir
    assert find_installed_widget_dir(os.path.join(repo_b, "cg"), "http-client") is not None

    # 8. `upgrade` auto-links to active trail
    rc, upg, _ = _run_cli(["upgrade", "json-parser"], env, repo_b)
    assert rc == 0
    assert upg["trail"]["linked"] is True
    assert upg["trail"]["action"] == "upgrade"

    # 9. Opening a different trail while one is active fails with non-zero exit
    rc, err_payload, _ = _run_cli(["trail", "begin", "Conflicting trail"], env, repo_b)
    assert rc != 0
    assert tid in err_payload["error"]

    # 10. Search surfaces prior pool and inspect surfaces prior_use; --no-trails omits prior
    rc, s_with, _ = _run_cli(["search", "Backend API", "--local-only"], env, repo_b)
    assert rc == 0
    assert "prior" in s_with
    assert list(s_with.keys())[0] == "prior"

    rc, s_without, _ = _run_cli(["search", "Backend API", "--local-only", "--no-trails"], env, repo_b)
    assert rc == 0
    assert "prior" not in s_without

    rc, insp, _ = _run_cli(["inspect", "http-client"], env, repo_b)
    assert rc == 0
    assert insp["prior_use"]["trail_id"] == tid


def test_cli_open_with_install_flag(tmp_library, tmp_path):
    env = _cli_env(tmp_library, tmp_path)
    repo_a = str(tmp_path / "proj-a")
    repo_b = str(tmp_path / "proj-b")
    os.makedirs(repo_a)
    os.makedirs(repo_b)

    rc, started, _ = _run_cli(["trail", "begin", "Quick auth setup"], env, repo_a)
    assert rc == 0
    tid = started["trail"]["id"]
    rc, _, _ = _run_cli(["install", "auth-middleware"], env, repo_a)
    assert rc == 0
    rc, _, _ = _run_cli(["trail", "end"], env, repo_a)
    assert rc == 0

    rc, opened, _ = _run_cli(["trail", "open", tid, "--install"], env, repo_b)
    assert rc == 0
    assert [w["widget_id"] for w in opened["install_results"]["installed"]] == ["auth-middleware"]
    assert opened["widgets"][0]["status"] == "installed"
    from cartograph.engine import find_installed_widget_dir
    assert find_installed_widget_dir(os.path.join(repo_b, "cg"), "auth-middleware") is not None


def test_cli_checkin_autolinks_active_trail(tmp_path, monkeypatch, capsys):
    from cartograph.cli import cmd_checkin
    from types import SimpleNamespace

    repo = tmp_path / "proj-checkin"
    wdir = repo / "cg" / "json_parser"
    wdir.mkdir(parents=True)
    (wdir / "widget.json").write_text(
        json.dumps({"meta": {"id": "json-parser", "version": "1.0.0"}, "tech_stack": {"language": "python"}}),
        encoding="utf-8",
    )

    started = begin_trail("Improve JSON parser", project_root=str(repo))
    assert started["status"] == "success"
    tid = started["trail"]["id"]

    class _FakeCarto:
        def checkin(self, **_kwargs):
            return {
                "status": "success",
                "action": "updated",
                "id": "json-parser",
                "new_version": "1.0.1",
            }

    monkeypatch.chdir(repo)
    monkeypatch.setattr("cartograph.cli._carto", lambda: _FakeCarto())
    monkeypatch.setattr("cartograph.cli._preflight_from_path", lambda _p: None)
    monkeypatch.setattr("cartograph.cli._resolve_module_ref", lambda *_a, **_kw: SimpleNamespace(
        ok=True, is_cloud=False, path=str(wdir), id="json-parser", error=None,
    ))

    cmd_checkin(argparse.Namespace(
        lib=False,
        widget_id=None,
        path=str(wdir),
        reason="minor polish",
        bump="patch",
        override_warnings=False,
        override_reason=None,
        publish=False,
        no_publish=True,
    ))
    checked = json.loads(capsys.readouterr().out)
    assert checked["trail"]["linked"] is True
    assert checked["trail"]["trail_id"] == tid
    assert checked["trail"]["action"] == "checkin"

    st = trail_status(project_root=str(repo))
    assert [w["widget_id"] for w in st["active"]["staged_links"]] == ["json-parser"]
    assert st["active"]["staged_links"][0]["version"] == "1.0.1"


def test_project_trails_manifest_lifecycle_and_status_closed(tmp_path):
    from cartograph.trails import project_trails_path

    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()

    manifest_a = proj_a / ".cartograph" / "trails.json"
    manifest_b = proj_b / ".cartograph" / "trails.json"
    assert not manifest_a.exists()

    # Before any trail, trail_status reports empty closed list and no project_file
    st0 = trail_status(project_root=str(proj_a))
    assert st0["active"] is None
    assert st0["paused"] == []
    assert st0["closed"] == []
    assert st0["project_file"] is None

    # Begin writes .cartograph/trails.json with active trail
    started = begin_trail("Webhook ingestion", project_root=str(proj_a))
    tid = started["trail"]["id"]
    assert manifest_a.is_file()
    data = json.loads(manifest_a.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["active"]["id"] == tid
    assert data["paused"] == []
    assert data["closed"] == []

    # Link updates staged widgets in manifest
    link_widget("backend-hmac-python", note="verify signatures", project_root=str(proj_a))
    link_widget("data-retry-python", project_root=str(proj_a))
    unlink_widget("data-retry-python", project_root=str(proj_a))
    data = json.loads(manifest_a.read_text(encoding="utf-8"))
    assert [w["widget_id"] for w in data["active"]["widgets"]] == ["backend-hmac-python"]

    # Pause moves trail from active to paused
    end_trail(pause=True, project_root=str(proj_a))
    data = json.loads(manifest_a.read_text(encoding="utf-8"))
    assert data["active"] is None
    assert [w["id"] for w in data["paused"]] == [tid]
    assert data["closed"] == []

    # Resume and commit moves trail from active to closed
    open_trail(tid, project_root=str(proj_a))
    end_trail(summary="shipped webhook handler", project_root=str(proj_a))
    data = json.loads(manifest_a.read_text(encoding="utf-8"))
    assert data["active"] is None
    assert data["paused"] == []
    assert len(data["closed"]) == 1
    assert data["closed"][0]["id"] == tid
    assert data["closed"][0]["summary"] == "shipped webhook handler"
    assert [w["widget_id"] for w in data["closed"][0]["widgets"]] == ["backend-hmac-python"]
    assert data["closed"][0]["closed_at"]

    # trail_status mirrors closed list and reports project_file
    st_a = trail_status(project_root=str(proj_a))
    assert st_a["project_file"] == project_trails_path(str(proj_a))
    assert [c["id"] for c in st_a["closed"]] == [tid]

    # Project B does not see Project A's closed trails until Project B walks one
    st_b = trail_status(project_root=str(proj_b))
    assert st_b["closed"] == []
    assert not manifest_b.exists()

    # Project B opens and forks the trail
    open_trail(tid, project_root=str(proj_b))
    link_widget("data-queue-python", project_root=str(proj_b))
    forked = end_trail(fork_intent="Queued webhook pipeline", project_root=str(proj_b))
    fork_id = forked["trail"]["id"]
    data_b = json.loads(manifest_b.read_text(encoding="utf-8"))
    assert data_b["active"] is None
    assert [c["id"] for c in data_b["closed"]] == [fork_id]
    assert data_b["closed"][0]["forked_from"] == tid

    # Project A open + abandon clears active without duplicating closed
    open_trail(tid, project_root=str(proj_a))
    end_trail(abandon=True, project_root=str(proj_a))
    data_a = json.loads(manifest_a.read_text(encoding="utf-8"))
    assert data_a["active"] is None
    assert [c["id"] for c in data_a["closed"]] == [tid]

    # Erase refreshes existing project manifest
    erase_trails(trail_id=tid, project_root=str(proj_a))
    data_a = json.loads(manifest_a.read_text(encoding="utf-8"))
    assert data_a["closed"] == []

    # Erase --all clears Project B's manifest too when invoked from Project B
    erase_trails(everything=True, project_root=str(proj_b))
    data_b = json.loads(manifest_b.read_text(encoding="utf-8"))
    assert data_b["closed"] == []
    assert data_b["active"] is None
    assert data_b["paused"] == []


def test_end_trail_detects_unlinked_used_widgets(tmp_path):
    proj = tmp_path / "proj-usage"
    for wid, pkg, mod in (
        ("infra-http-python", "infra_http_python", "client"),
        ("data-retry-python", "data_retry_python", "retry"),
    ):
        wdir = proj / "cg" / pkg
        (wdir / "src").mkdir(parents=True)
        (wdir / "src" / "__init__.py").write_text("", encoding="utf-8")
        (wdir / "src" / f"{mod}.py").write_text("def run(): pass\n", encoding="utf-8")
        (wdir / "widget.json").write_text(
            json.dumps({
                "meta": {"id": wid, "version": "1.0.0"},
                "tech_stack": {"language": "python"},
            }),
            encoding="utf-8",
        )
    (proj / "app.py").write_text(
        "from cg.infra_http_python.src.client import run\n"
        "from cg.data_retry_python.src.retry import run as r2\n",
        encoding="utf-8",
    )

    started = begin_trail("API sync worker", project_root=str(proj))
    tid = started["trail"]["id"]
    link_widget("infra-http-python", project_root=str(proj))

    res = end_trail(summary="initial sync", project_root=str(proj))
    assert res["status"] == "success"
    assert res["action"] == "committed"
    assert [w["widget_id"] for w in res["unlinked_widgets_in_use"]] == ["data-retry-python"]
    assert res["unlinked_widgets_in_use"][0]["files"] == ["app.py"]
    assert any("data-retry-python" in w for w in res["warnings"])

    # Linking the second widget clears the unlinked warning on next walk
    open_trail(tid, project_root=str(proj))
    link_widget("data-retry-python", project_root=str(proj))
    res2 = end_trail(summary="linked retry", project_root=str(proj))
    assert "unlinked_widgets_in_use" not in res2
    assert res2["warnings"] == []


def test_trail_blueprint_graduation_and_candidates_integration(tmp_path):
    from cartograph.blueprint_candidates import find_blueprint_candidates, format_candidates_table

    proj_1 = tmp_path / "proj-1"
    proj_2 = tmp_path / "proj-2"
    proj_1.mkdir()
    proj_2.mkdir()

    # Walk 1 (proj_1): below threshold
    s1 = begin_trail("Webhook billing stack", project_root=str(proj_1))
    tid = s1["trail"]["id"]
    link_widget("backend-hmac-python", project_root=str(proj_1))
    link_widget("data-queue-python", project_root=str(proj_1))
    e1 = end_trail(project_root=str(proj_1))
    assert "blueprint_candidate" not in e1

    # Walk 2 (proj_2): 2 walks, 2 projects -> still below min 3 walks
    open_trail(tid, project_root=str(proj_2))
    link_widget("backend-hmac-python", note="reused", project_root=str(proj_2))
    e2 = end_trail(project_root=str(proj_2))
    assert "blueprint_candidate" not in e2

    # Walk 3 (proj_1): 3 walks across 2 projects with 2 widgets -> graduates!
    open_trail(tid, project_root=str(proj_1))
    link_widget("data-queue-python", note="third walk", project_root=str(proj_1))
    e3 = end_trail(project_root=str(proj_1))
    assert "blueprint_candidate" in e3
    grad = e3["blueprint_candidate"]
    assert grad["trail_id"] == tid
    assert grad["walk_count"] == 3
    assert grad["project_count"] == 2
    assert grad["widgets"] == ["backend-hmac-python", "data-queue-python"]

    # find_blueprint_candidates surfaces trail_candidates and formats them
    cand_res = find_blueprint_candidates(str(proj_1), language="python")
    assert len(cand_res["trail_candidates"]) == 1
    assert cand_res["trail_candidates"][0]["trail_id"] == tid
    table = format_candidates_table(cand_res)
    assert "Trail-based blueprint candidates" in table
    assert tid in table

    # Installing a blueprint that covers both widgets suppresses the suggestion
    bp_dir = proj_1 / "cg" / "bp_webhook_billing_python"
    bp_dir.mkdir(parents=True)
    (bp_dir / "blueprint.json").write_text(
        json.dumps({
            "id": "bp-webhook-billing-python",
            "language": "python",
            "dependencies": [
                {"id": "backend-hmac-python"},
                {"id": "data-queue-python"},
            ],
        }),
        encoding="utf-8",
    )
    cand_res_after = find_blueprint_candidates(str(proj_1), language="python")
    assert cand_res_after["trail_candidates"] == []


def test_hydrate_closed_trails_from_project_manifest_on_fresh_machine(tmp_path, monkeypatch):
    proj = tmp_path / "cloned-repo"
    (proj / ".cartograph").mkdir(parents=True)
    manifest_payload = {
        "schema_version": 1,
        "active": None,
        "paused": [],
        "closed": [
            {
                "id": "oauth-refresh-flow-ab12",
                "intent": "OAuth login with refresh tokens",
                "walk_count": 2,
                "widgets": [
                    {
                        "widget_id": "security-jwt-python",
                        "version": "1.2.0",
                        "note": "sign tokens",
                        "added_at": "2026-12-01T00:00:00Z",
                        "last_action": "install",
                    },
                ],
                "summary": "working OAuth refresh flow",
                "forked_from": None,
                "closed_at": "2026-12-02T00:00:00Z",
            },
        ],
    }
    (proj / ".cartograph" / "trails.json").write_text(
        json.dumps(manifest_payload, indent=2),
        encoding="utf-8",
    )

    # Point CARTOGRAPH_TRAILS at a brand-new empty store (fresh machine)
    fresh_store = tmp_path / "fresh-machine-trails"
    monkeypatch.setenv("CARTOGRAPH_TRAILS", str(fresh_store))

    found = search_trails("OAuth refresh", project_root=str(proj))
    assert found["status"] == "success"
    assert found["count"] == 1
    assert found["trails"][0]["id"] == "oauth-refresh-flow-ab12"
    assert found["trails"][0]["walk_count"] == 2

    st = trail_status(project_root=str(proj))
    assert [c["id"] for c in st["closed"]] == ["oauth-refresh-flow-ab12"]

    opened = open_trail("oauth-refresh-flow-ab12", project_root=str(proj))
    assert opened["status"] == "success"
    assert opened["trail"]["id"] == "oauth-refresh-flow-ab12"
    assert [w["widget_id"] for w in opened["widgets"]] == ["security-jwt-python"]
