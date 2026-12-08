"""Unit tests for Group B (manifest/search-path-indirected) widget usage scanners.

Covers: rust, go, flutter, csharp, java, nim, lean, systemverilog.
"""

import json
import os
from pathlib import Path

from cartograph.languages.csharp import CSharpEngine
from cartograph.languages.flutter import FlutterEngine
from cartograph.languages.go import GoEngine
from cartograph.languages.java import JavaEngine
from cartograph.languages.lean import LeanEngine
from cartograph.languages.nim import NimEngine
from cartograph.languages.rust import RustEngine
from cartograph.languages.systemverilog import SystemVerilogEngine
from cartograph.widget_usage import scan_project_widget_usage


def _write(path: Path, content: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return str(path)


def _install_widget(
    root: Path,
    widget_id: str,
    language: str,
    dir_name: str | None = None,
) -> dict[str, dict]:
    dname = dir_name or widget_id
    wdir = root / "cg" / dname
    wdir.mkdir(parents=True, exist_ok=True)
    meta = {
        "widget_id": widget_id,
        "name": widget_id,
        "version": "1.0.0",
        "language": language,
    }
    _write(wdir / "widget.json", json.dumps(meta))
    return {
        widget_id: {
            "widget_id": widget_id,
            "dir_name": dname,
            "dir_path": str(wdir),
            "language": language,
            "kind": "widget",
        }
    }


# ---------------------------------------------------------------------------
# Rust
# ---------------------------------------------------------------------------


def test_rust_manifest_indirected_and_scope(tmp_path: Path):
    installed = _install_widget(tmp_path, "crypto-hash-rust", "rust")
    _write(
        tmp_path / "cg" / "crypto-hash-rust" / "Cargo.toml",
        '[package]\nname = "crypto-hash"\nversion = "0.1.0"\nedition = "2021"\n',
    )
    _write(
        tmp_path / "Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[dependencies]\n'
        'hasher = { package = "crypto-hash", path = "cg/crypto-hash-rust" }\n',
    )
    rs_file = _write(
        tmp_path / "src" / "main.rs",
        "// use hasher::ignored;\n"
        "/* use crypto_hash::also_ignored; */\n"
        "use hasher::{sha256, blake3 as b3, self};\n"
        "extern crate crypto_hash;\n"
        "\n"
        "struct AuthService {}\n"
        "impl AuthService {\n"
        "    fn login() {\n"
        "        use hasher::verify;\n"
        '        let s = r#"use hasher::in_raw_string;"#;\n'
        "    }\n"
        "}\n",
    )

    refs = RustEngine().scan_widget_usage([rs_file], str(tmp_path), installed)
    assert len(refs) == 3

    by_line = {r["line"]: r for r in refs}
    assert by_line[3]["widget_id"] == "crypto-hash-rust"
    assert by_line[3]["raw_dir"] == "crypto-hash-rust"
    assert by_line[3]["scope"] == "module"
    assert by_line[3]["symbols"] == ["blake3", "sha256"]

    assert by_line[4]["scope"] == "module"
    assert by_line[4]["symbols"] == []

    assert by_line[9]["scope"] == "AuthService.login"
    assert by_line[9]["symbols"] == ["verify"]


def test_rust_include_uninstalled(tmp_path: Path):
    _write(
        tmp_path / "Cargo.toml",
        '[package]\nname = "bp"\nversion = "0.1.0"\n\n'
        '[dependencies]\n'
        'ghost_crate = { path = "cg/ghost_widget" }\n',
    )
    rs_file = _write(
        tmp_path / "src" / "lib.rs",
        'use ghost_crate::run;\n'
        '#[path = "../cg/direct_widget/src/lib.rs"]\n'
        'mod direct;\n',
    )

    engine = RustEngine()
    assert engine.scan_widget_usage([rs_file], str(tmp_path), {}) == []

    refs = engine.scan_widget_usage(
        [rs_file], str(tmp_path), {}, include_uninstalled=True
    )
    assert len(refs) == 2
    assert refs[0]["widget_id"] == "ghost-widget"
    assert refs[0]["raw_dir"] == "ghost_widget"
    assert refs[0]["symbols"] == ["run"]
    assert refs[1]["widget_id"] == "direct-widget"
    assert refs[1]["raw_dir"] == "direct_widget"


# ---------------------------------------------------------------------------
# Go
# ---------------------------------------------------------------------------


def test_go_mod_replace_single_and_block(tmp_path: Path):
    installed = {}
    installed.update(_install_widget(tmp_path, "http-retry-go", "go"))
    installed.update(_install_widget(tmp_path, "json-diff-go", "go"))
    _write(tmp_path / "cg" / "http-retry-go" / "go.mod", "module example.com/httpretry\n\ngo 1.24\n")
    _write(
        tmp_path / "go.mod",
        "module myapp\n\n"
        "go 1.24\n\n"
        "replace example.com/httpretry => ./cg/http-retry-go\n\n"
        "replace (\n"
        "    example.com/jsondiff v0.0.0 => ./cg/json-diff-go\n"
        ")\n",
    )
    go_file = _write(
        tmp_path / "cmd" / "server.go",
        "package main\n\n"
        "// import \"example.com/httpretry/src\"\n"
        'import "example.com/httpretry/src"\n\n'
        "import (\n"
        '    "fmt"\n'
        '    jd "example.com/jsondiff/src"\n'
        ")\n",
    )

    refs = GoEngine().scan_widget_usage([go_file], str(tmp_path), installed)
    assert len(refs) == 2
    assert refs[0]["widget_id"] == "http-retry-go"
    assert refs[0]["line"] == 4
    assert refs[0]["scope"] == "module"
    assert refs[1]["widget_id"] == "json-diff-go"
    assert refs[1]["line"] == 8
    assert refs[1]["scope"] == "module"


def test_go_include_uninstalled(tmp_path: Path):
    _write(
        tmp_path / "go.mod",
        "module bp\nreplace example.com/ghost => ./cg/ghost_go\n",
    )
    go_file = _write(
        tmp_path / "src" / "bp.go",
        'package src\nimport "example.com/ghost/src"\nimport "./cg/direct_go/src"\n',
    )

    engine = GoEngine()
    assert engine.scan_widget_usage([go_file], str(tmp_path), {}) == []

    refs = engine.scan_widget_usage(
        [go_file], str(tmp_path), {}, include_uninstalled=True
    )
    assert {r["widget_id"] for r in refs} == {"ghost-go", "direct-go"}


# ---------------------------------------------------------------------------
# Flutter / Dart
# ---------------------------------------------------------------------------


def test_flutter_pubspec_inline_multiline_and_show(tmp_path: Path):
    installed = {}
    installed.update(_install_widget(tmp_path, "ui-badge-flutter", "flutter"))
    installed.update(_install_widget(tmp_path, "ui-chart-flutter", "flutter"))
    _write(tmp_path / "cg" / "ui-badge-flutter" / "pubspec.yaml", "name: ui_badge\n")
    _write(tmp_path / "cg" / "ui-chart-flutter" / "pubspec.yaml", "name: ui_chart\n")
    _write(
        tmp_path / "pubspec.yaml",
        "name: my_app\n"
        "dependencies:\n"
        "  flutter:\n"
        "    sdk: flutter\n"
        "  ui_badge: { path: cg/ui-badge-flutter }\n"
        "  ui_chart:\n"
        "    path: ./cg/ui-chart-flutter\n",
    )
    dart_file = _write(
        tmp_path / "lib" / "home.dart",
        "// import 'package:ui_badge/ui_badge.dart';\n"
        "import 'package:ui_badge/ui_badge.dart' show Badge, BadgeStyle;\n"
        "export 'package:ui_chart/ui_chart.dart' as chart show LineChart hide Axis;\n",
    )

    refs = FlutterEngine().scan_widget_usage([dart_file], str(tmp_path), installed)
    assert len(refs) == 2
    assert refs[0]["widget_id"] == "ui-badge-flutter"
    assert refs[0]["line"] == 2
    assert refs[0]["symbols"] == ["Badge", "BadgeStyle"]
    assert refs[1]["widget_id"] == "ui-chart-flutter"
    assert refs[1]["line"] == 3
    assert refs[1]["symbols"] == ["LineChart"]

    # Also verify project orchestrator scans Flutter `lib/` glue directory
    proj_refs = scan_project_widget_usage(str(tmp_path))
    assert len(proj_refs) == 2
    assert {r["file"] for r in proj_refs} == {"lib/home.dart"}


def test_flutter_include_uninstalled(tmp_path: Path):
    dart_file = _write(
        tmp_path / "lib" / "app.dart",
        "import '../cg/uninstalled_ui/src/btn.dart';\n",
    )
    engine = FlutterEngine()
    assert engine.scan_widget_usage([dart_file], str(tmp_path), {}) == []

    refs = engine.scan_widget_usage(
        [dart_file], str(tmp_path), {}, include_uninstalled=True
    )
    assert len(refs) == 1
    assert refs[0]["widget_id"] == "uninstalled-ui"
    assert refs[0]["raw_dir"] == "uninstalled_ui"


# ---------------------------------------------------------------------------
# C#
# ---------------------------------------------------------------------------


def test_csharp_csproj_and_usings(tmp_path: Path):
    installed = _install_widget(tmp_path, "auth-token-csharp", "csharp")
    _write(
        tmp_path / "cg" / "auth-token-csharp" / "src" / "auth-token-csharp.csproj",
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        "  <PropertyGroup>\n"
        "    <RootNamespace>AuthTokenWidget</RootNamespace>\n"
        "  </PropertyGroup>\n"
        "</Project>\n",
    )
    _write(
        tmp_path / "cg" / "auth-token-csharp" / "src" / "Signer.cs",
        "namespace AuthTokenWidget.Signing;\npublic class Signer {}\n",
    )
    _write(
        tmp_path / "App.csproj",
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        "  <ItemGroup>\n"
        '    <ProjectReference Include="cg\\auth-token-csharp\\src\\auth-token-csharp.csproj" />\n'
        "  </ItemGroup>\n"
        "</Project>\n",
    )
    cs_file = _write(
        tmp_path / "Program.cs",
        "// using AuthTokenWidget;\n"
        "global using AuthTokenWidget;\n"
        "using static AuthTokenWidget.Signing.Signer;\n"
        "namespace MyApp {\n"
        "    using AliasSigner = AuthTokenWidget.Signing.Signer;\n"
        "    class App {\n"
        "        void Run() {\n"
        "            using var stream = Open();\n"
        "        }\n"
        "    }\n"
        "}\n",
    )

    refs = CSharpEngine().scan_widget_usage([cs_file], str(tmp_path), installed)
    assert len(refs) == 3
    assert refs[0]["line"] == 2
    assert refs[0]["scope"] == "module"
    assert refs[0]["symbols"] == []
    assert refs[1]["line"] == 3
    assert refs[1]["symbols"] == ["Signer"]
    assert refs[2]["line"] == 5
    assert refs[2]["scope"] == "MyApp"
    assert refs[2]["symbols"] == ["Signer"]


def test_csharp_include_uninstalled(tmp_path: Path):
    _write(
        tmp_path / "Blueprint.csproj",
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        "  <ItemGroup>\n"
        '    <ProjectReference Include="cg/ghost_cs/src/GhostCs.csproj" />\n'
        "  </ItemGroup>\n"
        "</Project>\n",
    )
    cs_file = _write(tmp_path / "src" / "Bp.cs", "using GhostCs;\n")
    engine = CSharpEngine()
    assert engine.scan_widget_usage([cs_file], str(tmp_path), {}) == []

    refs = engine.scan_widget_usage(
        [cs_file], str(tmp_path), {}, include_uninstalled=True
    )
    assert len(refs) == 1
    assert refs[0]["widget_id"] == "ghost-cs"
    assert refs[0]["raw_dir"] == "ghost_cs"


# ---------------------------------------------------------------------------
# Java
# ---------------------------------------------------------------------------


def test_java_gradle_and_pom_imports(tmp_path: Path):
    installed = _install_widget(tmp_path, "rate-limiter-java", "java")
    _write(
        tmp_path / "cg" / "rate-limiter-java" / "src" / "RateLimiter.java",
        "package com.cartograph.ratelimit;\npublic class RateLimiter {}\n",
    )
    _write(
        tmp_path / "build.gradle",
        "sourceSets {\n  main {\n    java { srcDirs = ['src', 'cg/rate-limiter-java/src'] }\n  }\n}\n",
    )
    java_file = _write(
        tmp_path / "src" / "Api.java",
        "// import com.cartograph.ratelimit.RateLimiter;\n"
        "import com.cartograph.ratelimit.RateLimiter;\n"
        "import static com.cartograph.ratelimit.RateLimiter.check;\n"
        "import com.cartograph.ratelimit.*;\n",
    )

    refs = JavaEngine().scan_widget_usage([java_file], str(tmp_path), installed)
    assert len(refs) == 3
    assert refs[0]["line"] == 2
    assert refs[0]["symbols"] == ["RateLimiter"]
    assert refs[1]["line"] == 3
    assert refs[1]["symbols"] == ["check"]
    assert refs[2]["line"] == 4
    assert refs[2]["symbols"] == []


def test_java_include_uninstalled_pom(tmp_path: Path):
    _write(
        tmp_path / "pom.xml",
        "<project><build><sourceDirectory>cg/ghost_java/src</sourceDirectory></build></project>\n",
    )
    java_file = _write(tmp_path / "src" / "Main.java", "import ghost_java.Helper;\n")
    engine = JavaEngine()
    assert engine.scan_widget_usage([java_file], str(tmp_path), {}) == []

    refs = engine.scan_widget_usage(
        [java_file], str(tmp_path), {}, include_uninstalled=True
    )
    assert len(refs) == 1
    assert refs[0]["widget_id"] == "ghost-java"
    assert refs[0]["raw_dir"] == "ghost_java"
    assert refs[0]["symbols"] == ["Helper"]


# ---------------------------------------------------------------------------
# Nim
# ---------------------------------------------------------------------------


def test_nim_cfg_paths_direct_and_scope(tmp_path: Path):
    installed = _install_widget(tmp_path, "csv-parse-nim", "nim")
    _write(tmp_path / "cg" / "csv-parse-nim" / "src" / "csv_parse_lib.nim", "func parse*(s: string): string = s\n")
    _write(tmp_path / "nim.cfg", '--path:"cg/csv-parse-nim/src"\n')
    nim_file = _write(
        tmp_path / "src" / "app.nim",
        "# import csv_parse_lib\n"
        "#[ from csv_parse_lib import parse ]#\n"
        "import std/strutils, csv_parse_lib\n"
        "from csv_parse_lib import parse, splitRow\n"
        "proc handleRequest() =\n"
        "  import cg/csv-parse-nim/src/csv_parse_lib\n",
    )

    refs = NimEngine().scan_widget_usage([nim_file], str(tmp_path), installed)
    assert len(refs) == 3
    assert refs[0]["line"] == 3
    assert refs[0]["scope"] == "module"
    assert refs[0]["symbols"] == []
    assert refs[1]["line"] == 4
    assert refs[1]["symbols"] == ["parse", "splitRow"]
    assert refs[2]["line"] == 6
    assert refs[2]["scope"] == "handleRequest"


def test_nim_include_uninstalled(tmp_path: Path):
    _write(tmp_path / "config.nims", 'switch("path", "cg/ghost_nim/src")\n')
    nim_file = _write(
        tmp_path / "src" / "bp.nim",
        "import ghost_nim_lib\n"
        "import cg/direct_nim/src/helper\n",
    )
    engine = NimEngine()
    assert engine.scan_widget_usage([nim_file], str(tmp_path), {}) == []

    refs = engine.scan_widget_usage(
        [nim_file], str(tmp_path), {}, include_uninstalled=True
    )
    assert {r["widget_id"] for r in refs} == {"ghost-nim", "direct-nim"}


# ---------------------------------------------------------------------------
# Lean
# ---------------------------------------------------------------------------


def test_lean_lakefile_toml_and_lean(tmp_path: Path):
    installed = {}
    installed.update(_install_widget(tmp_path, "nat-bounds-lean", "lean"))
    installed.update(_install_widget(tmp_path, "list-sort-lean", "lean"))
    _write(
        tmp_path / "cg" / "nat-bounds-lean" / "lakefile.toml",
        'name = "NatBounds"\n[[lean_lib]]\nname = "NatBounds"\nsrcDir = "src"\n',
    )
    _write(
        tmp_path / "lakefile.toml",
        'name = "app"\n\n[[require]]\nname = "NatBounds"\npath = "cg/nat-bounds-lean"\n',
    )
    _write(
        tmp_path / "lakefile.lean",
        'require ListSort from "cg/list-sort-lean"\n',
    )
    lean_file = _write(
        tmp_path / "src" / "Main.lean",
        "-- import NatBounds\n"
        "/- import ListSort -/\n"
        "import NatBounds\n"
        "import ListSort.Lemmas\n",
    )

    refs = LeanEngine().scan_widget_usage([lean_file], str(tmp_path), installed)
    assert len(refs) == 2
    assert refs[0]["widget_id"] == "nat-bounds-lean"
    assert refs[0]["line"] == 3
    assert refs[0]["symbols"] == []
    assert refs[1]["widget_id"] == "list-sort-lean"
    assert refs[1]["line"] == 4
    assert refs[1]["symbols"] == ["Lemmas"]


def test_lean_include_uninstalled(tmp_path: Path):
    _write(
        tmp_path / "lakefile.toml",
        'name = "bp"\n[[require]]\nname = "GhostLib"\npath = "cg/ghost_lean"\n',
    )
    lean_file = _write(tmp_path / "src" / "Bp.lean", "import GhostLib.Core\n")
    engine = LeanEngine()
    assert engine.scan_widget_usage([lean_file], str(tmp_path), {}) == []

    refs = engine.scan_widget_usage(
        [lean_file], str(tmp_path), {}, include_uninstalled=True
    )
    assert len(refs) == 1
    assert refs[0]["widget_id"] == "ghost-lean"
    assert refs[0]["raw_dir"] == "ghost_lean"
    assert refs[0]["symbols"] == ["Core"]


# ---------------------------------------------------------------------------
# SystemVerilog
# ---------------------------------------------------------------------------


def test_systemverilog_extensions_include_pkg_and_inst(tmp_path: Path):
    engine = SystemVerilogEngine()
    assert engine.source_extensions() == ("sv", "svh", "v")

    installed = _install_widget(tmp_path, "sync-fifo-sv", "systemverilog")
    _write(
        tmp_path / "cg" / "sync-fifo-sv" / "src" / "fifo_pkg.sv",
        "package fifo_pkg;\n  localparam int DEPTH = 16;\nendpackage\n",
    )
    _write(
        tmp_path / "cg" / "sync-fifo-sv" / "src" / "sync_fifo.sv",
        "module sync_fifo #(parameter int W = 8) (input logic clk);\nendmodule\n",
    )
    sv_file = _write(
        tmp_path / "rtl" / "top.sv",
        '// `include "cg/sync-fifo-sv/src/fifo_pkg.sv"\n'
        '`include "cg/sync-fifo-sv/src/fifo_pkg.sv"\n'
        "module top (input logic clk);\n"
        "  import fifo_pkg::DEPTH;\n"
        "  /* sync_fifo u_commented (.clk(clk)); */\n"
        "  sync_fifo #(.W(16)) u_fifo (\n"
        "    .clk(clk)\n"
        "  );\n"
        "endmodule\n",
    )

    refs = engine.scan_widget_usage([sv_file], str(tmp_path), installed)
    assert len(refs) == 3

    by_line = {r["line"]: r for r in refs}
    assert by_line[2]["scope"] == "module"
    assert by_line[2]["symbols"] == []

    assert by_line[4]["scope"] == "top"
    assert by_line[4]["symbols"] == ["DEPTH"]

    assert by_line[6]["scope"] == "top"
    assert by_line[6]["symbols"] == ["sync_fifo"]


def test_systemverilog_include_uninstalled(tmp_path: Path):
    sv_file = _write(
        tmp_path / "rtl" / "top.v",
        '`include "../cg/ghost_rtl/src/defs.svh"\n',
    )
    engine = SystemVerilogEngine()
    assert engine.scan_widget_usage([sv_file], str(tmp_path), {}) == []

    refs = engine.scan_widget_usage(
        [sv_file], str(tmp_path), {}, include_uninstalled=True
    )
    assert len(refs) == 1
    assert refs[0]["widget_id"] == "ghost-rtl"
    assert refs[0]["raw_dir"] == "ghost_rtl"
