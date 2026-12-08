"""Python language engine - uses pip + pytest + pytest-cov."""

import ast
import glob
import json
import os
import re
import subprocess
import sys
import time

from .base import LanguageEngine, _dep_bare_name, log
from ..engine import _is_os_metadata


def _py_files(path: str, subdir: str) -> list:
    """All .py files under a widget subdir, minus OS metadata.

    AppleDouble resource forks are named `._<original>.py`, so a bare
    `**/*.py` glob picks them up - they are binary garbage, not source.
    """
    found = glob.glob(os.path.join(path, subdir, "**", "*.py"), recursive=True)
    return [f for f in found if not _is_os_metadata(os.path.basename(f))]

# Starter file contents for scaffold
_SRC_INIT = "# Package marker - add explicit exports here once the public API is stable.\n"

_SRC_TEMPLATE = '''\
def {module}(value):
    """{name}: process a value."""
    return value
'''

_TEST_TEMPLATE = '''\
def test_placeholder():
    # TODO: replace with real tests
    pass
'''

_EXAMPLE_TEMPLATE = '''\
"""
Example usage of {name}.

This file must run and exit cleanly with no user input, no network calls,
and no external services or API keys. Use fake/hardcoded data to demonstrate the API.
The widget's own declared dependencies are fine - the validator installs them first.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from src.{module} import {module}

# [TODO] Replace with a realistic call using fake data
result = {module}("hello")
print(f"Result: {{result}}")
'''

_COVERAGE_THRESHOLD = 80

# Large ML frameworks that cannot be installed in a temp venv during validation.
# These are hardware-dependent or extremely large — users must pre-install them.
# If a widget lists one of these as a dependency, validation will use the
# caller's existing environment install (if present) or fail with a clear message.
_HEAVY_ML_DEPS = {
    "torch", "torchvision", "torchaudio", "torch-nightly",
    "tensorflow", "tensorflow-gpu", "tensorflow-cpu", "tf-nightly",
    "keras",
    "jax", "jaxlib",
    "mxnet", "mxnet-cu102", "mxnet-cu110",
    "paddle", "paddlepaddle", "paddlepaddle-gpu",
    "flax", "optax",
}

# "name[extras] <rest>" - rest is the version specifier (or marker/URL, which we don't evaluate).
_DEP_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(.*)$")
_CLAUSE_RE = re.compile(r"^(~=|==|!=|<=|>=|<|>)\s*([0-9]+(?:\.[0-9]+)*)$")


def _release(version: str):
    """Numeric release tuple, or None for anything that isn't plain X.Y.Z (pre/post/dev/local)."""
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
        return None
    return tuple(int(p) for p in version.split("."))


def _version_satisfies(installed: str, specifier: str) -> bool:
    """Whether `installed` meets a PEP 440-style specifier like ">=1.2,<2".

    Stdlib-only subset: plain numeric releases and the ==, !=, <, <=, >, >=, ~=
    operators. Anything outside that (wildcards, ===, pre-releases, local
    versions) returns False, so the caller installs and pip decides."""
    have = _release(installed)
    if have is None:
        return False
    for clause in specifier.split(","):
        cm = _CLAUSE_RE.match(clause.strip())
        if not cm:
            return False
        op, want = cm.group(1), _release(cm.group(2))
        width = max(len(have), len(want))
        a = have + (0,) * (width - len(have))
        b = want + (0,) * (width - len(want))
        if op == "~=":
            if len(want) < 2 or a < b or have[:len(want) - 1] != want[:-1]:
                return False
            continue
        ok = {"==": a == b, "!=": a != b, "<": a < b,
              "<=": a <= b, ">": a > b, ">=": a >= b}[op]
        if not ok:
            return False
    return True


def _canonical_dist(name: str) -> str:
    """A distribution name as pip compares it: case and runs of -, _ and . do not matter."""
    return re.sub(r"[-_.]+", "-", name).lower()


class PythonEngine(LanguageEngine):
    name = "python"
    # 2: once a validation venv (or a fresh stamp) says what each declared
    # package provides, an import none of them provides blocks in src/.
    # The scan does not branch on this number. is_stamp_valid() requires it,
    # so a version 1 stamp is stale and the next checkin re-validates;
    # has_valid_stamp() ignores it, so those widgets are not mass-invalidated.
    validation_version = 2
    file_ext = "py"
    env_dir = ".venv"

    def lock_patterns(self, path: str) -> list:
        pats = []
        for f in ("requirements.txt", "requirements-dev.txt",
                  "pyproject.toml", "setup.cfg"):
            fp = os.path.join(path, f)
            if os.path.exists(fp):
                pats.append(fp)
        return pats

    def verify_installed(self, path: str, dependencies: list) -> bool:
        from ..dep_cache import parse_requirement, satisfies
        venv_dir = os.path.join(path, ".venv")
        py = (os.path.join(venv_dir, "Scripts", "python.exe") if os.name == "nt"
              else os.path.join(venv_dir, "bin", "python"))
        if not os.path.exists(py):
            return False
        res = self._run([py, "-m", "pip", "list", "--format=json"],
                        cwd=path, timeout=30)
        if res.returncode != 0:
            return False
        try:
            installed = {
                p["name"].lower().replace("_", "-"): p["version"]
                for p in json.loads(res.stdout)
            }
        except (ValueError, KeyError):
            return False
        for dep in dependencies:
            name, spec = parse_requirement(dep)
            if not name:
                continue
            base = name.split("[")[0].lower().replace("_", "-")
            if base in _HEAVY_ML_DEPS:
                continue  # inherited from global site-packages, not in the venv list
            ver = installed.get(base)
            if ver is None:
                return False
            if satisfies(ver, spec) is False:
                return False
        return True

    def runtime_version(self) -> str | None:
        if os.environ.get("CARTOGRAPH_PYTHON"):
            import subprocess
            try:
                out = subprocess.run([self.validation_python(), "-c",
                                      "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
                                     capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                return None
            return f"python {out.stdout.strip()}" if out.returncode == 0 and out.stdout.strip() else None
        v = sys.version_info
        return f"python {v.major}.{v.minor}.{v.micro}"

    def check_available(self) -> tuple[bool, str]:
        import subprocess
        missing = []
        for tool in ("pytest", "coverage"):
            r = subprocess.run(
                [self.validation_python(), "-m", tool, "--version"],
                capture_output=True,
            )
            if r.returncode != 0:
                missing.append(tool)
        if missing:
            return False, (
                f"Python engine requires {' and '.join(missing)} - "
                f"install with: pip install {' '.join(missing)}"
            )
        return True, ""

    def validate_widget(self, path: str, dependencies: list) -> dict:
        errors = []

        # 1. src/__init__.py must exist
        init = os.path.join(path, "src", "__init__.py")
        if not os.path.exists(init):
            errors.append("src/__init__.py is missing — add an empty one so the package is importable")

        # 2. No print() calls in src/ (AST-based: ignores docstrings and comments)
        src_files = _py_files(path, "src")
        for fpath in src_files:
            for lineno in self._find_print_calls(fpath):
                rel = os.path.relpath(fpath, path)
                errors.append(f"print() in {rel}:{lineno} — remove debug output from src/")

        # 3. Dependencies must have a version floor
        errors.extend(self._check_dep_pinning(dependencies))

        if errors:
            return self._fail("\n".join(errors))
        return self._ok()

    def _find_print_calls(self, fpath: str) -> list:
        """Return line numbers of print() calls in actual code, skipping docstrings."""
        try:
            with open(fpath, encoding="utf-8") as f:
                source = f.read()
            tree = ast.parse(source)
        except Exception:
            return []
        lines = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                lines.append(node.lineno)
        return lines

    _STDLIB = sys.stdlib_module_names
    # Import names a pip package provides when they differ from its name (lower case), known without installing it.
    _KNOWN_MODULES = {
        "pillow": {"pil"}, "opencv-python": {"cv2"}, "opencv-python-headless": {"cv2"},
        "opencv-contrib-python": {"cv2"}, "pyyaml": {"yaml"}, "scikit-learn": {"sklearn"},
        "scikit-image": {"skimage"}, "beautifulsoup4": {"bs4"}, "python-dateutil": {"dateutil"},
        "python-docx": {"docx"}, "python-pptx": {"pptx"}, "pymupdf": {"fitz", "pymupdf"},
        "pycryptodome": {"crypto"}, "protobuf": {"google"}, "attrs": {"attr", "attrs"}, "pyserial": {"serial"},
        "pyzmq": {"zmq"}, "pyjwt": {"jwt"}, "python-magic": {"magic"}, "pycairo": {"cairo"}, "pygobject": {"gi"},
        "msgpack-python": {"msgpack"}, "python-multipart": {"multipart"}, "google-cloud-storage": {"google"},
        "faiss-cpu": {"faiss"}, "tensorflow-cpu": {"tensorflow"}, "psycopg2-binary": {"psycopg2"},
        "mysqlclient": {"mysqldb"}, "pyopengl": {"opengl"}, "pywin32": {"win32api", "win32con", "pywintypes"},
    }
    _TEST_FRAMEWORKS = {"pytest", "hypothesis", "faker", "mock", "unittest"}
    _ENVVAR_RE = re.compile(r'os\.getenv\(|os\.environ')
    _SLEEP_MODULES = {"time", "asyncio"}
    _ABS_PATH_RE = re.compile(
        r'["\'](?:/home/|/Users/|/root/|[A-Za-z]:[/\\\\])[^"\']{3,}["\']'
    )
    _CREDENTIAL_RE = re.compile(
        r'(?:api_key|api_secret|secret_key|access_token|auth_token|password|passwd|credential)\s*=\s*["\'][^"\']{6,}["\']',
        re.IGNORECASE,
    )
    _URL_RE = re.compile(
        r'["\']https?://(?!(?:localhost|127\.0\.0\.1|(?:[\w-]+\.)*example\.com|[\w.-]+\.test(?:[/:"\'#?]|$)|schemas?\.))[^"\']{8,}["\']'
    )
    _IP_RE = re.compile(r'["\'](?:\d{1,3}\.){3}\d{1,3}(?::\d+)?["\']')

    def scan_contamination(self, path: str, widget: dict) -> dict:
        """Python contamination: AST-based checks for all contamination concerns."""
        blocks, warnings = [], []

        deps = widget.get("dependencies", [])
        dep_names = {_dep_bare_name(d).lower() for d in deps if isinstance(d, str)}

        # Map declared pip packages → top-level import names they provide.
        # Handles python-docx → docx, Pillow → PIL, beautifulsoup4 → bs4, etc.
        # Any pip package may be a dependency; the rule is only that it is declared. The metadata lookup knows
        # only what is installed in the interpreter running the validator, so the same widget passed in a
        # sandbox that had Pillow and was blocked on a host that did not ("Unlisted import 'pil'", 2026-09-23).
        # The well-known aliases are known without installing anything, and a declared package that is not
        # installed here cannot be ruled out: an import it might provide is a warning, not a block.
        provided_modules = set(dep_names) | {d.replace("-", "_") for d in dep_names}
        for dep in dep_names:
            provided_modules |= self._KNOWN_MODULES.get(dep.replace("_", "-"), set())
        # Modules a host engine bundles (Blender's bpy, KiCad's pcbnew) are known without being declared.
        provided_modules |= {str(m).lower() for m in widget.get("bundled_modules", [])}
        unverified: set[str] = set()
        try:
            from importlib.metadata import PackageNotFoundError, distribution, packages_distributions
            mod_to_pkgs = packages_distributions()
            for mod, pkgs in mod_to_pkgs.items():
                if any(p.lower() in dep_names for p in pkgs):
                    provided_modules.add(mod.lower())
            for dep in dep_names:
                try:
                    distribution(dep)
                except PackageNotFoundError:
                    unverified.add(dep)
        except Exception:
            unverified = set(dep_names)
        # This interpreter is not where the widget's dependencies are installed. The widget's validation venv
        # is (while validate runs), and the stamp validate leaves records what it found there (for checkin),
        # so a declared package provides what it really installs (warp-lang provides warp) with no name table.
        if unverified:
            resolved = self._dependency_modules(path, widget.get("language") or self.name)
            for dep in list(unverified):
                mods = resolved.get(_canonical_dist(dep))
                if mods is not None:
                    provided_modules |= set(mods)
                    unverified.discard(dep)

        own_modules = {"src"}
        src_dir = os.path.join(path, "src")
        if os.path.isdir(src_dir):
            for f in os.listdir(src_dir):
                if f.endswith(".py"):
                    own_modules.add(f[:-3])

        src_files = _py_files(path, "src")
        test_files = _py_files(path, "tests")
        example_files = _py_files(path, "examples")

        for fpath in src_files + test_files + example_files:
            rel = os.path.relpath(fpath, path)
            is_src = fpath in src_files
            is_example = fpath in example_files
            try:
                code = open(fpath, encoding="utf-8").read()
            except Exception as e:
                blocks.append(f"Could not read source file {rel}: {e}")
                continue

            # Line-level checks (abs paths, credentials, URLs, IPs)
            for line_no, line in enumerate(code.splitlines(), 1):
                loc = f"{rel}:{line_no}"
                stripped = line.strip()
                is_comment = stripped.startswith("#")
                # abs_path: block in both src and tests - test files should use
                # tmp_path fixtures, not /home/... or C:\... paths
                if not is_comment and self._ABS_PATH_RE.search(line):
                    blocks.append(f"Absolute path in {loc}: {stripped}")
                if is_src:
                    if self._CREDENTIAL_RE.search(line):
                        blocks.append(f"Possible credential in {loc}: {stripped}")
                else:
                    if self._CREDENTIAL_RE.search(line):
                        warnings.append(f"Possible credential in test {loc} - verify it's fake: {stripped}")

            # hardcoded_url: src only - tests legitimately use mock URLs as
            # fixtures (matches hardcoded_value precedent)
            if is_src:
                for m in self._URL_RE.finditer(code):
                    line_no = code[:m.start()].count("\n") + 1
                    warnings.append(f"Hardcoded URL in {rel}:{line_no}: {m.group()}")

            # hardcoded_ip: src only - tests legitimately use mock IPs as
            # fixture data (matches hardcoded_url/hardcoded_value precedent)
            if is_src:
                for m in self._IP_RE.finditer(code):
                    line_no = code[:m.start()].count("\n") + 1
                    # Only flag if at least one octet has 2+ digits - single-digit-only
                    # patterns like "1.2.3.4" are indistinguishable from version strings.
                    octets = m.group().strip("\"'").split(":")[0].split(".")
                    if any(len(o) >= 2 for o in octets):
                        blocks.append(f"Hardcoded IP in {rel}:{line_no}: {m.group()}")

            # AST-based checks. A src/ file that doesn't parse cannot have
            # been exercised by tests or scanned for contamination - block
            # instead of silently skipping it.
            try:
                tree = ast.parse(code)
            except SyntaxError as e:
                if is_src:
                    blocks.append(
                        f"src file {rel} is not valid Python "
                        f"(line {e.lineno}: {e.msg}) - fix or remove it"
                    )
                continue
            except Exception:
                continue

            # Sleep/blocking calls (all files)
            # Collect bare names imported from sleep modules:
            # "from time import sleep" -> sleep_names = {"sleep"}
            # "from time import sleep as s" -> sleep_names = {"s"}
            sleep_names = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module in self._SLEEP_MODULES:
                    for alias in node.names:
                        if alias.name == "sleep":
                            sleep_names.add(alias.asname or alias.name)

            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                is_sleep = False
                # time.sleep() or asyncio.sleep()
                if (isinstance(func, ast.Attribute) and func.attr == "sleep"
                        and isinstance(func.value, ast.Name)
                        and func.value.id in self._SLEEP_MODULES):
                    is_sleep = True
                # from time import sleep; sleep()
                elif (isinstance(func, ast.Name) and func.id in sleep_names):
                    is_sleep = True

                if is_sleep:
                    if is_src:
                        blocks.append(
                            f"sleep() call in {rel}:{node.lineno} - widgets must not block the caller"
                        )
                    else:
                        # In tests/examples: warn if duration > 1 second
                        if (node.args and isinstance(node.args[0], ast.Constant)
                                and isinstance(node.args[0].value, (int, float))
                                and node.args[0].value > 1):
                            warnings.append(
                                f"sleep({node.args[0].value}) in {rel}:{node.lineno} - consider reducing sleep duration"
                            )

            # Unlisted imports - block in src/, warn in tests/examples. An import
            # that isn't stdlib, a declared dep (resolved via importlib.metadata),
            # a local src module, or a test framework will fail to install for
            # users. Not overridable - fix is always trivial (add to deps or
            # remove).
            unlisted_sink = blocks if is_src and not unverified else warnings
            unlisted_hint = ("add to dependencies or remove" if not unverified else
                             "add to dependencies or remove, unless a declared dependency not installed here provides it ("
                             + ", ".join(sorted(unverified)) + ")")
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0].lower()
                        if top and top not in self._STDLIB and top not in provided_modules and top not in own_modules and top not in self._TEST_FRAMEWORKS:
                            unlisted_sink.append(
                                f"Unlisted import '{top}' in {rel}:{node.lineno} - {unlisted_hint}"
                            )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0].lower()
                    if top and top not in self._STDLIB and top not in provided_modules and top not in own_modules and top not in self._TEST_FRAMEWORKS:
                        unlisted_sink.append(
                            f"Unlisted import '{top}' in {rel}:{node.lineno} - {unlisted_hint}"
                        )

            # Remaining AST checks are src/ only
            if not is_src:
                continue

            # Hardcoded values
            for node in ast.iter_child_nodes(tree):
                if isinstance(node, ast.Assign):
                    warnings.extend(self._check_assign_targets(node.targets, node.value, node.lineno, rel))
                elif isinstance(node, ast.ClassDef):
                    for child in ast.iter_child_nodes(node):
                        if isinstance(child, ast.Assign):
                            warnings.extend(self._check_assign_targets(child.targets, child.value, child.lineno, rel))

            # os.environ/getenv
            for m in self._ENVVAR_RE.finditer(code):
                line_no = code[:m.start()].count("\n") + 1
                warnings.append(f"os.environ/getenv call in {rel}:{line_no} - verify it's not project-specific")

        # Declared packages nothing here could resolve: validate scans again once it has installed them.
        return {"blocks": blocks, "warnings": warnings, "unverified": sorted(unverified)}

    # One line: on Windows _run goes through cmd.exe, which ends the command at a newline.
    _DIST_MODULES_CODE = "import json,importlib.metadata as m; print(json.dumps(m.packages_distributions()))"

    def _installed_dependency_modules(self, path: str) -> dict:
        """Canonical distribution name -> top-level import names, as the widget's validation venv has them
        installed; empty when there is no venv."""
        venv_dir = os.path.join(path, self.env_dir)
        py = (os.path.join(venv_dir, "Scripts", "python.exe") if os.name == "nt"
              else os.path.join(venv_dir, "bin", "python"))
        if not os.path.exists(py):
            return {}
        try:
            res = self._run([py, "-c", self._DIST_MODULES_CODE], cwd=path, timeout=30)
            mod_to_dists = json.loads(res.stdout) if res.returncode == 0 else {}
        except Exception:  # noqa: BLE001
            return {}
        provided: dict = {}
        for mod, dists in mod_to_dists.items():
            for dist in dists:
                provided.setdefault(_canonical_dist(dist), set()).add(mod.lower())
        return provided

    def _dependency_modules(self, path: str, language: str) -> dict:
        """What each declared package provides: from the validation venv when one is here, else from a
        fresh validation stamp, which records what the venv held when these exact files passed."""
        provided = self._installed_dependency_modules(path)
        if provided:
            return provided
        from ..validation_stamp import is_stamp_valid, read_stamp
        try:
            if not is_stamp_valid(path, language, self):
                return {}
            recorded = (read_stamp(path) or {}).get("dependency_modules") or {}
        except Exception:  # noqa: BLE001
            return {}
        return {dist: set(mods) for dist, mods in recorded.items() if isinstance(mods, list)}

    def stamp_metadata(self, path: str, dependencies: list) -> dict:
        """The import names each declared package installed in the validation venv, for checkin's scan."""
        provided = self._installed_dependency_modules(path)
        declared = {_canonical_dist(_dep_bare_name(d)) for d in dependencies if isinstance(d, str)}
        found = {dist: sorted(provided[dist]) for dist in sorted(declared) if dist in provided}
        return {"dependency_modules": found} if found else {}

    def _check_assign_targets(self, targets, value, lineno, rel="") -> list[str]:
        """Check if an assignment's value is a hardcoded constant."""
        results = []
        names = []
        for t in targets:
            if isinstance(t, ast.Name):
                names.append(t.id)
        if not names:
            return results

        name = names[0]

        if isinstance(value, ast.Constant):
            val = value.value
            if isinstance(val, (int, float)):
                results.append(f"Hardcoded value in {rel}:{lineno}: {name} = {val} - consider making this a parameter")
            elif isinstance(val, str) and len(val) > 0:
                results.append(f"Hardcoded value in {rel}:{lineno}: {name} = \"{val[:60]}\" - consider making this a parameter")
        elif isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub):
            if isinstance(value.operand, ast.Constant):
                val = -value.operand.value
                if isinstance(val, (int, float)):
                    results.append(f"Hardcoded value in {rel}:{lineno}: {name} = {val} - consider making this a parameter")

        return results

    def scaffold(self, target_dir, module_name, display_name, **_):
        with open(os.path.join(target_dir, "src", "__init__.py"), "w", encoding="utf-8") as f:
            f.write(_SRC_INIT)
        with open(os.path.join(target_dir, "src", f"{module_name}.py"), "w", encoding="utf-8") as f:
            f.write(_SRC_TEMPLATE.format(module=module_name, name=display_name))
        with open(os.path.join(target_dir, "tests", f"test_{module_name}.py"), "w", encoding="utf-8") as f:
            f.write(_TEST_TEMPLATE)
        with open(os.path.join(target_dir, "examples", "example_usage.py"), "w", encoding="utf-8") as f:
            f.write(_EXAMPLE_TEMPLATE.format(module=module_name, name=display_name))

    def src_import_pattern(self) -> str | None:
        return r'from src\.|import src\.'

    def run_blueprint_example(self, sandbox: str, example_file: str) -> dict:
        """Run an example from a blueprint validation sandbox using the
        venv python set up by install_deps. PYTHONPATH points at the
        sandbox root so `from src.X` and `from cg.X` resolve."""
        py = self._venv_python()
        ep = os.path.join(sandbox, "examples", example_file)
        env = {**os.environ, "PYTHONPATH": sandbox,
               "PYTHONDONTWRITEBYTECODE": "1"}
        res = subprocess.run(
            [py, ep],
            cwd=sandbox, capture_output=True, text=True, timeout=60, env=env,
        )
        if res.returncode != 0:
            return {"passed": False,
                    "error": (res.stderr or res.stdout or "").strip()}
        return {"passed": True}

    @staticmethod
    def validation_python() -> str:
        """The interpreter widgets are validated with: ``$CARTOGRAPH_PYTHON`` when the
        environment names one (heavy dependencies such as torch installed for another
        Python), else the interpreter Cartograph runs on."""
        return os.environ.get("CARTOGRAPH_PYTHON") or sys.executable

    def _venv_python(self) -> str:
        """Return the venv python path if a venv was created, else the validation interpreter."""
        return getattr(self, "_venv_py", None) or self.validation_python()

    @staticmethod
    def _inherit_parent_site_packages(venv_dir: str) -> None:
        """When cartograph itself runs inside a venv, let the throwaway venv see that
        venv's packages too (system_site_packages only reaches the base interpreter).
        With CARTOGRAPH_PYTHON, that interpreter's package directories are inherited
        instead, including any a .pth adds (a .pth listed in another .pth is never
        processed, so the directories are written out)."""
        import site
        external = os.environ.get("CARTOGRAPH_PYTHON")
        if external:
            import json
            import subprocess
            try:
                out = subprocess.run([external, "-c", "import json,sys; print(json.dumps([p for p in sys.path if "
                                      "p.endswith(('site-packages', 'dist-packages'))]))"],
                                     capture_output=True, text=True, timeout=30)
                parents = [p for p in json.loads(out.stdout or "[]") if os.path.isdir(p)]
            except Exception:  # noqa: BLE001
                return
        else:
            if sys.prefix == getattr(sys, "base_prefix", sys.prefix):
                return
            try:
                parents = [p for p in site.getsitepackages() if os.path.isdir(p)]
            except Exception:  # noqa: BLE001
                return
        for lib in (os.path.join(venv_dir, "lib"), os.path.join(venv_dir, "Lib")):
            if not os.path.isdir(lib):
                continue
            for entry in os.listdir(lib):
                target = os.path.join(lib, entry, "site-packages")
                if os.path.isdir(target) and parents:
                    with open(os.path.join(target, "_cartograph_parent.pth"), "w", encoding="utf-8") as handle:
                        handle.write("\n".join(parents) + "\n")

    def _importable(self, py: str, dep_name: str) -> bool:
        """True when the venv's python can already import the package's module
        and the installed distribution satisfies the declared version specifier."""
        m = _DEP_RE.match(dep_name)
        if not m:
            return False
        base, spec = m.group(1), m.group(2).strip()
        if spec.startswith("(") and spec.endswith(")"):
            spec = spec[1:-1].strip()
        if ";" in spec or "@" in spec:
            # Environment markers and direct URLs: let pip decide.
            return False
        candidates = {base.replace("-", "_"), base.replace("-", "_").lower()}
        if base.lower() == "pytest-cov":
            candidates = {"pytest_cov"}
        # One line: on Windows _run goes through cmd.exe, which ends the command at a newline.
        code = (
            "import importlib.util,importlib.metadata as m,sys; "
            "sys.exit(1) if not all(importlib.util.find_spec(n) for n in %r) else print(m.version(%r))"
        ) % (sorted(candidates), base)
        try:
            res = self._run([py, "-c", code], cwd=os.getcwd(), timeout=30)
        except Exception:  # noqa: BLE001
            return False
        if res.returncode != 0:
            return False
        if not spec:
            return True
        return _version_satisfies((res.stdout or "").strip(), spec)

    def install_deps(self, path: str, dependencies: list) -> None:
        import shutil
        import venv
        venv_dir = os.path.join(path, ".venv")

        # Reuse a cached venv when the declared deps and lockfiles are
        # unchanged. The venv inherits global site-packages, so a hit means
        # both the venv and the prior pip resolve can be skipped entirely.
        if self._deps_cached(path, dependencies):
            cached_py = (
                os.path.join(venv_dir, "Scripts", "python.exe")
                if os.name == "nt"
                else os.path.join(venv_dir, "bin", "python")
            )
            if os.path.exists(cached_py):
                self._venv_py = cached_py
                log.debug("Reusing cached venv at %s", venv_dir)
                return

        log.debug("Creating isolated venv at %s", venv_dir)

        # Retry venv creation to handle stale venvs whose python binary is still
        # held open by a lingering subprocess from a previous validation run.
        # Linux raises ETXTBSY (errno 26), Windows raises PermissionError (WinError 32).
        _MAX_RETRIES = 3
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                external = os.environ.get("CARTOGRAPH_PYTHON")
                if external:
                    import subprocess
                    made = subprocess.run([external, "-m", "venv", "--system-site-packages", venv_dir],
                                          capture_output=True, text=True, timeout=120)
                    if made.returncode != 0:
                        raise OSError(made.returncode, "CARTOGRAPH_PYTHON could not make a venv: "
                                      + (made.stderr or made.stdout)[:500])
                else:
                    venv.create(venv_dir, with_pip=True, system_site_packages=True)
                break
            except (OSError, PermissionError) as exc:
                _errno = getattr(exc, "errno", None)
                _winerr = getattr(exc, "winerror", None)
                is_busy = _errno == 26 or _winerr == 32
                if is_busy and attempt < _MAX_RETRIES:
                    log.warning(
                        "Venv python binary is still held open by a previous process "
                        "(attempt %d/%d) - waiting 2s before retry...",
                        attempt, _MAX_RETRIES,
                    )
                    if os.path.isdir(venv_dir):
                        shutil.rmtree(venv_dir, ignore_errors=True)
                    time.sleep(2)
                else:
                    raise

        # Locate the venv python
        if os.name == "nt":
            self._venv_py = os.path.join(venv_dir, "Scripts", "python.exe")
        else:
            self._venv_py = os.path.join(venv_dir, "bin", "python")
        self._inherit_parent_site_packages(venv_dir)

        all_deps = list(dependencies) + ["pytest", "pytest-cov"]
        log.debug("Installing %d Python package(s) into venv...", len(all_deps))
        py = self._venv_python()
        for dep in all_deps:
            dep_name = dep
            if not dep_name:
                continue
            # Normalise: strip version specifiers to get the base package name
            base_name = dep_name.split("[")[0].split("==")[0].split(">=")[0].split("<=")[0].split("!=")[0].strip().lower()
            if base_name in _HEAVY_ML_DEPS:
                # Heavy ML frameworks (torch, tensorflow, jax, etc.) are not auto-installed
                # by Cartograph because they are large, hardware-dependent, and may require
                # specific CUDA versions. They must be pre-installed in the user's environment.
                # With system_site_packages=True, the venv inherits them automatically.
                # Asked of the venv that will run the tests, not of the interpreter Cartograph runs on.
                if not self._importable(py, base_name):
                    raise RuntimeError(
                        f"'{dep_name}' is a heavy ML framework that must be pre-installed before "
                        f"validation. Install it in your environment first, then re-run validation.\n"
                        f"  pip install {dep_name}"
                    )
                log.debug("Heavy ML dep '%s' found in environment - skipping install.", dep_name)
                continue
            # A dependency the venv can already import (inherited from the running
            # interpreter or the system) needs no network round trip; sandboxes
            # without network validate offline as long as the deps are present.
            if self._importable(py, dep_name):
                log.debug("Dependency '%s' already importable - skipping install.", dep_name)
                continue
            # --no-cache-dir keeps pip from writing to ~/.cache/pip, which
            # may not exist or be writable in sandboxed environments (Codex,
            # restricted devcontainers). The venv is throwaway so caching
            # provides no benefit here.
            res = self._run(
                [py, "-m", "pip", "install", "--no-cache-dir", "-q", dep_name],
                cwd=path,
                timeout=60,
            )
            if res.returncode != 0:
                output = (res.stderr or res.stdout or "").strip()
                raise RuntimeError(
                    f"Failed to install Python dependency '{dep_name}'."
                    + (f"\n{output[:2000]}" if output else "")
                )

        self._record_dep_cache(path, dependencies)

    def run_tests(self, path: str) -> dict:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        res = self._run(
            [
                self._venv_python(), "-m", "pytest", "tests/",
                "--cov=src",
                f"--cov-fail-under={_COVERAGE_THRESHOLD}",
                "--cov-report=term-missing",
                "--tb=short",
            ],
            cwd=path,
            timeout=60,
            env=env,
        )
        if res.returncode != 0:
            return self._fail(res.stdout + res.stderr)
        return self._ok()

    def run_example(self, path: str) -> dict:
        ep = os.path.join(path, "examples", self.example_filename(path))
        import subprocess
        res = subprocess.run(
            [self._venv_python(), ep],
            cwd=path, capture_output=True, text=True, timeout=60,
        )
        if res.returncode != 0:
            return self._fail(res.stderr or res.stdout)
        return self._ok()

    def validate_subtree(self, widget_path: str, subdir: str,
                          coverage: int = 60) -> dict:
        """Validate a flat Python sidecar dir at <widget_path>/<subdir>/.

        Sidecars are stdlib-only calc helpers attached to non-Python widgets
        (e.g. ``python/`` inside an openscad widget). They have no
        ``__init__.py``, no examples, and no per-sidecar dependencies — every
        non-test file is a calc module, every ``test_*.py`` is a pytest test.

        Runs:
          1. print() AST check on calc files
          2. Contamination subset (abs paths, credentials, sleep, non-stdlib imports)
          3. pytest with coverage gated at ``coverage`` percent

        Empty / missing sidecar returns success silently — the dispatcher in
        validator.py decides whether to call this at all.
        """
        sub = os.path.join(widget_path, subdir)
        if not os.path.isdir(sub):
            return self._ok()
        py_files = sorted(
            f for f in glob.glob(os.path.join(sub, "*.py"))
            if not _is_os_metadata(os.path.basename(f))
        )
        if not py_files:
            return self._ok()

        src_files = [f for f in py_files if not os.path.basename(f).startswith("test_")]
        test_files = [f for f in py_files if os.path.basename(f).startswith("test_")]

        if not src_files:
            return self._fail(
                f"{subdir}/ contains only test files — add the calc module being tested"
            )
        if not test_files:
            return self._fail(
                f"{subdir}/ has calc modules but no test_*.py — sidecar requires tests"
            )

        errors = []
        for fpath in src_files:
            rel = os.path.relpath(fpath, widget_path)
            for lineno in self._find_print_calls(fpath):
                errors.append(f"print() in {rel}:{lineno} — remove debug output from {subdir}/")

        own_modules = {os.path.basename(f)[:-3] for f in py_files}
        contam = self._scan_subtree_contamination(
            widget_path, src_files, test_files, own_modules
        )
        errors.extend(contam["blocks"])
        if errors:
            return self._fail("\n".join(errors))

        import subprocess
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        res = subprocess.run(
            [
                self.validation_python(), "-m", "pytest", f"{subdir}/",
                f"--cov={subdir}",
                f"--cov-fail-under={coverage}",
                "--cov-report=term-missing",
                "--tb=short",
            ],
            cwd=widget_path,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        if res.returncode != 0:
            return self._fail(
                f"{subdir}/ sidecar failed:\n" + (res.stdout + res.stderr)[:2000]
            )
        return self._ok()

    def _scan_subtree_contamination(self, widget_path: str, src_files: list,
                                     test_files: list, own_modules: set) -> dict:
        """Contamination subset for a flat sidecar tree.

        Stricter than widget-level scan in one way: imports must be stdlib,
        test framework, or sidecar-local. No declared-deps escape hatch.
        """
        blocks = []
        for fpath in src_files + test_files:
            rel = os.path.relpath(fpath, widget_path)
            is_src = fpath in src_files
            try:
                code = open(fpath, encoding="utf-8").read()
            except Exception as e:
                blocks.append(f"Could not read {rel}: {e}")
                continue

            for line_no, line in enumerate(code.splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                loc = f"{rel}:{line_no}"
                if self._ABS_PATH_RE.search(line):
                    blocks.append(f"Absolute path in {loc}: {stripped}")
                if is_src and self._CREDENTIAL_RE.search(line):
                    blocks.append(f"Possible credential in {loc}: {stripped}")

            try:
                tree = ast.parse(code)
            except Exception:
                continue

            if is_src:
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Call)
                            and isinstance(node.func, ast.Attribute)
                            and node.func.attr == "sleep"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id in self._SLEEP_MODULES):
                        blocks.append(
                            f"sleep() in {rel}:{node.lineno} — sidecar must not block"
                        )

            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [(a.name.split(".")[0].lower(), node.lineno)
                              for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [(node.module.split(".")[0].lower(), node.lineno)]
                for top, lineno in names:
                    if not top:
                        continue
                    if (top in self._STDLIB or top in self._TEST_FRAMEWORKS
                            or top in own_modules):
                        continue
                    blocks.append(
                        f"Non-stdlib import '{top}' in {rel}:{lineno} — "
                        f"sidecars must use stdlib only"
                    )
        return {"blocks": blocks}

    def cleanup(self, path: str) -> None:
        import shutil
        try:
            from cg.universal_build_artifact_ignore_python.src.build_artifact_ignore import (
                excludes_for,
            )
            artifact_dirs = excludes_for(language="python")
        except ImportError:
            artifact_dirs = frozenset({"__pycache__", ".pytest_cache", ".venv"})
        self._venv_py = None
        # Preserve the cached venv so the next run can reuse it; still strip
        # __pycache__ / .pytest_cache. Pruning .venv from traversal also keeps
        # us from walking into site-packages to delete its __pycache__ dirs.
        preserve = {self.env_dir} if self.env_dir else set()
        for root, dirs, _files in os.walk(path):
            for d in list(dirs):
                if d in artifact_dirs and d not in preserve:
                    shutil.rmtree(os.path.join(root, d), ignore_errors=True)
            dirs[:] = [d for d in dirs if d not in artifact_dirs and d not in preserve]

    def scan_widget_usage(
        self,
        files: list[str],
        project_root: str,
        installed_widgets: dict[str, dict] | None = None,
        *,
        include_uninstalled: bool = False,
    ) -> list[dict]:
        return scan_python_widget_usage(
            files,
            project_root,
            installed_widgets=installed_widgets,
            include_uninstalled=include_uninstalled,
        )


_PY_FALLBACK_FROM_CG_SUB_RE = re.compile(
    r"^\s*from\s+cg\.([A-Za-z0-9_]+)(?:\.[A-Za-z0-9_.]+)?\s+import\s+(.+)"
)
_PY_FALLBACK_FROM_CG_RE = re.compile(r"^\s*from\s+cg\s+import\s+(.+)")
_PY_FALLBACK_IMPORT_CG_SUB_RE = re.compile(r"^\s*import\s+cg\.([A-Za-z0-9_]+)")
_PY_FALLBACK_BARE_CG_RE = re.compile(r"^\s*import\s+cg(?:\s|$|,|#)")
_PY_FALLBACK_IMPORTLIB_RE = re.compile(
    r"""\bimport_module\s*\(\s*["'](cg(?:\.[A-Za-z0-9_.]+)?)["']"""
)


def _extract_import_module_arg(node: ast.Call) -> str | None:
    """Return the string module name passed to importlib.import_module(...)."""
    is_import_module = (
        (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
        or (isinstance(node.func, ast.Name) and node.func.id == "import_module")
    )
    if not is_import_module:
        return None
    arg_node = None
    if node.args:
        arg_node = node.args[0]
    else:
        for kw in node.keywords:
            if kw.arg == "name":
                arg_node = kw.value
                break
    if isinstance(arg_node, ast.Constant) and isinstance(arg_node.value, str):
        return arg_node.value
    return None


def _scan_python_regex_fallback(
    code: str,
    fpath: str,
    project_root: str,
    installed_widgets: dict[str, dict] | None,
    include_uninstalled: bool,
) -> list[dict]:
    """Line-regex fallback used only when ast.parse() raises SyntaxError."""
    refs: list[dict] = []
    for line_no, raw_line in enumerate(code.splitlines(), 1):
        stripped = raw_line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        code_part = raw_line.split("#", 1)[0]

        m = _PY_FALLBACK_FROM_CG_SUB_RE.match(code_part)
        if m:
            raw_dir = m.group(1)
            resolved = LanguageEngine._resolve_cg_dir(
                raw_dir, installed_widgets, include_uninstalled
            )
            if resolved:
                wid, rdir = resolved
                raw_syms = m.group(2).strip().strip("()")
                syms = [
                    part.strip().split(" as ")[0].strip()
                    for part in raw_syms.split(",")
                    if part.strip()
                ]
                refs.append(
                    LanguageEngine._make_usage_ref(
                        fpath, project_root, line_no, "module", wid, rdir, syms
                    )
                )
            continue

        m = _PY_FALLBACK_FROM_CG_RE.match(code_part)
        if m:
            raw_items = m.group(1).strip().strip("()")
            for part in raw_items.split(","):
                name = part.strip().split(" as ")[0].strip()
                if not name:
                    continue
                if name == "*":
                    if include_uninstalled:
                        refs.append(
                            LanguageEngine._make_usage_ref(
                                fpath, project_root, line_no, "module", None, None, ["*"]
                            )
                        )
                    continue
                resolved = LanguageEngine._resolve_cg_dir(
                    name, installed_widgets, include_uninstalled
                )
                if resolved:
                    wid, rdir = resolved
                    refs.append(
                        LanguageEngine._make_usage_ref(
                            fpath, project_root, line_no, "module", wid, rdir, []
                        )
                    )
            continue

        m = _PY_FALLBACK_IMPORT_CG_SUB_RE.match(code_part)
        if m:
            raw_dir = m.group(1)
            resolved = LanguageEngine._resolve_cg_dir(
                raw_dir, installed_widgets, include_uninstalled
            )
            if resolved:
                wid, rdir = resolved
                refs.append(
                    LanguageEngine._make_usage_ref(
                        fpath, project_root, line_no, "module", wid, rdir, []
                    )
                )
            continue

        if _PY_FALLBACK_BARE_CG_RE.match(code_part):
            if include_uninstalled:
                refs.append(
                    LanguageEngine._make_usage_ref(
                        fpath, project_root, line_no, "module", None, None, []
                    )
                )
            continue

        for m in _PY_FALLBACK_IMPORTLIB_RE.finditer(code_part):
            target = m.group(1)
            if target == "cg":
                if include_uninstalled:
                    refs.append(
                        LanguageEngine._make_usage_ref(
                            fpath, project_root, line_no, "module", None, None, []
                        )
                    )
            elif target.startswith("cg."):
                raw_dir = target.split(".")[1]
                resolved = LanguageEngine._resolve_cg_dir(
                    raw_dir, installed_widgets, include_uninstalled
                )
                if resolved:
                    wid, rdir = resolved
                    refs.append(
                        LanguageEngine._make_usage_ref(
                            fpath, project_root, line_no, "module", wid, rdir, []
                        )
                    )
    return refs


def scan_python_widget_usage(
    files: list[str],
    project_root: str,
    installed_widgets: dict[str, dict] | None = None,
    *,
    include_uninstalled: bool = False,
) -> list[dict]:
    """AST-based widget usage scanner shared by Python, Blender, and KiCad."""
    refs: list[dict] = []

    for fpath in files:
        try:
            with open(fpath, encoding="utf-8", errors="replace") as f:
                code = f.read()
        except OSError:
            continue

        try:
            tree = ast.parse(code, filename=fpath)
        except SyntaxError:
            refs.extend(
                _scan_python_regex_fallback(
                    code, fpath, project_root, installed_widgets, include_uninstalled
                )
            )
            continue

        class _UsageVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.scope_stack: list[str] = []

            def _current_scope(self) -> str:
                return ".".join(self.scope_stack) if self.scope_stack else "module"

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                for dec in node.decorator_list:
                    self.visit(dec)
                for base in node.bases:
                    self.visit(base)
                self.scope_stack.append(node.name)
                for stmt in node.body:
                    self.visit(stmt)
                self.scope_stack.pop()

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                for dec in node.decorator_list:
                    self.visit(dec)
                self.scope_stack.append(node.name)
                for stmt in node.body:
                    self.visit(stmt)
                self.scope_stack.pop()

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                for dec in node.decorator_list:
                    self.visit(dec)
                self.scope_stack.append(node.name)
                for stmt in node.body:
                    self.visit(stmt)
                self.scope_stack.pop()

            def visit_Import(self, node: ast.Import) -> None:
                scope = self._current_scope()
                for alias in node.names:
                    name = alias.name or ""
                    if name == "cg":
                        if include_uninstalled:
                            refs.append(
                                LanguageEngine._make_usage_ref(
                                    fpath, project_root, node.lineno, scope, None, None, []
                                )
                            )
                    elif name.startswith("cg."):
                        parts = name.split(".")
                        if len(parts) >= 2 and parts[1]:
                            resolved = LanguageEngine._resolve_cg_dir(
                                parts[1], installed_widgets, include_uninstalled
                            )
                            if resolved:
                                wid, rdir = resolved
                                refs.append(
                                    LanguageEngine._make_usage_ref(
                                        fpath, project_root, node.lineno, scope, wid, rdir, []
                                    )
                                )

            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                if node.level:
                    return
                mod = node.module or ""
                scope = self._current_scope()
                if mod == "cg":
                    for alias in node.names:
                        if alias.name == "*":
                            if include_uninstalled:
                                refs.append(
                                    LanguageEngine._make_usage_ref(
                                        fpath, project_root, node.lineno, scope, None, None, ["*"]
                                    )
                                )
                            continue
                        resolved = LanguageEngine._resolve_cg_dir(
                            alias.name, installed_widgets, include_uninstalled
                        )
                        if resolved:
                            wid, rdir = resolved
                            refs.append(
                                LanguageEngine._make_usage_ref(
                                    fpath, project_root, node.lineno, scope, wid, rdir, []
                                )
                            )
                elif mod.startswith("cg."):
                    parts = mod.split(".")
                    if len(parts) >= 2 and parts[1]:
                        resolved = LanguageEngine._resolve_cg_dir(
                            parts[1], installed_widgets, include_uninstalled
                        )
                        if resolved:
                            wid, rdir = resolved
                            syms = [a.name for a in node.names if a.name]
                            refs.append(
                                LanguageEngine._make_usage_ref(
                                    fpath, project_root, node.lineno, scope, wid, rdir, syms
                                )
                            )

            def visit_Call(self, node: ast.Call) -> None:
                target = _extract_import_module_arg(node)
                if target:
                    scope = self._current_scope()
                    if target == "cg":
                        if include_uninstalled:
                            refs.append(
                                LanguageEngine._make_usage_ref(
                                    fpath, project_root, node.lineno, scope, None, None, []
                                )
                            )
                    elif target.startswith("cg."):
                        parts = target.split(".")
                        if len(parts) >= 2 and parts[1]:
                            resolved = LanguageEngine._resolve_cg_dir(
                                parts[1], installed_widgets, include_uninstalled
                            )
                            if resolved:
                                wid, rdir = resolved
                                refs.append(
                                    LanguageEngine._make_usage_ref(
                                        fpath, project_root, node.lineno, scope, wid, rdir, []
                                    )
                                )
                self.generic_visit(node)

        _UsageVisitor().visit(tree)

    return refs
