"""Department lifecycle management: list, fork, diff, and checkin.

Departments are workstation-wired domain workshops (binaries, presets,
validators, review harnesses) that sit alongside Widget_Library under
`~/.local/share/cartograph/Departments/<name>/`. Projects can fork a department
into `./departments/<name>/`, iterate safely inside the project, review a
unified diff against the canonical copy, and check improvements back in with
automatic `.history/` snapshots.
"""

from __future__ import annotations

import datetime
import difflib
import json
import os
import shutil
import subprocess
import sys

from .safefs import staged_dir


_SKIP_NAMES = {".history", "__pycache__", ".pytest_cache", ".DS_Store", "changelog.json"}
_SKIP_EXTS = {".pyc", ".pyo"}


def _should_skip(rel_path: str) -> bool:
    parts = rel_path.replace("\\", "/").split("/")
    for p in parts:
        if p in _SKIP_NAMES:
            return True
    _, ext = os.path.splitext(rel_path)
    return ext in _SKIP_EXTS


def _walk_files(root: str) -> dict[str, str]:
    """Return {rel_posix_path: abs_path} for all tracked files under *root*."""
    out: dict[str, str] = {}
    if not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in sorted(dirnames) if d not in _SKIP_NAMES]
        for fname in sorted(filenames):
            abs_p = os.path.join(dirpath, fname)
            rel_p = os.path.relpath(abs_p, root).replace("\\", "/")
            if _should_skip(rel_p):
                continue
            out[rel_p] = abs_p
    return out


def _read_text_safe(path: str) -> list[str] | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().splitlines(keepends=True)
    except (UnicodeDecodeError, OSError):
        return None


def list_departments(departments_path: str) -> dict:
    """List available departments in *departments_path*."""
    root = os.path.abspath(departments_path)
    if not os.path.isdir(root):
        return {"status": "ok", "path": root, "departments": []}
    names = [
        e for e in sorted(os.listdir(root))
        if not e.startswith(".") and os.path.isdir(os.path.join(root, e))
    ]
    return {"status": "ok", "path": root, "departments": names}


def fork_department(
    dept_name: str,
    target_dir: str,
    departments_path: str,
    force: bool = False,
) -> dict:
    """Copy canonical department *dept_name* into <target_dir>/departments/<dept_name>."""
    src = os.path.join(os.path.abspath(departments_path), dept_name)
    if not os.path.isdir(src):
        return {"status": "error", "message": f"Department '{dept_name}' not found at {src}"}

    dest = os.path.join(os.path.abspath(target_dir), "departments", dept_name)
    if os.path.exists(dest):
        if not force:
            return {
                "status": "error",
                "message": f"Fork already exists at {dest}. Pass --force to overwrite.",
            }
        shutil.rmtree(dest)

    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copytree(
        src,
        dest,
        ignore=shutil.ignore_patterns(".history", "__pycache__", "*.pyc", ".pytest_cache", ".DS_Store"),
    )
    return {
        "status": "success",
        "department": dept_name,
        "source": src,
        "path": dest,
    }


def diff_department(
    local_dir: str,
    departments_path: str,
    dept_name: str | None = None,
) -> dict:
    """Compute a unified diff between *local_dir* and the canonical department."""
    local_abs = os.path.abspath(local_dir)
    if not os.path.isdir(local_abs):
        return {"status": "error", "message": f"Local department directory not found: {local_abs}"}

    name = (dept_name or os.path.basename(local_abs)).strip()
    canon_abs = os.path.join(os.path.abspath(departments_path), name)

    local_files = _walk_files(local_abs)
    canon_files = _walk_files(canon_abs)

    added: list[str] = []
    removed: list[str] = []
    modified: list[str] = []
    diff_chunks: list[str] = []

    all_keys = sorted(set(local_files) | set(canon_files))
    for rel in all_keys:
        in_local = rel in local_files
        in_canon = rel in canon_files
        if in_local and not in_canon:
            added.append(rel)
            l_lines = _read_text_safe(local_files[rel])
            if l_lines is not None:
                diff_chunks.append("".join(difflib.unified_diff([], l_lines, fromfile="/dev/null", tofile=f"b/{rel}")))
        elif in_canon and not in_local:
            removed.append(rel)
            c_lines = _read_text_safe(canon_files[rel])
            if c_lines is not None:
                diff_chunks.append("".join(difflib.unified_diff(c_lines, [], fromfile=f"a/{rel}", tofile="/dev/null")))
        else:
            with open(local_files[rel], "rb") as fl, open(canon_files[rel], "rb") as fc:
                if fl.read() == fc.read():
                    continue
            modified.append(rel)
            c_lines = _read_text_safe(canon_files[rel])
            l_lines = _read_text_safe(local_files[rel])
            if c_lines is not None and l_lines is not None:
                diff_chunks.append(
                    "".join(difflib.unified_diff(c_lines, l_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
                )

    has_changes = bool(added or removed or modified)
    return {
        "status": "ok",
        "department": name,
        "exists_in_library": os.path.isdir(canon_abs),
        "has_changes": has_changes,
        "files_added": added,
        "files_removed": removed,
        "files_modified": modified,
        "diff": "\n".join(c.rstrip("\n") for c in diff_chunks if c),
    }


def checkin_department(
    local_dir: str,
    departments_path: str,
    dept_name: str | None = None,
    reason: str = "",
    skip_doctor: bool = False,
) -> dict:
    """Promote changes from *local_dir* into canonical <departments_path>/<name>/."""
    local_abs = os.path.abspath(local_dir)
    if not os.path.isdir(local_abs):
        return {"status": "error", "message": f"Local department directory not found: {local_abs}"}

    name = (dept_name or os.path.basename(local_abs)).strip()
    depts_root = os.path.abspath(departments_path)
    os.makedirs(depts_root, exist_ok=True)
    dest_path = os.path.join(depts_root, name)

    diff_res = diff_department(local_abs, depts_root, dept_name=name)
    if diff_res.get("status") == "error":
        return diff_res
    if diff_res["exists_in_library"] and not diff_res["has_changes"]:
        return {
            "status": "noop",
            "department": name,
            "path": dest_path,
            "message": f"No changes to check in for department '{name}'.",
        }

    # Run doctor.py if present and not skipped
    doctor_path = os.path.join(local_abs, "doctor.py")
    if not skip_doctor and os.path.isfile(doctor_path):
        proc = subprocess.run(
            [os.environ.get("CARTOGRAPH_PYTHON") or sys.executable, doctor_path],
            cwd=local_abs,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return {
                "status": "error",
                "department": name,
                "message": "Department doctor.py failed; pass --skip-doctor to bypass.",
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }

    is_update = os.path.isdir(dest_path)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    with staged_dir(dest_path) as staged:
        # 1. Copy local department files
        for item in sorted(os.listdir(local_abs)):
            if item in _SKIP_NAMES:
                continue
            src_item = os.path.join(local_abs, item)
            dst_item = os.path.join(staged, item)
            if os.path.isdir(src_item):
                shutil.copytree(
                    src_item,
                    dst_item,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".DS_Store"),
                )
            else:
                shutil.copy2(src_item, dst_item)

        # 2. Carry existing .history and archive previous snapshot
        old_changelog: list[dict] = []
        if is_update:
            old_hist = os.path.join(dest_path, ".history")
            if os.path.isdir(old_hist):
                shutil.copytree(old_hist, os.path.join(staged, ".history"))
            snap_dir = os.path.join(staged, ".history", stamp)
            os.makedirs(snap_dir, exist_ok=True)
            for item in sorted(os.listdir(dest_path)):
                if item in _SKIP_NAMES:
                    continue
                s = os.path.join(dest_path, item)
                d = os.path.join(snap_dir, item)
                if os.path.isdir(s):
                    shutil.copytree(s, d)
                else:
                    shutil.copy2(s, d)
            clog_path = os.path.join(dest_path, "changelog.json")
            if os.path.isfile(clog_path):
                try:
                    with open(clog_path, encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, list):
                        old_changelog = loaded
                except Exception:
                    old_changelog = []

        old_changelog.append({
            "timestamp": stamp,
            "reason": reason or ("Updated department" if is_update else "Initial department checkin"),
            "files_added": diff_res["files_added"],
            "files_modified": diff_res["files_modified"],
            "files_removed": diff_res["files_removed"],
        })
        with open(os.path.join(staged, "changelog.json"), "w", encoding="utf-8") as f:
            json.dump(old_changelog, f, indent=2)

    return {
        "status": "success",
        "department": name,
        "action": "updated" if is_update else "registered",
        "path": dest_path,
        "files_added": diff_res["files_added"],
        "files_modified": diff_res["files_modified"],
        "files_removed": diff_res["files_removed"],
        "diff": diff_res["diff"],
    }
