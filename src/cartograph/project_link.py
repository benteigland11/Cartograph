"""Project-local discovery link (.cartograph/library -> Widget_Library).

Exposes the canonical local Widget_Library inside a project directory via a
gitignored symlink so coding agents can browse and grep widgets directly on
disk with their native filesystem tools without polluting git or pytest.
"""

from __future__ import annotations

import os
import sys


CARTOGRAPH_PROJECT_DIR = ".cartograph"
LIBRARY_LINK_NAME = "library"
DEPARTMENTS_LINK_NAME = "departments"
GITIGNORE_ENTRY = ".cartograph/"
LIBRARY_IGNORE_ENTRY = "history/"


def _is_link_or_junction(path: str) -> bool:
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    return False


def _create_dir_link(target_abs: str, link_path: str) -> None:
    """Create a directory symlink, falling back to an NTFS junction on Windows."""
    try:
        os.symlink(target_abs, link_path, target_is_directory=True)
    except OSError:
        if sys.platform == "win32":
            import _winapi  # type: ignore[import-not-found]
            _winapi.CreateJunction(target_abs, link_path)
            return
        raise


def _remove_dir_link(link_path: str) -> None:
    if sys.platform == "win32" and not os.path.islink(link_path):
        os.rmdir(link_path)
    else:
        os.unlink(link_path)


def _ensure_library_ignore(library_path: str) -> None:
    """Ensure <library_path>/.ignore excludes archived history/ snapshots from rg."""
    ignore_path = os.path.join(library_path, ".ignore")
    try:
        existing_lines: list[str] = []
        if os.path.isfile(ignore_path):
            with open(ignore_path, encoding="utf-8") as f:
                existing_lines = f.read().splitlines()
        normalized = {line.strip() for line in existing_lines}
        if LIBRARY_IGNORE_ENTRY in normalized or "history" in normalized:
            return
        needs_newline = False
        if os.path.isfile(ignore_path):
            with open(ignore_path, encoding="utf-8") as f:
                raw = f.read()
            needs_newline = bool(raw) and not raw.endswith("\n")
        with open(ignore_path, "a", encoding="utf-8") as f:
            if needs_newline:
                f.write("\n")
            f.write(f"{LIBRARY_IGNORE_ENTRY}\n")
    except OSError:
        pass


def _ensure_gitignore_entry(project_root: str, entry: str = GITIGNORE_ENTRY) -> bool:
    """Ensure *entry* is listed in <project_root>/.gitignore.

    Returns True if .gitignore was created or updated, False if already present.
    """
    gitignore_path = os.path.join(project_root, ".gitignore")
    existing_lines: list[str] = []
    if os.path.isfile(gitignore_path):
        with open(gitignore_path, encoding="utf-8") as f:
            existing_lines = f.read().splitlines()

    normalized = {line.strip() for line in existing_lines}
    if entry in normalized or entry.rstrip("/") in normalized:
        return False

    needs_leading_newline = False
    if os.path.isfile(gitignore_path):
        with open(gitignore_path, encoding="utf-8") as f:
            raw = f.read()
        needs_leading_newline = bool(raw) and not raw.endswith("\n")

    with open(gitignore_path, "a", encoding="utf-8") as f:
        if needs_leading_newline:
            f.write("\n")
        f.write(f"{entry}\n")
    return True


def _ensure_single_symlink(link_path: str, target_abs: str) -> dict:
    """Create or update a single directory link/junction without touching real dirs."""
    if os.path.lexists(link_path):
        if not _is_link_or_junction(link_path):
            return {
                "status": "skipped",
                "reason": f"non-symlink exists at {link_path}",
                "link": link_path,
                "target": target_abs,
            }
        try:
            raw_target = os.readlink(link_path)
            if raw_target.startswith("\\\\?\\"):
                raw_target = raw_target[4:]
            current_target = os.path.abspath(
                os.path.join(os.path.dirname(link_path), raw_target)
            )
        except OSError:
            current_target = os.path.realpath(link_path)
        if os.path.normcase(os.path.realpath(current_target)) == os.path.normcase(os.path.realpath(target_abs)):
            return {
                "status": "ok",
                "created": False,
                "updated": False,
                "link": link_path,
                "target": target_abs,
            }
        _remove_dir_link(link_path)
        _create_dir_link(target_abs, link_path)
        return {
            "status": "ok",
            "created": False,
            "updated": True,
            "link": link_path,
            "target": target_abs,
        }

    _create_dir_link(target_abs, link_path)
    return {
        "status": "ok",
        "created": True,
        "updated": False,
        "link": link_path,
        "target": target_abs,
    }


def ensure_project_library_link(
    project_root: str,
    library_path: str,
    departments_path: str | None = None,
) -> dict:
    """Ensure <project_root>/.cartograph/library (and optionally departments) symlinks.

    Also ensures `.cartograph/` is present in `<project_root>/.gitignore`.
    Never deletes or overwrites a real non-symlink file or directory at the
    link path.
    """
    project_abs = os.path.abspath(project_root)
    target_abs = os.path.abspath(library_path)
    dot_dir = os.path.join(project_abs, CARTOGRAPH_PROJECT_DIR)
    link_path = os.path.join(dot_dir, LIBRARY_LINK_NAME)

    os.makedirs(dot_dir, exist_ok=True)
    gitignore_updated = _ensure_gitignore_entry(project_abs)
    if os.path.isdir(target_abs):
        _ensure_library_ignore(target_abs)

    result = _ensure_single_symlink(link_path, target_abs)
    result["gitignore_updated"] = gitignore_updated

    if departments_path is not None:
        dept_abs = os.path.abspath(departments_path)
        os.makedirs(dept_abs, exist_ok=True)
        dept_link = os.path.join(dot_dir, DEPARTMENTS_LINK_NAME)
        result["departments"] = _ensure_single_symlink(dept_link, dept_abs)

    return result
