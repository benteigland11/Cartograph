"""Unit tests for base widget-usage helpers, widget_usage orchestrator,
and all Group A (direct cg/ import) language engines.
"""

from __future__ import annotations

import json
import os

from cartograph.languages import get_engine
from cartograph.languages.base import LanguageEngine
from cartograph.widget_usage import (
    collect_project_glue_files,
    discover_installed_widgets,
    scan_project_widget_usage,
)


def _write(path: str, content: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def _make_widget(
    project_root: str,
    dir_name: str,
    widget_id: str,
    language: str,
    *,
    kind: str = "widget",
) -> str:
    wdir = os.path.join(project_root, "cg", dir_name)
    os.makedirs(os.path.join(wdir, "src"), exist_ok=True)
    if kind == "blueprint":
        manifest = {
            "id": widget_id,
            "name": widget_id,
            "language": language,
            "version": "1.0.0",
            "dependencies": [],
        }
        _write(os.path.join(wdir, "blueprint.json"), json.dumps(manifest))
    else:
        manifest = {
            "meta": {"id": widget_id, "name": widget_id},
            "tech_stack": {"language": language},
        }
        _write(os.path.join(wdir, "widget.json"), json.dumps(manifest))
    return wdir


# ------------------------------------------------------------------ base.py helpers


def test_base_source_extensions():
    class SingleExt(LanguageEngine):
        file_ext = "py"

    class MultiExt(LanguageEngine):
        file_ext = "js"
        usage_extensions = ("js", ".JSX", "mjs")

    assert SingleExt().source_extensions() == ("py",)
    assert MultiExt().source_extensions() == ("js", "jsx", "mjs")
    assert LanguageEngine().source_extensions() == ()
    assert LanguageEngine().scan_widget_usage([], "/tmp") == []


def test_base_resolve_cg_dir():
    installed = {
        "auth-token-python": {
            "widget_id": "auth-token-python",
            "dir_name": "auth_token_python",
            "dir_path": "/proj/cg/auth_token_python",
            "language": "python",
            "kind": "widget",
        },
        "custom-widget-js": {
            "widget_id": "custom-widget-js",
            "dir_name": "cg-custom-widget-js",
            "dir_path": "/proj/cg/cg-custom-widget-js",
            "language": "javascript",
            "kind": "widget",
        },
    }
    assert LanguageEngine._resolve_cg_dir("auth_token_python", installed, False) == (
        "auth-token-python",
        "auth_token_python",
    )
    assert LanguageEngine._resolve_cg_dir("auth-token-python", installed, False) == (
        "auth-token-python",
        "auth-token-python",
    )
    assert LanguageEngine._resolve_cg_dir("cg-custom-widget-js", installed, False) == (
        "custom-widget-js",
        "cg-custom-widget-js",
    )
    assert LanguageEngine._resolve_cg_dir("missing_widget", installed, False) is None
    assert LanguageEngine._resolve_cg_dir("missing_widget", installed, True) == (
        "missing-widget",
        "missing_widget",
    )
    assert LanguageEngine._resolve_cg_dir("", installed, True) is None


def test_base_make_usage_ref():
    ref = LanguageEngine._make_usage_ref(
        "/proj/src/app/main.py",
        "/proj",
        12,
        "",
        "my-widget",
        "my_widget",
        ["b", "a", "a", ""],
    )
    assert ref == {
        "file": "src/app/main.py",
        "line": 12,
        "scope": "module",
        "widget_id": "my-widget",
        "raw_dir": "my_widget",
        "symbols": ["a", "b"],
    }


def test_base_infer_brace_scope():
    code = """\
// top level
class AuthService {
  login(user) {
    const x = "{ not a brace }";
    // { also not a brace
    doWork();
  }
}

const handleReq = async (req) => {
  run();
};
"""
    lines = code.splitlines()
    assert LanguageEngine._infer_brace_scope(lines, 0) == "module"
    assert LanguageEngine._infer_brace_scope(lines, 5) == "AuthService.login"
    assert LanguageEngine._infer_brace_scope(lines, 10) == "handleReq"


# ------------------------------------------------------------------ widget_usage.py


def test_discover_and_collect_glue_preserves_lib(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "alpha_python", "alpha-python", "python")
    _make_widget(root, "bp_combo_python", "bp-combo-python", "python", kind="blueprint")
    _write(os.path.join(root, "cg", ".hidden", "widget.json"), "{}")

    w_only = discover_installed_widgets(root, include_blueprints=False)
    assert list(w_only.keys()) == ["alpha-python"]
    assert w_only["alpha-python"]["dir_name"] == "alpha_python"

    w_and_bp = discover_installed_widgets(root, include_blueprints=True)
    assert sorted(w_and_bp.keys()) == ["alpha-python", "bp-combo-python"]
    assert w_and_bp["bp-combo-python"]["kind"] == "blueprint"

    # Glue files in lib/ must be preserved; cg/, node_modules/, __pycache__/, *.egg-info/ excluded
    lib_py = _write(os.path.join(root, "lib", "app.py"), "from cg.alpha_python.src.a import run\n")
    _write(os.path.join(root, "cg", "alpha_python", "src", "a.py"), "def run(): pass\n")
    _write(os.path.join(root, "node_modules", "pkg", "index.js"), "require('cg/x')\n")
    _write(os.path.join(root, "__pycache__", "cached.py"), "import cg.alpha_python\n")
    _write(os.path.join(root, "foo.egg-info", "meta.py"), "import cg.alpha_python\n")
    _write(os.path.join(root, "lib", "._app.py"), "import cg.alpha_python\n")

    grouped = collect_project_glue_files(root)
    assert grouped == {"python": [lib_py]}

    refs = scan_project_widget_usage(root)
    assert len(refs) == 1
    assert refs[0]["file"] == "lib/app.py"
    assert refs[0]["widget_id"] == "alpha-python"
    assert refs[0]["symbols"] == ["run"]


def test_scan_project_widget_usage_empty_project(tmp_path):
    _write(os.path.join(str(tmp_path), "app.py"), "import os\n")
    assert scan_project_widget_usage(str(tmp_path)) == []


# ------------------------------------------------------------------ Python, Blender, KiCad


def test_python_scanner_ast_scopes_importlib_and_immunity(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "alpha_python", "alpha-python", "python")
    _make_widget(root, "beta_python", "beta-python", "python")
    installed = discover_installed_widgets(root)

    src = _write(
        os.path.join(root, "app.py"),
        '''\
import importlib
from importlib import import_module
from cg.alpha_python.src.core import parse, render
import cg.beta_python.src.util as util
from cg import alpha_python
# from cg.alpha_python.src.core import fake_comment
LITERAL = "from cg.alpha_python.src.core import fake_string"

class Service:
    async def handle(self):
        from cg.beta_python.src.util import helper
        importlib.import_module("cg.alpha_python.src.dynamic")
        import_module(name="cg.beta_python.src.kw")

def top_fn():
    import cg
    from cg.uninstalled_python.src.x import ghost
''',
    )

    eng = get_engine("python")
    refs = eng.scan_widget_usage([src], root, installed_widgets=installed, include_uninstalled=False)
    # Comments, strings, bare `import cg`, and uninstalled_python are excluded
    assert [(r["line"], r["scope"], r["widget_id"], r["raw_dir"], r["symbols"]) for r in refs] == [
        (3, "module", "alpha-python", "alpha_python", ["parse", "render"]),
        (4, "module", "beta-python", "beta_python", []),
        (5, "module", "alpha-python", "alpha_python", []),
        (11, "Service.handle", "beta-python", "beta_python", ["helper"]),
        (12, "Service.handle", "alpha-python", "alpha_python", []),
        (13, "Service.handle", "beta-python", "beta_python", []),
    ]

    refs_all = eng.scan_widget_usage(
        [src], root, installed_widgets=installed, include_uninstalled=True
    )
    uninstalled_hits = [
        (r["line"], r["scope"], r["widget_id"], r["raw_dir"], r["symbols"])
        for r in refs_all
        if r["line"] >= 16
    ]
    assert uninstalled_hits == [
        (16, "top_fn", None, None, []),
        (17, "top_fn", "uninstalled-python", "uninstalled_python", ["ghost"]),
    ]


def test_python_scanner_syntax_error_fallback(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "alpha_python", "alpha-python", "python")
    installed = discover_installed_widgets(root)

    bad_py = _write(
        os.path.join(root, "broken.py"),
        """\
from cg.alpha_python.src.core import foo, bar as baz
# from cg.alpha_python.src.core import commented
import cg
def broken(
""",
    )
    eng = get_engine("python")
    refs = eng.scan_widget_usage([bad_py], root, installed_widgets=installed, include_uninstalled=True)
    assert [(r["line"], r["widget_id"], r["raw_dir"], r["symbols"]) for r in refs] == [
        (1, "alpha-python", "alpha_python", ["bar", "foo"]),
        (3, None, None, []),
    ]


def test_blender_and_kicad_delegate_to_python(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "mesh_gen_blender", "mesh-gen-blender", "blender")
    _make_widget(root, "via_stitch_kicad", "via-stitch-kicad", "kicad")
    installed = discover_installed_widgets(root)

    f_blend = _write(
        os.path.join(root, "scene.py"),
        "from cg.mesh_gen_blender.src.mesh import make_box\n",
    )
    f_kicad = _write(
        os.path.join(root, "board.py"),
        "from cg.via_stitch_kicad.src.via import add_vias\n",
    )

    b_refs = get_engine("blender").scan_widget_usage([f_blend], root, installed_widgets=installed)
    assert len(b_refs) == 1
    assert b_refs[0]["widget_id"] == "mesh-gen-blender"
    assert b_refs[0]["symbols"] == ["make_box"]

    k_refs = get_engine("kicad").scan_widget_usage([f_kicad], root, installed_widgets=installed)
    assert len(k_refs) == 1
    assert k_refs[0]["widget_id"] == "via-stitch-kicad"
    assert k_refs[0]["symbols"] == ["add_vias"]

    # Project-wide scan uses canonical python engine once without double-scanning
    all_refs = scan_project_widget_usage(root)
    assert {(r["file"], r["widget_id"]) for r in all_refs} == {
        ("scene.py", "mesh-gen-blender"),
        ("board.py", "via-stitch-kicad"),
    }


# ------------------------------------------------------------------ JS / TS / Angular


def test_js_ts_angular_scanner_and_manifests(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "date-fmt-js", "date-fmt-js", "javascript")
    _make_widget(root, "http-client-ts", "http-client-ts", "typescript")
    _make_widget(root, "modal-angular", "modal-angular", "angular")
    installed = discover_installed_widgets(root)

    _write(
        os.path.join(root, "package.json"),
        json.dumps({"dependencies": {"@cg/date-fmt": "file:./cg/date-fmt-js"}}),
    )
    _write(
        os.path.join(root, "tsconfig.json"),
        """\
{
  // JSONC comment
  "compilerOptions": {
    "paths": {
      "@widgets/http/*": ["cg/http-client-ts/src/*"],
    },
  }
}
""",
    )

    js_file = _write(
        os.path.join(root, "src", "index.mjs"),
        """\
import formatDate, { parseDate as p } from '../cg/date-fmt-js/src/index.js';
import { tz } from '@cg/date-fmt';
export { formatDate } from '../cg/date-fmt-js/src/index.js';
// import { ghost } from '../cg/date-fmt-js/src/index.js';
/* require('../cg/date-fmt-js') */
const fake = "require('../cg/date-fmt-js')";

class Controller {
  async load() {
    const mod = await import('../cg/date-fmt-js/src/lazy.js');
    const cjs = require('../cg/date-fmt-js');
  }
}
""",
    )

    ts_file = _write(
        os.path.join(root, "src", "service.ts"),
        """\
import type { Client } from '@widgets/http/client';
import { ModalComponent } from '../cg/modal-angular/src/modal';
import { ghost } from '../cg/uninstalled-ts/src/x';
""",
    )

    js_eng = get_engine("javascript")
    ts_eng = get_engine("typescript")
    ang_eng = get_engine("angular")
    assert js_eng.source_extensions() == ("js", "jsx", "mjs", "cjs")
    assert ts_eng.source_extensions() == ("ts", "tsx", "mts", "cts")

    js_refs = js_eng.scan_widget_usage([js_file], root, installed_widgets=installed)
    assert [(r["line"], r["scope"], r["widget_id"], r["symbols"]) for r in js_refs] == [
        (1, "module", "date-fmt-js", ["formatDate", "parseDate"]),
        (2, "module", "date-fmt-js", ["tz"]),
        (3, "module", "date-fmt-js", ["formatDate"]),
        (10, "Controller.load", "date-fmt-js", []),
        (11, "Controller.load", "date-fmt-js", []),
    ]

    ts_refs = ts_eng.scan_widget_usage([ts_file], root, installed_widgets=installed)
    assert [(r["line"], r["widget_id"], r["symbols"]) for r in ts_refs] == [
        (1, "http-client-ts", ["Client"]),
        (2, "modal-angular", ["ModalComponent"]),
    ]

    ang_refs = ang_eng.scan_widget_usage(
        [ts_file], root, installed_widgets=installed, include_uninstalled=True
    )
    assert [r["widget_id"] for r in ang_refs] == [
        "http-client-ts",
        "modal-angular",
        "uninstalled-ts",
    ]


# ------------------------------------------------------------------ PHP


def test_php_scanner_direct_and_psr4(tmp_path):
    root = str(tmp_path)
    wdir = _make_widget(root, "slug-php", "slug-php", "php")
    _write(
        os.path.join(wdir, "src", "Slugger.php"),
        "<?php\nnamespace Cartograph\\Slug;\nclass Slugger {}\n",
    )
    _make_widget(root, "mail-php", "mail-php", "php")
    _write(
        os.path.join(root, "composer.json"),
        json.dumps({"autoload": {"psr-4": {"Acme\\Mail\\": "cg/mail-php/src/"}}}),
    )
    installed = discover_installed_widgets(root)

    php_file = _write(
        os.path.join(root, "app", "Handler.php"),
        """\
<?php
use Cartograph\\Slug\\Slugger;
use Acme\\Mail\\{Mailer, Message as Msg};
// use Cartograph\\Slug\\FakeComment;
# require_once __DIR__ . '/cg/slug-php/src/Slugger.php';
$text = "require_once 'cg/slug-php/src/Slugger.php';";

class Handler {
    public function run() {
        require_once __DIR__ . '/../cg/slug-php/src/Slugger.php';
        include '../cg/uninstalled-php/src/x.php';
    }
}
""",
    )

    eng = get_engine("php")
    refs = eng.scan_widget_usage([php_file], root, installed_widgets=installed)
    assert [(r["line"], r["scope"], r["widget_id"], r["symbols"]) for r in refs] == [
        (2, "module", "slug-php", ["Slugger"]),
        (3, "module", "mail-php", ["Mailer", "Message"]),
        (10, "Handler.run", "slug-php", []),
    ]

    refs_un = eng.scan_widget_usage(
        [php_file], root, installed_widgets=installed, include_uninstalled=True
    )
    assert any(r["widget_id"] == "uninstalled-php" and r["scope"] == "Handler.run" for r in refs_un)


# ------------------------------------------------------------------ GDScript


def test_gdscript_scanner(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "grid-path-gdscript", "grid-path-gdscript", "gdscript")
    installed = discover_installed_widgets(root)

    gd_file = _write(
        os.path.join(root, "scripts", "player.gd"),
        """\
const Grid = preload("res://cg/grid-path-gdscript/src/grid.gd")
# const Fake = preload("res://cg/grid-path-gdscript/src/fake.gd")
var note := 'load("res://cg/grid-path-gdscript/src/fake2.gd")'

class Inner:
    func move():
        var lib = load("cg/grid-path-gdscript/src/move.gd")
        var missing = preload("res://cg/uninstalled-gd/src/x.gd")
""",
    )

    eng = get_engine("gdscript")
    refs = eng.scan_widget_usage([gd_file], root, installed_widgets=installed)
    assert [(r["line"], r["scope"], r["widget_id"]) for r in refs] == [
        (1, "module", "grid-path-gdscript"),
        (7, "Inner.move", "grid-path-gdscript"),
    ]

    refs_un = eng.scan_widget_usage(
        [gd_file], root, installed_widgets=installed, include_uninstalled=True
    )
    assert [r["widget_id"] for r in refs_un] == [
        "grid-path-gdscript",
        "grid-path-gdscript",
        "uninstalled-gd",
    ]


# ------------------------------------------------------------------ OpenSCAD


def test_openscad_scanner(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "gear-openscad", "gear-openscad", "openscad")
    installed = discover_installed_widgets(root)

    scad_file = _write(
        os.path.join(root, "assembly.scad"),
        """\
use <cg/gear-openscad/src/gear.scad>
// include <cg/gear-openscad/src/commented.scad>
/* use <cg/gear-openscad/src/block.scad> */
label = "use <cg/gear-openscad/src/string.scad>";

module gearbox() {
    include <../cg/gear-openscad/src/teeth.scad>
    use <cg/uninstalled-scad/src/x.scad>
}
""",
    )

    eng = get_engine("openscad")
    refs = eng.scan_widget_usage([scad_file], root, installed_widgets=installed)
    assert [(r["line"], r["scope"], r["widget_id"]) for r in refs] == [
        (1, "module", "gear-openscad"),
        (7, "gearbox", "gear-openscad"),
    ]

    refs_un = eng.scan_widget_usage(
        [scad_file], root, installed_widgets=installed, include_uninstalled=True
    )
    assert [r["widget_id"] for r in refs_un] == [
        "gear-openscad",
        "gear-openscad",
        "uninstalled-scad",
    ]


# ------------------------------------------------------------------ SPICE


def test_spice_scanner(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "rc-filter-spice", "rc-filter-spice", "spice")
    installed = discover_installed_widgets(root)

    cir_file = _write(
        os.path.join(root, "circuits", "top.cir"),
        """\
* Top-level netlist
* .include cg/rc-filter-spice/src/commented.cir
.include "cg/rc-filter-spice/src/rc.cir" ; inline comment
.subckt amp_stage in out vdd gnd
.inc ../cg/rc-filter-spice/src/bias.inc
.lib 'cg/uninstalled-spice/src/models.lib'
.ends
""",
    )

    eng = get_engine("spice")
    assert eng.source_extensions() == ("cir", "sp", "sub", "lib", "mod", "inc")

    refs = eng.scan_widget_usage([cir_file], root, installed_widgets=installed)
    assert [(r["line"], r["scope"], r["widget_id"]) for r in refs] == [
        (3, "module", "rc-filter-spice"),
        (5, "amp_stage", "rc-filter-spice"),
    ]

    refs_un = eng.scan_widget_usage(
        [cir_file], root, installed_widgets=installed, include_uninstalled=True
    )
    assert [(r["line"], r["scope"], r["widget_id"]) for r in refs_un] == [
        (3, "module", "rc-filter-spice"),
        (5, "amp_stage", "rc-filter-spice"),
        (6, "amp_stage", "uninstalled-spice"),
    ]


# ------------------------------------------------------------------ Terraform


def test_terraform_scanner(tmp_path):
    root = str(tmp_path)
    _make_widget(root, "vpc-terraform", "vpc-terraform", "terraform")
    installed = discover_installed_widgets(root)

    tf_file = _write(
        os.path.join(root, "infra", "main.tf"),
        """\
# module "commented" {
#   source = "./cg/vpc-terraform/src"
# }
/* module "block_comment" { source = "./cg/vpc-terraform/src" } */

locals {
  doc = "module \\"fake\\" { source = \\"./cg/vpc-terraform/src\\" }"
}

module "network" {
  source = "./cg/vpc-terraform/src"
  cidr   = "10.0.0.0/16"
}

module "extra" {
  source = "../cg/uninstalled-tf/src"
}
""",
    )

    eng = get_engine("terraform")
    refs = eng.scan_widget_usage([tf_file], root, installed_widgets=installed)
    assert [(r["line"], r["scope"], r["widget_id"], r["raw_dir"]) for r in refs] == [
        (11, "module.network", "vpc-terraform", "vpc-terraform"),
    ]

    refs_un = eng.scan_widget_usage(
        [tf_file], root, installed_widgets=installed, include_uninstalled=True
    )
    assert [(r["line"], r["scope"], r["widget_id"]) for r in refs_un] == [
        (11, "module.network", "vpc-terraform"),
        (16, "module.extra", "uninstalled-tf"),
    ]
