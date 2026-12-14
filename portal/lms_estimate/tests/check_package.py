"""Lift out checks. Run: python3 tests/check_package.py
The package must import only the standard library, its own modules and
Playwright (PDF only), carry no host app branding in code, and be off by default."""
import ast, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(ROOT))

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

OWN = {"forecast", "actuals", "negatives", "render", "push", "library", "match", "geo", "build_geo", "estimates", "edits", "themes", "variants", "tracking", "build_defaults", "zipradius", "ziplocal", "ziplocal_parity", "postal", "build_postal", "places", "build_places", "check_translation", "area", "demographics", "zipmap", "placemap", "fake_documents", "run_all", os.path.basename(ROOT)}
EXTRA = {"playwright"}
STD = set(getattr(sys, "stdlib_module_names", ())) or {
    "argparse", "ast", "base64", "datetime", "decimal", "html", "json", "math", "os", "re", "sys",
    "tempfile", "types", "urllib", "copy", "subprocess", "shutil", "importlib", "io", "collections"}
bad = []
code_files = []
for dirpath, dirs, files in os.walk(ROOT):
    dirs[:] = [d for d in dirs if d != "__pycache__"]
    for f in files:
        if f.endswith((".py", ".js")):
            code_files.append(os.path.join(dirpath, f))
for path in code_files:
    if not path.endswith(".py"):
        continue
    tree = ast.parse(open(path, encoding="utf-8").read(), path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            names = [node.module or ""]
        else:
            continue
        for n in names:
            top = n.split(".")[0]
            if top not in STD and top not in OWN and top not in EXTRA:
                bad.append(f"{os.path.relpath(path, ROOT)}: {n}")
check("imports only the standard library, its own modules and playwright", not bad, bad)

brand = []
WORDS = ("sept" + "ember", "tap" + "clicks")   # spelled in parts so this file does not match itself
for path in code_files + [os.path.join(ROOT, "data", "ford_dealers_la.json")]:
    text = open(path, encoding="utf-8").read().lower()
    for word in WORDS:
        if word in text:
            brand.append(f"{os.path.relpath(path, ROOT)}: {word}")
check("no host app branding in code, exporters or the fixture", not brand, brand)

import importlib.util  # noqa: E402
# Import the package by its real folder name, whatever the host calls it (review R318-T16).
PKG = os.path.basename(ROOT)
spec = importlib.util.spec_from_file_location(PKG, os.path.join(ROOT, "__init__.py"),
                                              submodule_search_locations=[ROOT])
lms_estimate = importlib.util.module_from_spec(spec)
sys.modules[PKG] = lms_estimate
spec.loader.exec_module(lms_estimate)
os.environ.pop(lms_estimate.ENV_ORGS, None)
check("off for everyone by default", not lms_estimate.enabled_for("org1"))
check("on only for an allowed org", lms_estimate.enabled_for("org1", "org1, org2")
      and not lms_estimate.enabled_for("org3", "org1,org2"))
check("blank org never matches a blank allowlist entry", not lms_estimate.enabled_for("", " , "))
os.environ[lms_estimate.ENV_ORGS] = "orgA"
check("allowlist from the environment", lms_estimate.enabled_for("orgA") and not lms_estimate.enabled_for("orgB"))
os.environ.pop(lms_estimate.ENV_ORGS)

forecast, library, push, negatives = (importlib.import_module(f"{PKG}.{n}")
                                      for n in ("forecast", "library", "push", "negatives"))
check("imports as a package", hasattr(forecast, "plan") and hasattr(library, "load") and hasattr(push, "build_operations"))
check("HANDOFF.md is present", os.path.isfile(os.path.join(ROOT, "HANDOFF.md")))
check("library folder is present", os.path.isdir(os.path.join(ROOT, "data", "library")))
check("city file folder is present", os.path.isdir(os.path.join(ROOT, "data", "geo")))
check("the package's own modules import each other relatively, never by package name",
      not any(f"from {PKG} " in open(p, encoding="utf-8").read() or f"import {PKG}" in open(p, encoding="utf-8").read()
              for p in code_files if p.endswith(".py") and "/tests/" not in p.replace(os.sep, "/")))

# Round 621: a cold start, the way the next owner meets the package. The folder
# is copied alone to a fresh place whose path has a space, and section 1's first
# two commands run there in an isolated interpreter (-I: no PYTHONPATH, no user
# site, not the host's folders) with a bare environment. If either one needs
# anything outside this folder, the lift out is broken.
import json, shutil, subprocess, tempfile  # noqa: E402,E401

cold = tempfile.mkdtemp(prefix="lms cold ")
try:
    copy = os.path.join(cold, "lift out", PKG)
    # The library and the ZIP reference file are data the two commands do not read.
    top_data = os.path.join(ROOT, "data")  # review N621-6: only the top data folder's two
    shutil.copytree(ROOT, copy, ignore=lambda d, names: [n for n in names if n == "__pycache__" or (
        os.path.normpath(d) == os.path.normpath(top_data) and n in ("library", "zip"))])
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": cold, "LANG": "C.UTF-8"}

    def run(*args):
        # -S as well as -I (review N621-5): no site packages, so a host left
        # installed in the interpreter (an editable install, a .pth) cannot leak in.
        try:
            return subprocess.run([sys.executable, "-I", "-S", *args], cwd=copy, env=env,
                                  capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired as e:  # review N621-8: a FAIL, not a crash
            return subprocess.CompletedProcess(e.cmd, 124, "", f"timed out after {e.timeout} s")

    r = run("forecast.py", os.path.join("data", "ford_dealers_la.json"))
    try:
        out = json.loads(r.stdout)
    except ValueError:
        out = {}
    check("cold start: forecast.py runs from the folder alone (section 1)",
          r.returncode == 0 and "model" in out, (r.returncode, r.stderr[-300:]))
    r = run("push.py", os.path.join("data", "ford_dealers_la.json"), "--tier", "5000", "--customer", "123-456-7890")
    check("cold start: the push dry run runs from the folder alone and sends nothing (section 1)",
          r.returncode == 0 and "Dry run: nothing was sent to Google Ads." in r.stdout, (r.returncode, r.stderr[-300:]))
finally:
    shutil.rmtree(cold, ignore_errors=True)

# Round 622: the gate fails a check file that leaves temporary files behind.
# A copy of tests/run_all.py runs fake check files: one that cleans up must
# pass, one that leaves a folder in its temporary folder must fail by name.
import re as _re  # noqa: E402

fake = tempfile.mkdtemp(prefix="lms-runner-")
try:
    src = open(os.path.join(ROOT, "tests", "run_all.py"), encoding="utf-8").read()
    shutil.copy(os.path.join(ROOT, "tests", "run_all.py"), os.path.join(fake, "run_all.py"))
    names = _re.findall(r'"([^"]+)"', _re.search(r"CHECKS = \[(.*?)\]", src).group(1))

    def runner(leaky):
        for n in names:
            body = 'print("PASS ok")\nprint("ALL GREEN")\n'
            if n == leaky:
                body = "import tempfile\ntempfile.mkdtemp()\n" + body
            open(os.path.join(fake, n), "w", encoding="utf-8").write(body)
        return subprocess.run([sys.executable, "-I", os.path.join(fake, "run_all.py")],
                              capture_output=True, text=True, timeout=120)

    r = runner(None)
    check("the gate passes check files that leave nothing behind", r.returncode == 0, r.stdout[-300:])
    r = runner(names[1])
    check("the gate fails a check file that leaves a temporary folder behind, by name",
          r.returncode == 1 and f"1 FAILED: {names[1]}" in r.stdout and "left 1 temporary entries behind" in r.stdout,
          r.stdout[-300:])
finally:
    shutil.rmtree(fake, ignore_errors=True)

print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
