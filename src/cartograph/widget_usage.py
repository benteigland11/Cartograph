"""Project-wide Cartograph widget usage discovery and scanning.

Walks a project's glue code (excluding `cg/`, build/env directories, and OS
metadata), dispatches each file to its canonical language engine's
`scan_widget_usage()` implementation, and returns normalized widget reference
records.
"""

from __future__ import annotations

import json
import os

from cg.universal_build_artifact_ignore_python.src.build_artifact_ignore import (
    all_known_excludes,
    filter_dirs,
    is_os_metadata,
    prefix_excludes_for,
)

from .engine import DEFAULT_INSTALL_DIR, normalize_widget_id
from .languages import get_engine, supported_languages


# Canonical engine for extensions shared across multiple engines so shared-ext
# files (e.g. .py for python/blender/kicad, .ts for typescript/angular) are
# never double-scanned.
_CANONICAL_EXT_ENGINE: dict[str, str] = {
    "py": "python",
    "ts": "typescript",
    "tsx": "typescript",
    "mts": "typescript",
    "cts": "typescript",
    "js": "javascript",
    "jsx": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
}

# Ecosystems whose glue files can cross-import widgets of a sibling language
# (e.g. a TypeScript file importing a JavaScript widget, or Python glue
# importing a Blender/KiCad widget).
_ECOSYSTEM_SCAN_ENGINES: dict[str, tuple[str, ...]] = {
    "python": ("python",),
    "blender": ("python",),
    "kicad": ("python",),
    "javascript": ("javascript", "typescript"),
    "typescript": ("typescript", "javascript"),
    "angular": ("typescript", "javascript"),
}


def discover_installed_widgets(
    project_root: str,
    *,
    include_blueprints: bool = False,
) -> dict[str, dict]:
    """Discover installed widgets (and optionally blueprints) under `cg/`.

    Returns `{widget_id: {widget_id, dir_name, dir_path, language, kind}}`.
    """
    cg_root = os.path.join(project_root, DEFAULT_INSTALL_DIR)
    if not os.path.isdir(cg_root):
        return {}

    installed: dict[str, dict] = {}
    try:
        entries = sorted(os.listdir(cg_root))
    except OSError:
        return {}

    for entry in entries:
        if entry.startswith(".") or entry == "__pycache__" or is_os_metadata(entry):
            continue
        edir = os.path.join(cg_root, entry)
        if not os.path.isdir(edir):
            continue

        bjson = os.path.join(edir, "blueprint.json")
        wjson = os.path.join(edir, "widget.json")

        if os.path.isfile(bjson):
            if not include_blueprints:
                continue
            try:
                with open(bjson, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            tech = data.get("tech_stack") if isinstance(data.get("tech_stack"), dict) else {}
            raw_id = data.get("id") or meta.get("id") or entry
            raw_lang = data.get("language") or tech.get("language") or "python"
            kind = "blueprint"
        elif os.path.isfile(wjson):
            try:
                with open(wjson, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            tech = data.get("tech_stack") if isinstance(data.get("tech_stack"), dict) else {}
            raw_id = meta.get("id") or data.get("id") or entry
            raw_lang = tech.get("language") or data.get("language") or "python"
            kind = "widget"
        else:
            continue

        wid = normalize_widget_id(str(raw_id))
        lang_str = str(raw_lang).lower().strip() or "python"
        engine = get_engine(lang_str)
        canonical_lang = engine.name if engine is not None else lang_str

        installed[wid] = {
            "widget_id": wid,
            "dir_name": entry,
            "dir_path": os.path.abspath(edir),
            "language": canonical_lang,
            "kind": kind,
        }

    return installed


def _extension_to_engine_map() -> dict[str, str]:
    """Build a mapping of dotless lowercase file extension -> canonical engine."""
    mapping = dict(_CANONICAL_EXT_ENGINE)
    for lang in supported_languages():
        engine = get_engine(lang)
        if engine is None:
            continue
        for ext in engine.source_extensions():
            clean = ext.lstrip(".").lower()
            if clean and clean not in mapping:
                mapping[clean] = engine.name
    return mapping


def collect_project_glue_files(
    project_root: str,
    extensions: set[str] | None = None,
) -> dict[str, list[str]]:
    """Collect project glue source files grouped by canonical engine name.

    Excludes `cg/`, build/env/VCS directories (`all_known_excludes() - {"lib"}`),
    `*.egg-info`, prefix excludes (e.g. `nimcache`), and OS metadata.
    `lib/` is intentionally preserved because Flutter, JS, and Python projects
    commonly place application glue code in `lib/`.
    """
    if not os.path.isdir(project_root):
        return {}

    ext_to_engine = _extension_to_engine_map()
    if extensions is not None:
        allowed_exts = {e.lstrip(".").lower() for e in extensions if e}
        ext_to_engine = {
            ext: eng for ext, eng in ext_to_engine.items() if ext in allowed_exts
        }
    if not ext_to_engine:
        return {}

    # Preserve "lib" for project glue code; exclude "cg" (installed widgets).
    excludes = (set(all_known_excludes()) - {"lib"}) | {DEFAULT_INSTALL_DIR}
    prefixes = prefix_excludes_for(languages=supported_languages())

    grouped: dict[str, list[str]] = {}
    for root, dirs, files in os.walk(project_root):
        dirs[:] = [
            d for d in filter_dirs(dirs, excludes, prefixes)
            if not d.endswith(".egg-info")
        ]
        dirs.sort()
        for fname in sorted(files):
            if is_os_metadata(fname):
                continue
            _, ext = os.path.splitext(fname)
            clean_ext = ext.lstrip(".").lower()
            engine_name = ext_to_engine.get(clean_ext)
            if not engine_name:
                continue
            grouped.setdefault(engine_name, []).append(os.path.join(root, fname))

    return grouped


def scan_project_widget_usage(
    project_root: str,
    *,
    include_blueprints: bool = False,
) -> list[dict]:
    """Scan all project glue files for references to installed widgets.

    Fast-returns `[]` when no widgets are installed under `cg/`.
    Dispatches only to engines relevant to the languages of installed widgets
    and returns deduplicated refs sorted by `(file, line, widget_id)`.
    """
    installed = discover_installed_widgets(
        project_root, include_blueprints=include_blueprints
    )
    if not installed:
        return []

    target_engines: set[str] = set()
    for info in installed.values():
        lang = info["language"]
        siblings = _ECOSYSTEM_SCAN_ENGINES.get(lang)
        if siblings:
            target_engines.update(siblings)
        else:
            target_engines.add(lang)

    target_exts: set[str] = set()
    for eng_name in target_engines:
        engine = get_engine(eng_name)
        if engine is not None:
            target_exts.update(engine.source_extensions())

    if not target_exts:
        return []

    grouped = collect_project_glue_files(project_root, extensions=target_exts)
    if not grouped:
        return []

    seen: set[tuple] = set()
    refs: list[dict] = []
    for eng_name, files in sorted(grouped.items()):
        engine = get_engine(eng_name)
        if engine is None or not files:
            continue
        for ref in engine.scan_widget_usage(
            files,
            project_root,
            installed_widgets=installed,
            include_uninstalled=False,
        ):
            key = (
                ref.get("file", ""),
                ref.get("line", 0),
                ref.get("scope", "module"),
                ref.get("widget_id"),
                ref.get("raw_dir"),
                tuple(ref.get("symbols") or ()),
            )
            if key not in seen:
                seen.add(key)
                refs.append(ref)

    refs.sort(key=lambda r: (r.get("file", ""), r.get("line", 0), r.get("widget_id") or ""))
    return refs
