"""Machine-local cross-project widget trails.

A trail captures an intent and the set of widgets used to fulfill it across
one or more walks. Committed trails live in ``<data-dir>/.state/trails/trails.jsonl``
and in-progress/paused walks are staged in ``walks.json`` so ``--fork``,
``--pause``, and ``--abandon`` never mutate committed trails.

Nothing in this module is ever sent to a registry.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import tempfile
from datetime import datetime, timezone

from cg.data_jsonl_ledger_python.src.jsonl_ledger import append, forget, read

TRAILS_ENV = "CARTOGRAPH_TRAILS"
MAX_TRAILS = 2000
MAX_LINE_BYTES = 65536
MAX_INTENT = 300
MAX_NOTE = 300
MAX_SUMMARY = 600
PRIOR_LIMIT = 5
SIMILAR_LIMIT = 5
GIT_TIMEOUT_SECONDS = 2
LOCK_TIMEOUT_SECONDS = 30
AUTO_LINK_ACTIONS = frozenset({"install", "upgrade", "create", "checkin", "link"})
BLUEPRINT_GRADUATION_MIN_WALKS = 3
BLUEPRINT_GRADUATION_MIN_PROJECTS = 2
BLUEPRINT_GRADUATION_MIN_WIDGETS = 2


def trails_store_paths() -> tuple[str, str, str]:
    """Return ``(trails_jsonl_path, walks_json_path, lock_path)``.

    ``CARTOGRAPH_TRAILS``, when set, overrides the storage location. If it
    ends with ``.jsonl`` it is used as the committed-trails file path and
    sibling files hold walks and lock. Otherwise it is treated as the state
    directory. Default is ``<data-dir>/.state/trails``.
    """
    override = os.environ.get(TRAILS_ENV)
    if override:
        override = os.path.abspath(override)
        if override.endswith(".jsonl"):
            return (
                override,
                override + ".walks.json",
                override + ".lock",
            )
        return (
            os.path.join(override, "trails.jsonl"),
            os.path.join(override, "walks.json"),
            os.path.join(override, ".trails.lock"),
        )
    from .engine import _user_data_dir
    base = os.path.join(_user_data_dir(), ".state", "trails")
    return (
        os.path.join(base, "trails.jsonl"),
        os.path.join(base, "walks.json"),
        os.path.join(base, ".trails.lock"),
    )


def project_trails_path(project_root: str = ".") -> str:
    """Return the project-local trail manifest path ``<project_root>/.cartograph/trails.json``."""
    root = os.path.realpath(os.path.abspath(project_root))
    return os.path.join(root, ".cartograph", "trails.json")


def trails_enabled() -> bool:
    """Return whether trails recording and search reads are enabled."""
    from .config import get_value
    value, err = get_value("trails")
    if err:
        return True
    return bool(value)


def project_identity(project_root: str) -> dict:
    """Return path, origin remote, and project key for ``project_root``.

    The key is the origin URL with one trailing slash and a trailing
    ``.git`` removed. SSH and HTTPS URLs stay distinct. When git has no
    origin, the key is the real path.
    """
    path = os.path.realpath(os.path.abspath(project_root))
    remote = _git_origin(path)
    if remote:
        key = normalize_remote(remote)
    else:
        key = path
    return {
        "project_path": path,
        "project_remote": remote,
        "project_key": key,
    }


def normalize_remote(remote: str) -> str:
    """Strip surrounding space, one trailing slash, and a trailing ``.git``."""
    text = remote.strip()
    if text.endswith("/"):
        text = text[:-1]
    if text.endswith(".git"):
        text = text[:-4]
    return text


def normalize_text(raw: str | None, *, field: str, max_len: int) -> str | None:
    """Collapse whitespace and enforce a length cap."""
    if raw is None:
        return None
    text = " ".join(str(raw).split())
    if not text:
        return None
    if len(text) > max_len:
        raise ValueError(f"{field} must be at most {max_len} characters")
    return text


def parse_widget_token(token: str) -> tuple[str, str | None]:
    """Return ``(canonical_id, owner)`` from a widget token."""
    from .engine import normalize_widget_id
    text = (token or "").strip()
    owner = None
    if text.startswith("@"):
        owner, _, text = text[1:].partition("/")
        owner = owner or None
    return normalize_widget_id(text), owner


def bare_id(widget_id: str, prefixes: list[str]) -> str:
    """Strip ``@owner/`` and the longest matching registry prefix."""
    base = widget_id.split("/", 1)[-1]
    if base.startswith("@"):
        base = base[1:]
    for prefix in sorted((p for p in prefixes if p), key=len, reverse=True):
        head = prefix + "-"
        if base.startswith(head):
            return base[len(head):]
    return base


def installed_widget_info(project_root: str, widget_id: str) -> tuple[bool, str | None]:
    """Return ``(is_installed, version)`` for ``widget_id`` under ``project_root/cg/``."""
    from .engine import DEFAULT_INSTALL_DIR, find_installed_widget_dir, python_dir_name
    root = os.path.abspath(project_root)
    cg_dir = os.path.join(root, DEFAULT_INSTALL_DIR)
    canonical, _owner = parse_widget_token(widget_id)
    prefixes = _prefixes()
    candidates = [canonical]
    stripped = bare_id(canonical, prefixes)
    if stripped and stripped not in candidates:
        candidates.append(stripped)

    manifest_path = None
    for cand in candidates:
        direct = os.path.join(cg_dir, python_dir_name(cand), "widget.json")
        if os.path.isfile(direct):
            manifest_path = direct
            break
        found = find_installed_widget_dir(cg_dir, cand)
        if found and os.path.isfile(os.path.join(found, "widget.json")):
            manifest_path = os.path.join(found, "widget.json")
            break
    if not manifest_path:
        return False, None
    try:
        with open(manifest_path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return True, "unknown"
    meta = data.get("meta") if isinstance(data, dict) else None
    if isinstance(meta, dict) and meta.get("version"):
        return True, str(meta["version"])
    if isinstance(data, dict) and data.get("version"):
        return True, str(data["version"])
    return True, "unknown"


def version_status(used: str | None, library_version: str | None) -> str:
    """Compare a recorded version with the copy in the local library."""
    if not library_version:
        return "unknown"
    try:
        from cg.infra_version_bump_policy_python.src.version_bump_policy import (
            compare_versions,
        )
        cmp = compare_versions(used or "", library_version)
    except Exception:
        return "unknown"
    if cmp == 0:
        return "current"
    if cmp < 0:
        return "older"
    return "ahead"


def annotate_trail_widgets(
    widgets: list[dict],
    *,
    project_root: str,
    library_versions: dict[str, str] | None = None,
) -> list[dict]:
    """Annotate trail widgets with current-project status (installed/outdated/missing)."""
    lib_versions = library_versions or {}
    prefixes = _prefixes()
    annotated = []
    for entry in widgets:
        wid = str(entry.get("widget_id") or "")
        bare = bare_id(wid, prefixes)
        lib_ver = lib_versions.get(bare) or lib_versions.get(wid)
        is_inst, inst_ver = installed_widget_info(project_root, wid)
        if not is_inst:
            status = "missing"
        else:
            target_ver = lib_ver or entry.get("version")
            status = "installed"
            if target_ver and inst_ver and inst_ver != "unknown":
                try:
                    from cg.infra_version_bump_policy_python.src.version_bump_policy import (
                        compare_versions,
                    )
                    if compare_versions(inst_ver, target_ver) < 0:
                        status = "outdated"
                except Exception:
                    pass
        annotated.append({
            "widget_id": wid,
            "version": entry.get("version") or "unknown",
            "note": entry.get("note"),
            "status": status,
            "installed_version": inst_ver,
            "library_version": lib_ver,
        })
    return annotated


# ---------------------------------------------------------------------------
# Core trail operations
# ---------------------------------------------------------------------------

def search_trails(
    query: str,
    *,
    project_root: str = ".",
    limit: int = 10,
) -> dict:
    """Search committed trails across all local projects using HybridBackend."""
    q = (query or "").strip()
    if not q:
        return {"error": "query is required"}
    if limit < 1:
        return {"error": "limit must be >= 1"}

    trails_path, _walks_path, lock_path = trails_store_paths()
    identity = project_identity(project_root)
    project_key = identity["project_key"]
    with _store_lock(lock_path):
        committed = _read_committed_trails(trails_path)
        committed = _hydrate_from_project_manifest(project_root, identity, trails_path, committed)
    if not committed:
        return {"status": "success", "query": q, "count": 0, "trails": []}

    hits = _score_trails(q, committed)

    # Sort: highest relevance score, then walk_count, then updated_at
    hits.sort(key=lambda item: item[0].get("updated_at") or "", reverse=True)
    hits.sort(key=lambda item: int(item[0].get("walk_count") or 0), reverse=True)
    hits.sort(key=lambda item: item[1], reverse=True)

    shown = hits[:limit]
    rows = [_format_trail_search_row(trail, score, project_key) for trail, score in shown]
    return {
        "status": "success",
        "query": q,
        "count": len(rows),
        "trails": rows,
    }


def begin_trail(
    intent: str,
    *,
    from_id: str | None = None,
    project_root: str = ".",
) -> dict:
    """Start a new staged walk in ``project_root``."""
    try:
        clean_intent = normalize_text(intent, field="intent", max_len=MAX_INTENT)
    except ValueError as exc:
        return {"error": str(exc)}
    if not clean_intent:
        return {"error": "intent is required"}

    identity = project_identity(project_root)
    project_key = identity["project_key"]
    trails_path, walks_path, lock_path = trails_store_paths()

    with _store_lock(lock_path):
        walks = _read_walks(walks_path)
        active = walks["active"].get(project_key)
        if active is not None:
            return _active_conflict_error(active["id"])

        committed = _read_committed_trails(trails_path)
        committed = _hydrate_from_project_manifest(project_root, identity, trails_path, committed)
        by_id = {t["id"]: t for t in committed if isinstance(t.get("id"), str)}
        existing_ids = set(by_id.keys())
        for w in walks["active"].values():
            if w.get("id"):
                existing_ids.add(w["id"])
        for plist in walks["paused"].values():
            for w in plist:
                if w.get("id"):
                    existing_ids.add(w["id"])

        base_widgets: list[dict] = []
        seeded_from: str | None = None
        if from_id:
            source = by_id.get(from_id)
            if source is None:
                return {"error": f"Source trail '{from_id}' not found."}
            seeded_from = from_id
            base_widgets = [dict(w) for w in source.get("widgets", [])]

        trail_id = _generate_trail_id(clean_intent, existing_ids)
        now = _now_text()
        walk = {
            "id": trail_id,
            "intent": clean_intent,
            "is_new": True,
            "seeded_from": seeded_from,
            "forked_from": None,
            "walk_count": 0,
            "summary": None,
            "base_widgets": base_widgets,
            "staged_links": [],
            "staged_unlinks": [],
            "project_key": project_key,
            "project_path": identity["project_path"],
            "project_remote": identity["project_remote"],
            "started_at": now,
            "updated_at": now,
        }
        walks["active"][project_key] = walk
        _write_walks(walks_path, walks)
        _sync_project_trails_file(project_root, project_key, walks, committed)

        similar_hits = _score_trails(clean_intent, committed)
        similar_hits.sort(key=lambda item: item[1], reverse=True)
        similar = [
            _format_trail_search_row(t, score, project_key)
            for t, score in similar_hits[:SIMILAR_LIMIT]
        ]

    return {
        "status": "success",
        "trail": _format_walk_view(walk),
        "similar_trails": similar,
    }


def open_trail(
    trail_id: str,
    *,
    project_root: str = ".",
    library_versions: dict[str, str] | None = None,
) -> dict:
    """Open a committed trail or resume a paused walk in ``project_root``."""
    tid = (trail_id or "").strip()
    if not tid:
        return {"error": "trail_id is required"}

    identity = project_identity(project_root)
    project_key = identity["project_key"]
    trails_path, walks_path, lock_path = trails_store_paths()

    with _store_lock(lock_path):
        walks = _read_walks(walks_path)
        active = walks["active"].get(project_key)
        if active is not None:
            if active["id"] != tid:
                return _active_conflict_error(active["id"])
            # Already active in this repo
            effective = _effective_widgets(active)
            annotated = annotate_trail_widgets(
                effective,
                project_root=project_root,
                library_versions=library_versions,
            )
            return {
                "status": "success",
                "resumed": False,
                "already_active": True,
                "trail": _format_open_trail_meta(active),
                "widgets": annotated,
            }

        # Check paused walks for this repo first
        paused_list = walks["paused"].get(project_key, [])
        paused_idx = next((i for i, w in enumerate(paused_list) if w.get("id") == tid), None)
        resumed = False
        if paused_idx is not None:
            walk = paused_list.pop(paused_idx)
            walk.pop("paused_at", None)
            walk["updated_at"] = _now_text()
            if not paused_list:
                walks["paused"].pop(project_key, None)
            walks["active"][project_key] = walk
            _write_walks(walks_path, walks)
            _sync_project_trails_file(
                project_root,
                project_key,
                walks,
                _read_committed_trails(trails_path),
            )
            resumed = True
        else:
            committed = _read_committed_trails(trails_path)
            committed = _hydrate_from_project_manifest(project_root, identity, trails_path, committed)
            target = next((t for t in committed if t.get("id") == tid), None)
            if target is None:
                return {"error": f"Trail '{tid}' not found."}
            now = _now_text()
            walk = {
                "id": target["id"],
                "intent": target["intent"],
                "is_new": False,
                "seeded_from": target.get("seeded_from"),
                "forked_from": target.get("forked_from"),
                "walk_count": int(target.get("walk_count") or 0),
                "summary": target.get("summary"),
                "base_widgets": [dict(w) for w in target.get("widgets", [])],
                "staged_links": [],
                "staged_unlinks": [],
                "project_key": project_key,
                "project_path": identity["project_path"],
                "project_remote": identity["project_remote"],
                "started_at": now,
                "updated_at": now,
            }
            walks["active"][project_key] = walk
            _write_walks(walks_path, walks)
            _sync_project_trails_file(project_root, project_key, walks, committed)

    effective = _effective_widgets(walk)
    annotated = annotate_trail_widgets(
        effective,
        project_root=project_root,
        library_versions=library_versions,
    )
    return {
        "status": "success",
        "resumed": resumed,
        "trail": _format_open_trail_meta(walk),
        "widgets": annotated,
    }


def get_trail_widgets_for_install(
    trail_id: str | None = None,
    *,
    project_root: str = ".",
) -> dict:
    """Resolve the trail ID and its effective widgets for ``trail install``."""
    identity = project_identity(project_root)
    project_key = identity["project_key"]
    trails_path, walks_path, lock_path = trails_store_paths()

    with _store_lock(lock_path):
        walks = _read_walks(walks_path)
        active = walks["active"].get(project_key)
        if not trail_id:
            if active is None:
                return {
                    "error": "No active trail in this repo. Pass a trail <id> or run "
                             "'cartograph trail open <id>' first."
                }
            return {
                "status": "success",
                "trail_id": active["id"],
                "widgets": _effective_widgets(active),
            }
        # Explicit trail_id: check active, paused for this repo, then committed
        if active is not None and active.get("id") == trail_id:
            return {
                "status": "success",
                "trail_id": active["id"],
                "widgets": _effective_widgets(active),
            }
        for w in walks["paused"].get(project_key, []):
            if w.get("id") == trail_id:
                return {
                    "status": "success",
                    "trail_id": w["id"],
                    "widgets": _effective_widgets(w),
                }
        committed = _read_committed_trails(trails_path)
        target = next((t for t in committed if t.get("id") == trail_id), None)
        if target is None:
            return {"error": f"Trail '{trail_id}' not found."}
        return {
            "status": "success",
            "trail_id": target["id"],
            "widgets": list(target.get("widgets", [])),
        }


def link_widget(
    widget_id: str,
    *,
    note: str | None = None,
    version: str | None = None,
    owner: str | None = None,
    action: str = "link",
    project_root: str = ".",
) -> dict:
    """Stage linking (or updating note/version of) a widget in the active walk."""
    canonical, parsed_owner = parse_widget_token(widget_id)
    if not canonical:
        return {"error": "widget_id is required"}
    try:
        clean_note = normalize_text(note, field="note", max_len=MAX_NOTE)
    except ValueError as exc:
        return {"error": str(exc)}

    owner_val = owner if owner is not None else parsed_owner
    if version is None:
        is_inst, inst_ver = installed_widget_info(project_root, canonical)
        version_val = inst_ver if is_inst and inst_ver else "unknown"
    else:
        version_val = version or "unknown"

    identity = project_identity(project_root)
    project_key = identity["project_key"]
    trails_path, walks_path, lock_path = trails_store_paths()

    with _store_lock(lock_path):
        walks = _read_walks(walks_path)
        active = walks["active"].get(project_key)
        if active is None:
            return {
                "error": "No active trail in this repo. Start one with "
                         "'cartograph trail begin \"<intent>\"' or 'cartograph trail open <id>'."
            }

        now = _now_text()
        # Remove from staged_unlinks if it was previously unlinked in this walk
        active["staged_unlinks"] = [
            wid for wid in active.get("staged_unlinks", [])
            if wid != canonical
        ]

        staged_links = active.setdefault("staged_links", [])
        existing = next((w for w in staged_links if w.get("widget_id") == canonical), None)
        base_match = next(
            (w for w in active.get("base_widgets", []) if w.get("widget_id") == canonical),
            None,
        )
        if existing is not None:
            if version_val != "unknown" or not existing.get("version"):
                existing["version"] = version_val
            if owner_val is not None:
                existing["owner"] = owner_val
            if clean_note is not None:
                existing["note"] = clean_note
            existing["last_action"] = action
            existing["updated_at"] = now
            entry = dict(existing)
        else:
            prev_note = base_match.get("note") if base_match else None
            prev_added = base_match.get("added_at") if base_match else now
            entry = {
                "widget_id": canonical,
                "owner": owner_val if owner_val is not None else (base_match.get("owner") if base_match else None),
                "version": version_val if version_val != "unknown" else (base_match.get("version", "unknown") if base_match else "unknown"),
                "note": clean_note if clean_note is not None else prev_note,
                "last_action": action,
                "added_at": prev_added,
                "updated_at": now,
            }
            staged_links.append(entry)

        active["updated_at"] = now
        _write_walks(walks_path, walks)
        _sync_project_trails_file(
            project_root,
            project_key,
            walks,
            _read_committed_trails(trails_path),
        )

    return {
        "status": "success",
        "trail_id": active["id"],
        "widget": {
            "widget_id": entry["widget_id"],
            "version": entry["version"],
            "note": entry["note"],
            "last_action": entry["last_action"],
            "added_at": entry["added_at"],
        },
    }


def auto_link_if_active(
    *,
    action: str,
    widget_id: str,
    project_root: str,
    version: str | None = None,
    owner: str | None = None,
) -> dict | None:
    """Auto-link a widget when trails are enabled and a trail is active in ``project_root``.

    Returns None when disabled or when no trail is active in this repo.
    Never raises: returns ``{"linked": False, "error": ...}`` on failure.
    """
    if not trails_enabled():
        return None
    if action not in AUTO_LINK_ACTIONS:
        return None
    try:
        identity = project_identity(project_root)
        project_key = identity["project_key"]
        _trails_path, walks_path, lock_path = trails_store_paths()
        if not os.path.isfile(walks_path):
            return None
        with _store_lock(lock_path):
            walks = _read_walks(walks_path)
            if project_key not in walks["active"]:
                return None
        res = link_widget(
            widget_id,
            version=version,
            owner=owner,
            action=action,
            project_root=project_root,
        )
        if "error" in res:
            return {"linked": False, "error": res["error"]}
        return {
            "linked": True,
            "trail_id": res["trail_id"],
            "widget_id": res["widget"]["widget_id"],
            "action": action,
        }
    except Exception as exc:
        return {"linked": False, "error": str(exc)}


def unlink_widget(
    widget_id: str,
    *,
    project_root: str = ".",
) -> dict:
    """Stage removal of a widget from the active walk (pruned on trail end)."""
    canonical, _owner = parse_widget_token(widget_id)
    if not canonical:
        return {"error": "widget_id is required"}

    identity = project_identity(project_root)
    project_key = identity["project_key"]
    trails_path, walks_path, lock_path = trails_store_paths()

    with _store_lock(lock_path):
        walks = _read_walks(walks_path)
        active = walks["active"].get(project_key)
        if active is None:
            return {
                "error": "No active trail in this repo. Start one with "
                         "'cartograph trail begin \"<intent>\"' or 'cartograph trail open <id>'."
            }

        effective_ids = {w["widget_id"] for w in _effective_widgets(active)}
        if canonical not in effective_ids:
            return {"error": f"Widget '{canonical}' is not linked in active trail '{active['id']}'."}

        active["staged_links"] = [
            w for w in active.get("staged_links", [])
            if w.get("widget_id") != canonical
        ]
        staged_unlinks = active.setdefault("staged_unlinks", [])
        if canonical not in staged_unlinks:
            staged_unlinks.append(canonical)
        active["updated_at"] = _now_text()
        _write_walks(walks_path, walks)
        _sync_project_trails_file(
            project_root,
            project_key,
            walks,
            _read_committed_trails(trails_path),
        )

    return {
        "status": "success",
        "trail_id": active["id"],
        "widget_id": canonical,
        "staged_unlinks": list(active["staged_unlinks"]),
    }


def trail_status(*, project_root: str = ".") -> dict:
    """Show active, paused, and closed trails for ``project_root``."""
    identity = project_identity(project_root)
    project_key = identity["project_key"]
    trails_path, walks_path, lock_path = trails_store_paths()

    with _store_lock(lock_path):
        walks = _read_walks(walks_path)
        committed = _read_committed_trails(trails_path)
        committed = _hydrate_from_project_manifest(project_root, identity, trails_path, committed)
        active = walks["active"].get(project_key)
        paused = walks["paused"].get(project_key, [])
        closed = _closed_trails_for_project(committed, project_key)

    manifest = project_trails_path(project_root)
    return {
        "status": "success",
        "enabled": trails_enabled(),
        "active": _format_walk_view(active) if active is not None else None,
        "paused": [_format_walk_view(w, include_paused_at=True) for w in paused],
        "closed": closed,
        "project_file": manifest if os.path.isfile(manifest) else None,
    }


def end_trail(
    *,
    summary: str | None = None,
    fork_intent: str | None = None,
    pause: bool = False,
    abandon: bool = False,
    project_root: str = ".",
) -> dict:
    """Finish the active walk: commit (default), --fork, --pause, or --abandon."""
    modes = sum(bool(x) for x in (fork_intent is not None, pause, abandon))
    if modes > 1:
        return {"error": "--fork, --pause, and --abandon are mutually exclusive."}

    try:
        clean_summary = normalize_text(summary, field="summary", max_len=MAX_SUMMARY)
        clean_fork = (
            normalize_text(fork_intent, field="fork intent", max_len=MAX_INTENT)
            if fork_intent is not None
            else None
        )
    except ValueError as exc:
        return {"error": str(exc)}
    if fork_intent is not None and not clean_fork:
        return {"error": "--fork requires a non-empty new intent."}

    identity = project_identity(project_root)
    project_key = identity["project_key"]
    trails_path, walks_path, lock_path = trails_store_paths()

    with _store_lock(lock_path):
        walks = _read_walks(walks_path)
        active = walks["active"].get(project_key)
        if active is None:
            return {"error": "No active trail in this repo."}

        # --abandon: drop staged walk, leave committed trails untouched
        if abandon:
            tid = active["id"]
            del walks["active"][project_key]
            _write_walks(walks_path, walks)
            _sync_project_trails_file(
                project_root,
                project_key,
                walks,
                _read_committed_trails(trails_path),
            )
            return {
                "status": "success",
                "action": "abandoned",
                "trail_id": tid,
                "message": f"Abandoned active walk for trail '{tid}' with no changes to committed trails.",
            }

        # --pause: park active walk with staged edits intact
        if pause:
            tid = active["id"]
            walk = walks["active"].pop(project_key)
            walk["paused_at"] = _now_text()
            paused_list = walks["paused"].setdefault(project_key, [])
            paused_list[:] = [w for w in paused_list if w.get("id") != tid]
            paused_list.append(walk)
            _write_walks(walks_path, walks)
            _sync_project_trails_file(
                project_root,
                project_key,
                walks,
                _read_committed_trails(trails_path),
            )
            return {
                "status": "success",
                "action": "paused",
                "trail_id": tid,
                "message": f"Paused trail '{tid}'. Resume later with 'cartograph trail open {tid}'.",
            }

        effective = _effective_widgets(active)
        had_edits = bool(active.get("staged_links") or active.get("staged_unlinks"))
        effective_ids = {w["widget_id"] for w in effective if w.get("widget_id")}
        prior_project_widgets = {
            w["widget_id"]
            for t in _read_committed_trails(trails_path)
            if any(
                isinstance(p, dict) and p.get("project_key") == project_key
                for p in (t.get("projects") or [])
            )
            for w in (t.get("widgets") or [])
            if isinstance(w, dict) and w.get("widget_id")
        }
        unlinked_used = _detect_unlinked_used_widgets(
            project_root,
            effective_ids,
            _prefixes(),
            prior_project_widgets=prior_project_widgets,
        )
        warnings: list[str] = []
        if unlinked_used:
            ids_text = ", ".join(item["widget_id"] for item in unlinked_used)
            warnings.append(
                f"Detected installed widget(s) imported in project code but not linked to this trail: "
                f"{ids_text}. Reopen with 'cartograph trail open {active['id']}' and run "
                f"'cartograph trail link <widget_id>' if they were part of this work."
            )
        elif not had_edits:
            warnings.append(
                "No widget edits were recorded during this walk. "
                "Consider linking reused widgets with 'cartograph trail link <widget_id>' "
                "or extracting reusable glue into a widget."
            )

        now = _now_text()
        committed = _read_committed_trails(trails_path)
        committed = _hydrate_from_project_manifest(project_root, identity, trails_path, committed)
        by_id = {t["id"]: t for t in committed if isinstance(t.get("id"), str)}

        # --fork: leave original untouched, save new trail with forked_from
        if clean_fork is not None:
            old_id = active["id"]
            if not effective:
                del walks["active"][project_key]
                _write_walks(walks_path, walks)
                _sync_project_trails_file(project_root, project_key, walks, committed)
                return {
                    "status": "success",
                    "action": "dropped",
                    "trail_id": old_id,
                    "message": "Dropped empty forked trail with 0 widgets instead of indexing noise.",
                    "warnings": warnings + ["No widgets were linked to the forked trail; it was dropped instead of saved."],
                }
            existing_ids = set(by_id.keys())
            for w in walks["active"].values():
                if w.get("id"):
                    existing_ids.add(w["id"])
            for plist in walks["paused"].values():
                for w in plist:
                    if w.get("id"):
                        existing_ids.add(w["id"])
            new_id = _generate_trail_id(clean_fork, existing_ids)
            new_trail = {
                "id": new_id,
                "intent": clean_fork,
                "walk_count": 1,
                "widgets": effective,
                "summary": clean_summary if clean_summary is not None else active.get("summary"),
                "forked_from": old_id,
                "seeded_from": active.get("seeded_from"),
                "projects": [_project_entry(identity, now)],
                "created_at": now,
                "updated_at": now,
            }
            _upsert_committed_trail(trails_path, new_trail)
            del walks["active"][project_key]
            _write_walks(walks_path, walks)
            _sync_project_trails_file(
                project_root,
                project_key,
                walks,
                _read_committed_trails(trails_path),
            )
            fork_res: dict = {
                "status": "success",
                "action": "forked",
                "forked_from": old_id,
                "trail": _format_committed_trail(new_trail),
                "warnings": warnings,
            }
            if unlinked_used:
                fork_res["unlinked_widgets_in_use"] = unlinked_used
            return fork_res

        # Default: commit walk
        tid = active["id"]
        if active.get("is_new") and not effective:
            del walks["active"][project_key]
            _write_walks(walks_path, walks)
            _sync_project_trails_file(project_root, project_key, walks, committed)
            drop_warnings = list(warnings) if unlinked_used else []
            drop_warnings.append(
                "No widgets were linked to this new trail; it was dropped instead of saved."
            )
            drop_res: dict = {
                "status": "success",
                "action": "dropped",
                "trail_id": tid,
                "message": f"Dropped empty new trail '{tid}' with 0 widgets instead of indexing noise.",
                "warnings": drop_warnings,
            }
            if unlinked_used:
                drop_res["unlinked_widgets_in_use"] = unlinked_used
            return drop_res

        prev = by_id.get(tid)
        if prev is not None:
            projects = _merge_projects(prev.get("projects", []), identity, now)
            created_at = prev.get("created_at") or now
            walk_count = int(prev.get("walk_count") or 0) + 1
            prev_summary = prev.get("summary")
            forked_from = prev.get("forked_from")
            seeded_from = prev.get("seeded_from")
        else:
            projects = [_project_entry(identity, now)]
            created_at = active.get("started_at") or now
            walk_count = 1
            prev_summary = None
            forked_from = active.get("forked_from")
            seeded_from = active.get("seeded_from")

        saved_trail = {
            "id": tid,
            "intent": active["intent"],
            "walk_count": walk_count,
            "widgets": effective,
            "summary": clean_summary if clean_summary is not None else prev_summary,
            "forked_from": forked_from,
            "seeded_from": seeded_from,
            "projects": projects,
            "created_at": created_at,
            "updated_at": now,
        }
        _upsert_committed_trail(trails_path, saved_trail)
        del walks["active"][project_key]
        _write_walks(walks_path, walks)
        _sync_project_trails_file(
            project_root,
            project_key,
            walks,
            _read_committed_trails(trails_path),
        )

    commit_res: dict = {
        "status": "success",
        "action": "committed",
        "trail": _format_committed_trail(saved_trail),
        "warnings": warnings,
    }
    if unlinked_used:
        commit_res["unlinked_widgets_in_use"] = unlinked_used
    grad = _trail_graduation_candidate(saved_trail, _safe_installed_bp_dep_sets(project_root))
    if grad is not None:
        commit_res["blueprint_candidate"] = grad
    return commit_res


def erase_trails(
    *,
    trail_id: str | None = None,
    everything: bool = False,
    project_root: str | None = None,
) -> dict:
    """Delete a specific trail or wipe all local trails."""
    if everything and trail_id:
        return {"error": "Pass either <id> or --all, not both."}
    if not everything and not trail_id:
        return {"error": "Pass a trail <id> or --all."}

    trails_path, walks_path, lock_path = trails_store_paths()
    with _store_lock(lock_path):
        walks = _read_walks(walks_path)
        if everything:
            removed = 0
            if os.path.isfile(trails_path):
                res = forget(trails_path, everything=True)
                removed += res["removed"]
            removed_walks = len(walks["active"]) + sum(len(v) for v in walks["paused"].values())
            empty_walks = {"active": {}, "paused": {}}
            if removed_walks or os.path.isfile(walks_path):
                _write_walks(walks_path, empty_walks)
            if project_root:
                identity = project_identity(project_root)
                _sync_project_trails_file(
                    project_root,
                    identity["project_key"],
                    empty_walks,
                    [],
                    create_if_missing=False,
                )
            return {"status": "success", "removed": removed, "kept": 0}

        tid = trail_id.strip()
        removed = 0
        kept = 0
        if os.path.isfile(trails_path):
            res = forget(trails_path, match={"id": tid})
            removed += res["removed"]
            kept = res["kept"]

        # Also clean up any active or paused walks for this trail_id
        walk_removed = 0
        for pkey in list(walks["active"].keys()):
            if walks["active"][pkey].get("id") == tid:
                del walks["active"][pkey]
                walk_removed += 1
        for pkey in list(walks["paused"].keys()):
            before = len(walks["paused"][pkey])
            walks["paused"][pkey] = [w for w in walks["paused"][pkey] if w.get("id") != tid]
            walk_removed += before - len(walks["paused"][pkey])
            if not walks["paused"][pkey]:
                del walks["paused"][pkey]
        if walk_removed:
            _write_walks(walks_path, walks)

        if removed == 0 and walk_removed == 0:
            return {"error": f"Trail '{tid}' not found."}
        if project_root:
            identity = project_identity(project_root)
            _sync_project_trails_file(
                project_root,
                identity["project_key"],
                walks,
                _read_committed_trails(trails_path),
                create_if_missing=False,
            )
        return {"status": "success", "removed": removed + walk_removed, "kept": kept}


# ---------------------------------------------------------------------------
# Search (prior pool) and Inspect (prior_use) integrations
# ---------------------------------------------------------------------------

def prior_for_search(
    query: str,
    *,
    project_root: str,
    library_versions: dict,
    registry_rows: list[dict],
    prefixes: list[str],
) -> dict | None:
    """Build the ``prior`` pool and per-id ``prior_use`` annotations from committed trails."""
    if not trails_enabled():
        return None
    if not (query or "").strip():
        return None
    trails_path, _walks_path, _lock_path = trails_store_paths()
    if not os.path.isfile(trails_path):
        return None
    committed = _read_committed_trails(trails_path)
    if not committed:
        return None

    project_key = project_identity(project_root)["project_key"]

    # Flatten (widget, trail) rows so hybrid search scores widget_id + trail intent/summary/note/projects
    candidates: list[dict] = []
    for trail in committed:
        projects = trail.get("projects") or []
        same_proj = any(p.get("project_key") == project_key for p in projects)
        latest_proj = projects[-1] if projects else {}
        for w in trail.get("widgets") or []:
            wid = w.get("widget_id")
            if not isinstance(wid, str) or not wid:
                continue
            candidates.append({
                "widget_id": wid,
                "version": w.get("version") or "unknown",
                "note": w.get("note"),
                "last_action": w.get("last_action") or "link",
                "used_at": w.get("updated_at") or trail.get("updated_at") or "",
                "trail_id": trail.get("id"),
                "trail_intent": trail.get("intent") or "",
                "trail_summary": trail.get("summary") or "",
                "walk_count": int(trail.get("walk_count") or 1),
                "same_project": same_proj,
                "project_path": latest_proj.get("project_path"),
                "project_remote": latest_proj.get("project_remote"),
                "projects": projects,
            })

    hits = _prior_widget_hits(query, candidates)
    if not hits:
        return None

    # Deduplicate by widget_id keeping the highest-scoring (then same_project, then recency) match
    best_by_widget: dict[str, tuple[dict, float]] = {}
    for row, score in hits:
        wid = row["widget_id"]
        prev = best_by_widget.get(wid)
        if prev is None:
            best_by_widget[wid] = (row, score)
            continue
        prev_row, prev_score = prev
        cand_key = (1 if row["same_project"] else 0, score, row["used_at"])
        prev_key = (1 if prev_row["same_project"] else 0, prev_score, prev_row["used_at"])
        if cand_key > prev_key:
            best_by_widget[wid] = (row, score)

    deduped = list(best_by_widget.values())
    # Stable sorts: recency tiebreak, relevance order, current project first
    deduped.sort(key=lambda item: item[0].get("used_at") or "", reverse=True)
    deduped.sort(key=lambda item: item[1], reverse=True)
    deduped.sort(key=lambda item: 0 if item[0].get("same_project") else 1)

    flags = _registry_flags(registry_rows, prefixes)
    shown = deduped[:PRIOR_LIMIT]
    omitted = len(deduped) - len(shown)
    widgets = [
        _prior_row(row, library_versions, flags, prefixes)
        for row, _score in shown
    ]
    annotations: dict[str, dict] = {}
    for row, _score in deduped:
        wid = row["widget_id"]
        prior = _prior_use(row)
        annotations[wid] = prior
        annotations[bare_id(wid, prefixes)] = prior
    return {
        "block": {"count": len(widgets), "omitted": omitted, "widgets": widgets},
        "annotations": annotations,
    }


def prior_use_for(widget_id: str, project_root: str | None = None) -> dict | None:
    """Return the latest ``prior_use`` object for ``widget_id`` from committed trails, or None."""
    if not widget_id or not trails_enabled():
        return None
    trails_path, _walks_path, _lock_path = trails_store_paths()
    if not os.path.isfile(trails_path):
        return None
    committed = _read_committed_trails(trails_path)
    if not committed:
        return None

    root = project_root or os.getcwd()
    project_key = project_identity(root)["project_key"]
    prefixes = _prefixes()

    best: dict | None = None
    for trail in committed:
        projects = trail.get("projects") or []
        same_proj = any(p.get("project_key") == project_key for p in projects)
        for w in trail.get("widgets") or []:
            if not _same_widget(w.get("widget_id"), widget_id, prefixes):
                continue
            used_at = w.get("updated_at") or trail.get("updated_at") or ""
            cand = {
                "version": w.get("version") or "unknown",
                "used_at": used_at,
                "trail_id": trail.get("id"),
                "trail_intent": trail.get("intent") or "",
                "note": w.get("note"),
                "last_action": w.get("last_action") or "link",
                "same_project": same_proj,
                "walk_count": int(trail.get("walk_count") or 1),
            }
            if best is None or used_at >= (best.get("used_at") or ""):
                best = cand
    return best


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_origin(path: str) -> str | None:
    if not os.path.isdir(path):
        return None
    inside = _git(["rev-parse", "--is-inside-work-tree"], path)
    if inside is None or inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    remote = _git(["config", "--get", "remote.origin.url"], path)
    if remote is None or remote.returncode != 0:
        return None
    url = remote.stdout.strip()
    return url or None


def _git(args: list[str], path: str):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git", "-C", path, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=GIT_TIMEOUT_SECONDS,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _store_lock(lock_path: str):
    parent = os.path.dirname(os.path.abspath(lock_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    from .safefs import path_lock
    return path_lock(lock_path, "trails store", timeout=LOCK_TIMEOUT_SECONDS)


def _read_committed_trails(trails_path: str) -> list[dict]:
    if not os.path.isfile(trails_path):
        return []
    try:
        loaded = read(trails_path)
        return list(loaded.get("records") or [])
    except (OSError, UnicodeError, json.JSONDecodeError):
        return []


def _upsert_committed_trail(trails_path: str, trail: dict) -> None:
    parent = os.path.dirname(os.path.abspath(trails_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if os.path.isfile(trails_path):
        forget(trails_path, match={"id": trail["id"]})
    append(trails_path, trail, max_records=MAX_TRAILS, max_line_bytes=MAX_LINE_BYTES)


def _read_walks(walks_path: str) -> dict:
    empty = {"active": {}, "paused": {}}
    if not os.path.isfile(walks_path):
        return empty
    try:
        with open(walks_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return empty
        active = data.get("active")
        paused = data.get("paused")
        return {
            "active": active if isinstance(active, dict) else {},
            "paused": paused if isinstance(paused, dict) else {},
        }
    except (OSError, UnicodeError, json.JSONDecodeError):
        return empty


def _write_walks(walks_path: str, data: dict) -> None:
    parent = os.path.dirname(os.path.abspath(walks_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".walks-", suffix=".tmp", dir=parent or None)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, walks_path)
        tmp_name = ""
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _closed_trails_for_project(committed: list[dict], project_key: str) -> list[dict]:
    """Return committed trails walked in ``project_key``, newest first."""
    rows: list[dict] = []
    for trail in committed:
        projects = trail.get("projects") or []
        match = next(
            (p for p in projects if isinstance(p, dict) and p.get("project_key") == project_key),
            None,
        )
        if match is None:
            continue
        closed_at = match.get("last_walked_at") or trail.get("updated_at")
        rows.append({
            "id": trail.get("id"),
            "intent": trail.get("intent"),
            "walk_count": int(trail.get("walk_count") or 0),
            "widgets": [_format_widget_public(w) for w in trail.get("widgets") or []],
            "summary": trail.get("summary"),
            "forked_from": trail.get("forked_from"),
            "closed_at": closed_at,
        })
    rows.sort(key=lambda r: (r.get("closed_at") or "", r.get("id") or ""), reverse=True)
    return rows


def _sync_project_trails_file(
    project_root: str,
    project_key: str,
    walks: dict,
    committed: list[dict],
    *,
    create_if_missing: bool = True,
) -> str | None:
    """Write ``<project_root>/.cartograph/trails.json`` atomically.

    Never raises on filesystem errors (e.g. read-only project directory).
    """
    if not trails_enabled():
        return None
    manifest_path = project_trails_path(project_root)
    if not create_if_missing and not os.path.isfile(manifest_path):
        return None
    active = walks["active"].get(project_key)
    paused = walks["paused"].get(project_key, [])
    payload = {
        "schema_version": 1,
        "active": _format_walk_view(active) if active is not None else None,
        "paused": [_format_walk_view(w, include_paused_at=True) for w in paused],
        "closed": _closed_trails_for_project(committed, project_key),
    }
    parent = os.path.dirname(manifest_path)
    tmp_name = ""
    try:
        os.makedirs(parent, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".trails-", suffix=".tmp", dir=parent)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, manifest_path)
        tmp_name = ""
        return manifest_path
    except OSError:
        return None
    finally:
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def blueprint_graduation_candidates(
    trails: list[dict] | None = None,
    *,
    project_root: str | None = None,
    language: str | None = None,
) -> list[dict]:
    """Return committed trails ready to graduate into a blueprint.

    A trail qualifies when it has at least ``BLUEPRINT_GRADUATION_MIN_WALKS``
    walks across ``BLUEPRINT_GRADUATION_MIN_PROJECTS`` projects and links at
    least ``BLUEPRINT_GRADUATION_MIN_WIDGETS`` widgets not already covered by
    an installed blueprint in ``project_root``.
    """
    if trails is None:
        if not trails_enabled():
            return []
        trails_path, _walks_path, lock_path = trails_store_paths()
        with _store_lock(lock_path):
            committed = _read_committed_trails(trails_path)
            if project_root:
                identity = project_identity(project_root)
                committed = _hydrate_from_project_manifest(project_root, identity, trails_path, committed)
    else:
        committed = list(trails)

    bp_dep_sets = _safe_installed_bp_dep_sets(project_root) if project_root else []
    lang_suffix = f"-{language.strip().lower()}" if language else None
    results: list[dict] = []
    for trail in committed:
        cand = _trail_graduation_candidate(trail, bp_dep_sets)
        if cand is None:
            continue
        if lang_suffix:
            matching = [w for w in cand["widgets"] if w.lower().endswith(lang_suffix)]
            if len(matching) < BLUEPRINT_GRADUATION_MIN_WIDGETS:
                continue
        results.append(cand)
    results.sort(key=lambda c: (-c["walk_count"], -c["project_count"], -len(c["widgets"]), c["trail_id"]))
    return results


def _safe_installed_bp_dep_sets(project_root: str | None) -> list[frozenset[str]]:
    if not project_root:
        return []
    try:
        from .blueprint_candidates import _installed_blueprint_dep_sets
        return _installed_blueprint_dep_sets(project_root)
    except Exception:
        return []


def _trail_graduation_candidate(
    trail: dict,
    bp_dep_sets: list[frozenset[str]],
) -> dict | None:
    walk_count = int(trail.get("walk_count") or 0)
    projects = [p for p in (trail.get("projects") or []) if isinstance(p, dict)]
    project_count = len({p.get("project_key") for p in projects if p.get("project_key")})
    widget_ids = [
        w["widget_id"]
        for w in (trail.get("widgets") or [])
        if isinstance(w, dict) and w.get("widget_id")
    ]
    if (
        walk_count < BLUEPRINT_GRADUATION_MIN_WALKS
        or project_count < BLUEPRINT_GRADUATION_MIN_PROJECTS
        or len(widget_ids) < BLUEPRINT_GRADUATION_MIN_WIDGETS
    ):
        return None
    if bp_dep_sets:
        try:
            from .blueprint_candidates import _is_covered_by_blueprint
            from .engine import normalize_widget_id
            wset = frozenset(normalize_widget_id(w) for w in widget_ids)
            if _is_covered_by_blueprint(wset, bp_dep_sets):
                return None
        except Exception:
            pass
    tid = trail.get("id") or ""
    intent = trail.get("intent") or ""
    return {
        "trail_id": tid,
        "intent": intent,
        "walk_count": walk_count,
        "project_count": project_count,
        "widgets": widget_ids,
        "suggestion": (
            f"Trail '{tid}' has been walked {walk_count} times across {project_count} projects "
            f"with {len(widget_ids)} widgets. Consider graduating it into a blueprint."
        ),
    }


def _git_changed_files(project_root: str) -> set[str]:
    """Return relative POSIX paths of modified/untracked files in ``project_root``."""
    proc = _git(["status", "--porcelain"], project_root)
    if proc is None or proc.returncode != 0:
        return set()
    changed: set[str] = set()
    for raw_line in proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"').replace("\\", "/")
        if path_part:
            changed.add(path_part)
    return changed


def _detect_unlinked_used_widgets(
    project_root: str,
    linked_widget_ids: set[str],
    prefixes: list[str],
    *,
    prior_project_widgets: set[str] | None = None,
) -> list[dict]:
    """Find installed widgets imported in project glue code but not linked to the active trail."""
    try:
        from .widget_usage import scan_project_widget_usage
        refs = scan_project_widget_usage(project_root)
    except Exception:
        return []
    if not refs:
        return []

    dirty_files = _git_changed_files(project_root)
    scoped_to_dirty = False
    if dirty_files:
        dirty_refs = [
            r for r in refs
            if (r.get("file") or "").replace("\\", "/") in dirty_files
        ]
        if dirty_refs:
            refs = dirty_refs
            scoped_to_dirty = True

    prior_set = prior_project_widgets or set()
    by_widget: dict[str, set[str]] = {}
    for ref in refs:
        wid = ref.get("widget_id")
        if not wid:
            continue
        if any(_same_widget(linked, wid, prefixes) for linked in linked_widget_ids):
            continue
        if not scoped_to_dirty and any(_same_widget(prev, wid, prefixes) for prev in prior_set):
            continue
        fpath = (ref.get("file") or "").replace("\\", "/")
        by_widget.setdefault(wid, set()).add(fpath)

    return [
        {"widget_id": wid, "files": sorted(f for f in files if f)}
        for wid, files in sorted(by_widget.items())
    ]


def _read_project_trails_file(project_root: str) -> dict | None:
    manifest_path = project_trails_path(project_root)
    if not os.path.isfile(manifest_path):
        return None
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _hydrate_from_project_manifest(
    project_root: str,
    identity: dict,
    trails_path: str,
    committed: list[dict],
) -> list[dict]:
    """Import closed trails from ``<project_root>/.cartograph/trails.json`` if missing locally."""
    if not trails_enabled():
        return committed
    manifest = _read_project_trails_file(project_root)
    if not manifest:
        return committed
    closed_entries = manifest.get("closed")
    if not isinstance(closed_entries, list) or not closed_entries:
        return committed

    existing_ids = {t["id"] for t in committed if isinstance(t, dict) and isinstance(t.get("id"), str)}
    hydrated = list(committed)
    for entry in closed_entries:
        if not isinstance(entry, dict):
            continue
        tid = entry.get("id")
        intent = entry.get("intent")
        if not isinstance(tid, str) or not tid or tid in existing_ids:
            continue
        if not isinstance(intent, str) or not intent.strip():
            continue
        raw_widgets = entry.get("widgets") or []
        widgets: list[dict] = []
        for w in raw_widgets:
            if not isinstance(w, dict) or not w.get("widget_id"):
                continue
            widgets.append({
                "widget_id": w["widget_id"],
                "owner": w.get("owner"),
                "version": w.get("version") or "unknown",
                "note": w.get("note"),
                "added_at": w.get("added_at") or entry.get("closed_at") or _now_text(),
                "last_action": w.get("last_action") or "link",
            })
        if not widgets:
            continue
        closed_at = entry.get("closed_at") or _now_text()
        record = {
            "id": tid,
            "intent": intent,
            "walk_count": max(1, int(entry.get("walk_count") or 1)),
            "widgets": widgets,
            "summary": entry.get("summary"),
            "forked_from": entry.get("forked_from"),
            "seeded_from": None,
            "projects": [_project_entry(identity, closed_at)],
            "created_at": closed_at,
            "updated_at": closed_at,
        }
        try:
            _upsert_committed_trail(trails_path, record)
            hydrated.append(record)
            existing_ids.add(tid)
        except OSError:
            continue
    return hydrated


def _generate_trail_id(intent: str, existing_ids: set[str]) -> str:
    tokens = re.findall(r"[a-z0-9]+", intent.lower())
    slug = "-".join(tokens[:4])[:32].strip("-")
    if not slug:
        slug = "trail"
    for _ in range(32):
        candidate = f"{slug}-{secrets.token_hex(2)}"
        if candidate not in existing_ids:
            return candidate
    return f"{slug}-{secrets.token_hex(4)}"


def _effective_widgets(walk: dict) -> list[dict]:
    unlinked = set(walk.get("staged_unlinks") or [])
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for w in walk.get("base_widgets") or []:
        wid = w.get("widget_id")
        if wid and wid not in unlinked:
            by_id[wid] = dict(w)
            order.append(wid)
    for w in walk.get("staged_links") or []:
        wid = w.get("widget_id")
        if not wid or wid in unlinked:
            continue
        if wid in by_id:
            by_id[wid] = dict(w)
        else:
            by_id[wid] = dict(w)
            order.append(wid)
    return [by_id[wid] for wid in order if wid in by_id]


def _active_conflict_error(active_id: str) -> dict:
    return {
        "error": (
            f"Trail '{active_id}' is already active in this repo. "
            f"Run 'cartograph trail end', 'cartograph trail end --pause', "
            f"or 'cartograph trail end --abandon' first."
        ),
        "active_trail_id": active_id,
    }


def _project_entry(identity: dict, now: str) -> dict:
    return {
        "project_key": identity["project_key"],
        "project_path": identity["project_path"],
        "project_remote": identity["project_remote"],
        "last_walked_at": now,
    }


def _merge_projects(existing: list[dict], identity: dict, now: str) -> list[dict]:
    key = identity["project_key"]
    kept = [p for p in existing if isinstance(p, dict) and p.get("project_key") != key]
    kept.append(_project_entry(identity, now))
    return kept


def _format_widget_public(w: dict) -> dict:
    return {
        "widget_id": w.get("widget_id"),
        "version": w.get("version") or "unknown",
        "note": w.get("note"),
        "added_at": w.get("added_at"),
        "last_action": w.get("last_action") or "link",
    }


def _format_committed_trail(trail: dict) -> dict:
    return {
        "id": trail.get("id"),
        "intent": trail.get("intent"),
        "walk_count": int(trail.get("walk_count") or 0),
        "widgets": [_format_widget_public(w) for w in trail.get("widgets") or []],
        "summary": trail.get("summary"),
        "forked_from": trail.get("forked_from"),
        "created_at": trail.get("created_at"),
        "updated_at": trail.get("updated_at"),
    }


def _format_trail_search_row(trail: dict, score: float, project_key: str) -> dict:
    projects = trail.get("projects") or []
    same_proj = any(p.get("project_key") == project_key for p in projects)
    return {
        "id": trail.get("id"),
        "intent": trail.get("intent"),
        "walk_count": int(trail.get("walk_count") or 0),
        "widgets": [_format_widget_public(w) for w in trail.get("widgets") or []],
        "summary": trail.get("summary"),
        "forked_from": trail.get("forked_from"),
        "score": score,
        "same_project": same_proj,
        "updated_at": trail.get("updated_at"),
    }


def _format_walk_view(walk: dict, *, include_paused_at: bool = False) -> dict:
    view = {
        "id": walk.get("id"),
        "intent": walk.get("intent"),
        "is_new": bool(walk.get("is_new")),
        "seeded_from": walk.get("seeded_from"),
        "walk_count": int(walk.get("walk_count") or 0),
        "base_widgets": [_format_widget_public(w) for w in walk.get("base_widgets") or []],
        "staged_links": [_format_widget_public(w) for w in walk.get("staged_links") or []],
        "staged_unlinks": list(walk.get("staged_unlinks") or []),
        "widgets": [_format_widget_public(w) for w in _effective_widgets(walk)],
        "started_at": walk.get("started_at"),
    }
    if include_paused_at:
        view["paused_at"] = walk.get("paused_at")
    return view


def _format_open_trail_meta(walk: dict) -> dict:
    return {
        "id": walk.get("id"),
        "intent": walk.get("intent"),
        "walk_count": int(walk.get("walk_count") or 0),
        "summary": walk.get("summary"),
        "forked_from": walk.get("forked_from"),
        "is_new": bool(walk.get("is_new")),
        "started_at": walk.get("started_at"),
    }


def _prefixes() -> list[str]:
    try:
        from .config import _PUBLIC_REGISTRY_PREFIX, get_registries
        return [_PUBLIC_REGISTRY_PREFIX] + [item["prefix"] for item in get_registries()]
    except Exception:
        return ["cg"]


def _same_widget(stored: str | None, widget_id: str, prefixes: list[str]) -> bool:
    if not isinstance(stored, str) or not stored or not widget_id:
        return False
    canonical, _owner = parse_widget_token(widget_id)
    if stored == canonical:
        return True
    return bare_id(stored, prefixes) == bare_id(canonical, prefixes) and bool(canonical)


def _index_remote(remote: str) -> str:
    text = remote.strip()
    lowered = text.lower()
    for scheme in ("https://", "http://"):
        if lowered.startswith(scheme):
            return text[len(scheme):]
    return text


def _trail_document(trail: dict) -> dict:
    widget_ids = [str(w.get("widget_id") or "") for w in trail.get("widgets") or [] if w.get("widget_id")]
    notes = [str(w.get("note") or "") for w in trail.get("widgets") or [] if w.get("note")]
    project_parts: list[str] = []
    for proj in trail.get("projects") or []:
        ppath = str(proj.get("project_path") or "")
        if ppath:
            project_parts.append(os.path.basename(ppath))
        premote = _index_remote(str(proj.get("project_remote") or ""))
        if premote:
            project_parts.append(premote)
    summary = str(trail.get("summary") or "")
    description = " ".join(part for part in (summary, *notes, *project_parts) if part)
    return {
        "id": str(trail.get("id") or ""),
        "name": str(trail.get("intent") or ""),
        "tags": widget_ids,
        "description": description,
    }


def _score_trails(query: str, trails: list[dict]) -> list[tuple[dict, float]]:
    if not trails:
        return []
    from .search.hybrid import HybridBackend
    backend = HybridBackend()
    backend.build([_trail_document(t) for t in trails])
    kept: list[tuple[dict, float]] = []
    for trail, detail in zip(trails, backend.scores(query)):
        if detail["combined"] < backend.min_score:
            continue
        if detail["tfidf"] <= 0 and not detail["exact"]:
            continue
        kept.append((trail, round(detail["combined"], 4)))
    return kept


def _prior_widget_document(row: dict) -> dict:
    project_parts: list[str] = []
    for proj in row.get("projects") or []:
        ppath = str(proj.get("project_path") or "")
        if ppath:
            project_parts.append(os.path.basename(ppath))
        premote = _index_remote(str(proj.get("project_remote") or ""))
        if premote:
            project_parts.append(premote)
    name_parts = [row.get("trail_intent") or "", row.get("note") or ""]
    desc_parts = [row.get("trail_summary") or "", *project_parts]
    return {
        "id": str(row.get("widget_id") or ""),
        "name": " ".join(p for p in name_parts if p),
        "tags": [str(row.get("trail_id") or "")],
        "description": " ".join(p for p in desc_parts if p),
    }


def _prior_widget_hits(query: str, rows: list[dict]) -> list[tuple[dict, float]]:
    if not rows:
        return []
    from .search.hybrid import HybridBackend
    backend = HybridBackend()
    backend.build([_prior_widget_document(row) for row in rows])
    kept: list[tuple[dict, float]] = []
    for row, detail in zip(rows, backend.scores(query)):
        if detail["combined"] < backend.min_score:
            continue
        if detail["tfidf"] <= 0 and not detail["exact"]:
            continue
        kept.append((row, round(detail["combined"], 4)))
    return kept


def _registry_flags(rows: list[dict], prefixes: list[str]) -> dict:
    flags: dict[str, dict] = {}
    for row in rows:
        wid = str(row.get("id") or "")
        if not wid:
            continue
        key = bare_id(wid, prefixes)
        entry = flags.setdefault(key, {})
        if "deprecated" in row:
            entry["deprecated"] = bool(row["deprecated"])
        if "stale" in row:
            entry["stale"] = bool(row["stale"])
    return flags


def _prior_row(row: dict, library_versions: dict, flags: dict, prefixes: list[str]) -> dict:
    wid = str(row.get("widget_id") or "")
    bare = bare_id(wid, prefixes)
    library_version = library_versions.get(bare)
    if library_version is None:
        library_version = library_versions.get(wid)
    in_library = library_version is not None
    built = {
        "widget_id": wid,
        "version_used": row.get("version") or "unknown",
        "used_at": row.get("used_at"),
        "trail_id": row.get("trail_id"),
        "trail_intent": row.get("trail_intent"),
        "note": row.get("note"),
        "last_action": row.get("last_action"),
        "project_path": row.get("project_path"),
        "project_remote": row.get("project_remote"),
        "same_project": bool(row.get("same_project")),
        "in_library": in_library,
        "library_version": library_version if in_library else None,
        "version_status": version_status(
            row.get("version") or "",
            library_version if in_library else None,
        ),
    }
    flag = flags.get(bare) or {}
    if "deprecated" in flag:
        built["deprecated"] = flag["deprecated"]
    if "stale" in flag:
        built["stale"] = flag["stale"]
    return built


def _prior_use(row: dict) -> dict:
    return {
        "version": row.get("version") or "unknown",
        "used_at": row.get("used_at"),
        "trail_id": row.get("trail_id"),
        "trail_intent": row.get("trail_intent"),
        "note": row.get("note"),
        "last_action": row.get("last_action"),
        "same_project": bool(row.get("same_project")),
        "walk_count": int(row.get("walk_count") or 1),
    }
