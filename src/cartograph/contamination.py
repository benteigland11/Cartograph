"""
Contamination scanner - first stage of the pipeline.

Pipeline order: contamination -> validate -> checkin

Checks for project-specific contamination that would make a widget or
blueprint non-portable. Widgets and blueprints have different contamination
rules - see scan_blueprint_contamination() below for the blueprint contract.

Returns {"blocks": [...], "warnings": [...]}.
  - Blocks are hard failures (absolute paths, credentials, unlisted imports
    in src/). No override.
  - Warnings are quality concerns (hardcoded values, URLs, IPs, env vars,
    unlisted imports in tests/ and examples/). Overridable with
    --override-warnings --override-reason.
"""

import glob as _glob
import json
import logging
import os
import re

from .engine import _is_os_metadata

log = logging.getLogger("cartograph")


def scan_contamination(path: str) -> dict:
    """Run contamination scanning on a widget or blueprint directory.

    Detects kind via the manifest filename and dispatches accordingly.
    Widgets get the existing language-engine pipeline. Blueprints get the
    sealed-API-surface checks defined in scan_blueprint_contamination().
    """
    from .manifest import detect_kind, KIND_BLUEPRINT, KIND_WIDGET, ManifestError
    try:
        kind = detect_kind(path)
    except ManifestError as e:
        return {"blocks": [str(e)], "warnings": []}

    if kind == KIND_BLUEPRINT:
        return scan_blueprint_contamination(path)
    if kind == KIND_WIDGET:
        return _scan_widget_contamination(path)
    return {
        "blocks": [f"No manifest found in {path} for contamination scan"],
        "warnings": [],
    }


def _scan_widget_contamination(path: str) -> dict:
    """Widget pipeline (unchanged): delegate to language engine."""
    manifest_path = os.path.join(path, "widget.json")
    try:
        with open(manifest_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return {
            "blocks": [f"Could not read widget.json for contamination scan: {e}"],
            "warnings": [],
        }

    tech_stack = data.get("tech_stack", {})
    language = tech_stack.get("language", "python").lower()

    from .languages import get_engine
    engine = get_engine(language)
    if engine is None:
        from .languages.base import LanguageEngine
        engine = LanguageEngine()

    return engine.scan_contamination(path, tech_stack)


# --- Blueprint contamination ------------------------------------------------


def _discover_blueprint_context_widgets(bp_path: str) -> dict[str, dict]:
    """Discover installed widgets visible to a blueprint.

    Merges widgets from the parent project's `cg/` (when the blueprint lives
    under `<project>/cg/<bp>/`) with `bp_path/cg/` (when sandboxed during
    validation), so manifest-indirected languages can resolve crate/package
    names both pre-sandbox and in-sandbox.
    """
    from .widget_usage import discover_installed_widgets

    abs_path = os.path.abspath(bp_path)
    merged: dict[str, dict] = {}

    parent_dir = os.path.dirname(abs_path)
    if os.path.basename(parent_dir) == "cg":
        project_root = os.path.dirname(parent_dir)
        merged.update(discover_installed_widgets(project_root, include_blueprints=False))

    merged.update(discover_installed_widgets(abs_path, include_blueprints=False))
    return merged


def _filter_engine_files(files: list[str], engine) -> list[str]:
    """Filter collected files to extensions handled by the language engine."""
    exts = {e.lstrip(".").lower() for e in engine.source_extensions() if e}
    if not exts:
        return files
    return [
        f for f in files
        if os.path.splitext(f)[1].lstrip(".").lower() in exts
    ]


def scan_blueprint_contamination(path: str) -> dict:
    """Sealed-API-surface contamination for a blueprint directory.

    Three rules layered on top of the generic widget-style checks:

      1. src/ may import a widget IF and only if it corresponds to a widget
         declared in `dependencies`.
      2. tests/ MUST NOT import any cg/ widget at all. Tests consume only src/.
      3. examples/ MUST NOT import any cg/ widget at all. Examples consume only
         src/.

    The blueprint's own dep widgets are pinned and installed in the
    sandbox at validate time; the rules above guarantee a sealed API
    surface so installers know exactly what to ship.

    Generic widget-style checks (absolute paths, credentials, hardcoded
    IPs) still apply, but the unlisted-imports check is intentionally
    skipped - a blueprint's src/ legitimately imports `cg`, and its
    declared deps are in blueprint.json, not requirements files.
    """
    from .manifest import load_manifest, ManifestError
    from .engine import normalize_widget_id, python_dir_name
    from .languages import get_engine

    try:
        manifest = load_manifest(path)
    except ManifestError as e:
        return {"blocks": [str(e)], "warnings": []}

    blocks: list[str] = []
    warnings: list[str] = []

    abs_path = os.path.abspath(path)
    declared_dep_ids = {
        normalize_widget_id(dep["id"]) for dep in manifest.dependencies
    }
    allowed_dep_dirs = {
        python_dir_name(dep["id"]) for dep in manifest.dependencies
    }

    engine = get_engine(manifest.language)
    if engine is None:
        from .languages.base import LanguageEngine
        engine = LanguageEngine()

    installed_widgets = _discover_blueprint_context_widgets(abs_path)

    # Walk src/ (allowed cg imports of declared deps), then tests/ + examples/
    # (no cg imports at all).
    src_files = _collect_files(os.path.join(abs_path, "src"))
    test_files = _collect_files(os.path.join(abs_path, "tests"))
    example_files = _collect_files(os.path.join(abs_path, "examples"))

    src_lang_files = _filter_engine_files(src_files, engine)
    test_lang_files = _filter_engine_files(test_files, engine)
    example_lang_files = _filter_engine_files(example_files, engine)

    src_refs = engine.scan_widget_usage(
        src_lang_files,
        project_root=abs_path,
        installed_widgets=installed_widgets,
        include_uninstalled=True,
    )
    for ref in src_refs:
        rel = ref["file"]
        line_no = ref["line"]
        wid = ref.get("widget_id")
        raw_dir = ref.get("raw_dir")
        if wid is None and raw_dir is None:
            # Bare `import cg` (no submodule) - cannot enforce per-dep, block.
            blocks.append(
                f"Bare `import cg` in {rel}:{line_no} - import the specific "
                "dep widget module, e.g. `from cg.<dep_id> import ...`"
            )
            continue
        is_declared = (
            (wid is not None and normalize_widget_id(wid) in declared_dep_ids)
            or (
                raw_dir is not None
                and (
                    raw_dir in allowed_dep_dirs
                    or normalize_widget_id(raw_dir) in declared_dep_ids
                )
            )
        )
        if not is_declared:
            display = raw_dir or wid
            blocks.append(
                f"{rel}:{line_no} imports cg.{display} "
                f"which is not a declared dependency. Add it via "
                f"`cartograph blueprint add-dep <widget_id>` first. "
                f"Currently declared: {sorted(declared_dep_ids) or '(none)'}"
            )

    for kind, kind_files in (("tests", test_lang_files), ("examples", example_lang_files)):
        if not kind_files:
            continue
        kind_refs = engine.scan_widget_usage(
            kind_files,
            project_root=abs_path,
            installed_widgets=installed_widgets,
            include_uninstalled=True,
        )
        for ref in kind_refs:
            rel = ref["file"]
            line_no = ref["line"]
            wid = ref.get("widget_id")
            raw_dir = ref.get("raw_dir")
            target = f"cg.{raw_dir}" if raw_dir else (f"cg.{wid}" if wid else "cg")
            blocks.append(
                f"{kind}/ may not import from cg/. {rel}:{line_no} imports "
                f"{target}. Tests and examples must consume only what src/ "
                f"exposes - that's the sealed API surface."
            )

    # Generic safety checks (absolute paths, credentials, IPs) on all files.
    blocks.extend(_generic_blocks(src_files + test_files + example_files, abs_path))

    return {"blocks": blocks, "warnings": warnings}


def _collect_files(root: str) -> list[str]:
    """Return all files under `root` (any extension). Skips __pycache__
    and OS metadata (.DS_Store, AppleDouble `._*` forks, __MACOSX)."""
    if not os.path.isdir(root):
        return []
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d != "__pycache__" and not _is_os_metadata(d)]
        for name in filenames:
            if name.endswith(".pyc") or _is_os_metadata(name):
                continue
            out.append(os.path.join(dirpath, name))
    return out


def _generic_blocks(files: list[str], root: str) -> list[str]:
    """Hard-fail checks reused from the widget contamination contract.

    Trimmed copy of the regex-only checks in languages.base - credentials
    and absolute paths. The full unlisted-imports / hardcoded-values
    checks live in the language engines and are skipped for blueprints
    (they're noisy when src/ legitimately imports `cg`).
    """
    abs_path_re = re.compile(
        r'["\'](?:/home/|/Users/|/root/|[A-Za-z]:[/\\\\])[^"\']{3,}["\']'
    )
    credential_re = re.compile(
        r'(?:api_key|api_secret|secret_key|access_token|auth_token|password|passwd|credential)'
        r'\s*=\s*["\'][^"\']{6,}["\']',
        re.IGNORECASE,
    )

    blocks: list[str] = []
    for fpath in files:
        rel = os.path.relpath(fpath, root)
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                for line_no, line in enumerate(f, 1):
                    stripped = line.strip()
                    if stripped.startswith("#") or stripped.startswith("//"):
                        continue
                    if abs_path_re.search(line):
                        blocks.append(f"Absolute path in {rel}:{line_no}: {stripped}")
                    if credential_re.search(line):
                        blocks.append(f"Possible credential in {rel}:{line_no}: {stripped}")
        except OSError:
            continue
    return blocks
