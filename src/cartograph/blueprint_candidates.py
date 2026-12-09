"""
Blueprint candidate detection from project glue-code widget co-usage.

Scans non-test project glue code via `scan_project_widget_usage`, groups
co-used widgets of the same language, and ranks candidate widget tuples
using a 3-tier scoring model:

  1. Scope-level co-usage (scope != "module"): 3.0 per distinct (file, scope)
  2. Cohesive facade module (file with 2..5 widgets): 2.0 per cohesive file
  3. Repeated tuple across files (>= 2 non-entry-point files): 1.2 * (file_count - 1)

Entry-point basenames (cli, main, app, server, etc.) and hub files importing
>= 6 distinct widgets at module scope receive a 0.25x dampening multiplier.
Redundant sub-tuples with no extra file or scope support are consolidated
into their maximal superset.
"""

from __future__ import annotations

import json
import os
from collections import defaultdict

_ENTRY_POINT_STEMS = frozenset({
    "cli",
    "main",
    "__main__",
    "app",
    "server",
    "index",
    "wsgi",
    "asgi",
    "manage",
    "setup",
    "conftest",
    "routes",
    "urls",
    "router",
    "bootstrap",
    "__init__",
})

_TEST_DIR_NAMES = frozenset({"tests", "__tests__"})

_DAMPENING_FACTOR = 0.25
_HUB_MODULE_WIDGET_THRESHOLD = 6
_COHESIVE_MIN_WIDGETS = 2
_COHESIVE_MAX_WIDGETS = 5

_SCORE_SCOPE_COUSAGE = 3.0
_SCORE_COHESIVE_FACADE = 2.0
_SCORE_REPEATED_FILE_STEP = 1.2


def _is_test_file(rel_posix_path: str) -> bool:
    """Return True if the relative POSIX path looks like a test file."""
    parts = rel_posix_path.split("/")
    for part in parts[:-1]:
        if part.lower() in _TEST_DIR_NAMES:
            return True
    base = parts[-1].lower()
    stem = os.path.splitext(base)[0]
    if base.startswith("test_"):
        return True
    if stem.endswith("_test"):
        return True
    if ".spec." in base or ".test." in base:
        return True
    return False


def _is_entry_point_name(rel_posix_path: str) -> bool:
    """Return True if the file's stem is a known entry-point / hub basename."""
    base = rel_posix_path.rsplit("/", 1)[-1]
    stem = os.path.splitext(base)[0].lower()
    return stem in _ENTRY_POINT_STEMS


def _installed_blueprint_dep_sets(project_root: str) -> list[frozenset[str]]:
    """Return dependency sets of all blueprints installed under <project_root>/cg/."""
    from .engine import DEFAULT_INSTALL_DIR, normalize_widget_id

    cg_root = os.path.join(project_root, DEFAULT_INSTALL_DIR)
    if not os.path.isdir(cg_root):
        return []

    dep_sets: list[frozenset[str]] = []
    for entry in os.listdir(cg_root):
        bjson = os.path.join(cg_root, entry, "blueprint.json")
        if not os.path.isfile(bjson):
            continue
        try:
            with open(bjson, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        deps = frozenset(
            normalize_widget_id(d["id"])
            for d in (data.get("dependencies") or [])
            if isinstance(d, dict) and d.get("id")
        )
        if deps:
            dep_sets.append(deps)
    return dep_sets


def _is_covered_by_blueprint(
    tuple_set: frozenset[str],
    bp_dep_sets: list[frozenset[str]],
) -> bool:
    """Return True if any installed blueprint already covers all widgets in tuple_set."""
    return any(tuple_set <= bp_deps for bp_deps in bp_dep_sets)


def _count_scanned_glue_files(project_root: str, language: str | None) -> int:
    """Count non-test project glue files considered during scanning."""
    from .widget_usage import collect_project_glue_files

    files_by_lang = collect_project_glue_files(project_root)
    seen: set[str] = set()
    for lang, file_list in files_by_lang.items():
        if language and lang != language:
            continue
        for fpath in file_list:
            rel = os.path.relpath(fpath, project_root).replace(os.sep, "/")
            if not _is_test_file(rel):
                seen.add(rel)
    return len(seen)


def _collect_trail_candidates(
    abs_root: str,
    norm_lang: str | None,
    max_items: int | None,
) -> list[dict]:
    try:
        from .trails import blueprint_graduation_candidates
        items = blueprint_graduation_candidates(
            project_root=abs_root,
            language=norm_lang,
        )
        if max_items is not None:
            items = items[:max_items]
        return items
    except Exception:
        return []


def find_blueprint_candidates(
    project_root: str,
    *,
    language: str | None = None,
    min_widgets: int = 2,
    limit: int | None = 10,
) -> dict:
    """Analyze project glue code and rank candidate widget tuples for blueprints.

    Returns:
        {
            "status": "success",
            "project_root": str,
            "scanned_files": int,
            "installed_widgets": int,
            "candidates": list[dict],
        }
    """
    from .engine import normalize_language, normalize_widget_id
    from .widget_usage import discover_installed_widgets, scan_project_widget_usage

    abs_root = os.path.abspath(project_root)
    norm_lang = normalize_language(language) if language else None
    min_w = max(2, int(min_widgets))
    max_items = None if limit is None else max(0, int(limit))

    installed = discover_installed_widgets(abs_root, include_blueprints=False)
    if norm_lang:
        installed_filtered = {
            wid: info
            for wid, info in installed.items()
            if normalize_language(info.get("language", "")) == norm_lang
        }
    else:
        installed_filtered = installed

    if len(installed_filtered) < min_w:
        return {
            "status": "success",
            "project_root": abs_root,
            "scanned_files": 0,
            "installed_widgets": len(installed_filtered),
            "candidates": [],
            "trail_candidates": _collect_trail_candidates(abs_root, norm_lang, max_items),
        }

    refs = scan_project_widget_usage(abs_root, include_blueprints=False)
    scanned_files = _count_scanned_glue_files(abs_root, norm_lang)
    bp_dep_sets = _installed_blueprint_dep_sets(abs_root)

    # Track module-scope widget counts across all installed widgets per file
    # for hub dampening (>= 6 distinct widgets at module scope).
    module_widgets_by_file: dict[str, set[str]] = defaultdict(set)
    # Per-language groupings:
    # lang -> file -> set[widget_id]
    file_widgets_by_lang: dict[str, dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    # lang -> (file, scope) -> set[widget_id]  (scope != "module")
    scope_widgets_by_lang: dict[str, dict[tuple[str, str], set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )

    for ref in refs:
        wid = ref.get("widget_id")
        if not wid:
            continue
        wid = normalize_widget_id(wid)
        if wid not in installed:
            continue
        rel_file = ref["file"]
        if _is_test_file(rel_file):
            continue
        scope = ref.get("scope") or "module"
        if scope == "module":
            module_widgets_by_file[rel_file].add(wid)

        if wid not in installed_filtered:
            continue
        wlang = normalize_language(installed_filtered[wid].get("language", ""))
        file_widgets_by_lang[wlang][rel_file].add(wid)
        if scope != "module":
            scope_widgets_by_lang[wlang][(rel_file, scope)].add(wid)

    all_candidates: list[dict] = []

    for wlang in sorted(file_widgets_by_lang.keys()):
        file_map = file_widgets_by_lang[wlang]
        scope_map = scope_widgets_by_lang[wlang]

        is_dampened: dict[str, bool] = {}
        for fpath in file_map:
            is_dampened[fpath] = (
                _is_entry_point_name(fpath)
                or len(module_widgets_by_file.get(fpath, ())) >= _HUB_MODULE_WIDGET_THRESHOLD
            )

        # Generate candidate widget sets from:
        # 1. Non-module scopes with >= min_w widgets
        # 2. Individual files with >= min_w widgets
        # 3. Pairwise intersections of files with >= min_w shared widgets
        raw_sets: set[frozenset[str]] = set()
        for wset in scope_map.values():
            if len(wset) >= min_w:
                raw_sets.add(frozenset(wset))
        file_items = list(file_map.items())
        for _, wset in file_items:
            if len(wset) >= min_w:
                raw_sets.add(frozenset(wset))
        for i in range(len(file_items)):
            wset_i = file_items[i][1]
            if len(wset_i) < min_w:
                continue
            for j in range(i + 1, len(file_items)):
                inter = wset_i & file_items[j][1]
                if len(inter) >= min_w:
                    raw_sets.add(frozenset(inter))

        scored_lang: list[dict] = []
        for tset in raw_sets:
            if _is_covered_by_blueprint(tset, bp_dep_sets):
                continue

            supporting_files = {
                f for f, wset in file_map.items() if tset <= wset
            }
            supporting_scopes = {
                fs for fs, wset in scope_map.items() if tset <= wset
            }

            score = 0.0
            reasons: list[str] = []

            # Tier 1: Scope-level co-usage (3.0 per distinct (file, scope), dampened if hub/entry)
            if supporting_scopes:
                tier1 = 0.0
                for fpath, _ in supporting_scopes:
                    mult = _DAMPENING_FACTOR if is_dampened[fpath] else 1.0
                    tier1 += _SCORE_SCOPE_COUSAGE * mult
                score += tier1
                n_scopes = len(supporting_scopes)
                reasons.append(
                    f"{n_scopes} scope{'s' if n_scopes != 1 else ''}"
                )

            # Tier 2: Cohesive facade module (file with 2..5 widgets)
            cohesive_clean = 0
            cohesive_dampened = 0
            for fpath in supporting_files:
                fcount = len(file_map[fpath])
                if _COHESIVE_MIN_WIDGETS <= fcount <= _COHESIVE_MAX_WIDGETS:
                    if is_dampened[fpath]:
                        cohesive_dampened += 1
                    else:
                        cohesive_clean += 1
            if cohesive_clean or cohesive_dampened:
                score += (
                    cohesive_clean * _SCORE_COHESIVE_FACADE
                    + cohesive_dampened * _SCORE_COHESIVE_FACADE * _DAMPENING_FACTOR
                )
                if cohesive_clean:
                    reasons.append(
                        f"{cohesive_clean} cohesive module{'s' if cohesive_clean != 1 else ''}"
                    )
                if cohesive_dampened:
                    reasons.append(
                        f"{cohesive_dampened} entry-point file{'s' if cohesive_dampened != 1 else ''} (dampened)"
                    )

            # Tier 3: Repeated tuple across >= 2 non-entry-point files
            clean_files = [f for f in supporting_files if not is_dampened[f]]
            if len(clean_files) >= 2:
                score += _SCORE_REPEATED_FILE_STEP * (len(clean_files) - 1)
                reasons.append(f"repeated across {len(clean_files)} files")

            if score <= 0.0:
                continue

            widgets_sorted = sorted(tset)
            scored_lang.append({
                "widgets": widgets_sorted,
                "language": wlang,
                "score": round(score, 2),
                "file_count": len(supporting_files),
                "files": sorted(supporting_files),
                "scopes": sorted(f"{f}::{s}" for f, s in supporting_scopes),
                "reasons": reasons,
                "_wset": tset,
                "_files": supporting_files,
                "_scopes": supporting_scopes,
            })

        # Maximal tuple consolidation: suppress any sub-tuple whose supporting
        # files and supporting scopes are subsets of a strictly larger tuple.
        consolidated: list[dict] = []
        for cand in scored_lang:
            is_redundant = False
            for other in scored_lang:
                if cand is other:
                    continue
                if (
                    cand["_wset"] < other["_wset"]
                    and cand["_files"] <= other["_files"]
                    and cand["_scopes"] <= other["_scopes"]
                ):
                    is_redundant = True
                    break
            if not is_redundant:
                consolidated.append({
                    "widgets": cand["widgets"],
                    "language": cand["language"],
                    "score": cand["score"],
                    "file_count": cand["file_count"],
                    "files": cand["files"],
                    "scopes": cand["scopes"],
                    "reasons": cand["reasons"],
                })

        all_candidates.extend(consolidated)

    all_candidates.sort(
        key=lambda c: (-c["score"], -len(c["widgets"]), c["widgets"])
    )

    if max_items is not None:
        all_candidates = all_candidates[:max_items]

    return {
        "status": "success",
        "project_root": abs_root,
        "scanned_files": scanned_files,
        "installed_widgets": len(installed_filtered),
        "candidates": all_candidates,
        "trail_candidates": _collect_trail_candidates(abs_root, norm_lang, max_items),
    }


def format_candidates_table(result: dict) -> str:
    """Format blueprint candidates output as an aligned human-readable ranking."""
    candidates = result.get("candidates") or []
    trail_candidates = result.get("trail_candidates") or []
    scanned = result.get("scanned_files", 0)
    installed = result.get("installed_widgets", 0)

    if not candidates and not trail_candidates:
        return (
            f"No blueprint candidates found "
            f"(scanned {scanned} glue file{'s' if scanned != 1 else ''}, "
            f"{installed} installed widget{'s' if installed != 1 else ''})."
        )

    lines: list[str] = []
    if candidates:
        lines.extend([
            f"Blueprint candidates ({len(candidates)} found; "
            f"scanned {scanned} glue file{'s' if scanned != 1 else ''}, "
            f"{installed} installed widget{'s' if installed != 1 else ''}):",
            "",
        ])

        rank_w = max(4, len(str(len(candidates))) + 1)
        score_w = 6
        lang_w = max(8, max(len(c["language"]) for c in candidates))

        header = (
            f"  {'RANK':<{rank_w}}  {'SCORE':>{score_w}}  {'LANGUAGE':<{lang_w}}  "
            f"WIDGETS"
        )
        lines.append(header)
        lines.append("  " + "-" * (len(header) - 2))

        for idx, cand in enumerate(candidates, 1):
            widgets_str = ", ".join(cand["widgets"])
            reasons_str = "; ".join(cand.get("reasons") or [])
            lines.append(
                f"  #{idx:<{rank_w - 1}}  {cand['score']:>{score_w}.2f}  "
                f"{cand['language']:<{lang_w}}  {widgets_str}"
            )
            detail_parts = []
            if reasons_str:
                detail_parts.append(reasons_str)
            if cand.get("files"):
                preview = ", ".join(cand["files"][:3])
                if len(cand["files"]) > 3:
                    preview += f" (+{len(cand['files']) - 3} more)"
                detail_parts.append(f"files: {preview}")
            if detail_parts:
                indent = " " * (2 + rank_w + 2 + score_w + 2 + lang_w + 2)
                lines.append(f"{indent}[{' | '.join(detail_parts)}]")

    if trail_candidates:
        if lines:
            lines.append("")
        lines.append(f"Trail-based blueprint candidates ({len(trail_candidates)} found):")
        lines.append("")
        for idx, tc in enumerate(trail_candidates, 1):
            widgets_str = ", ".join(tc.get("widgets") or [])
            lines.append(
                f"  #{idx}  {tc['trail_id']} "
                f"({tc['walk_count']} walks across {tc['project_count']} projects) - {tc['intent']}"
            )
            lines.append(f"      widgets: {widgets_str}")

    lines.append("")
    lines.append(
        "Tip: run `cartograph blueprint create <name> --language <lang>` "
        "then `cartograph blueprint add-dep <widget_id> --path <bp>`."
    )
    return "\n".join(lines)
