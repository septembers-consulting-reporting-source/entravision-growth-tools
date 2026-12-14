"""Round 782: the campaign management fence (survey section 7, round 5).

Before anything moves into a campaign_management package, this test writes
down every module the first wave files (survey 4.2: the guards, the write log,
the Manage writer, the Search writer, location targeting, Manage prepare and
apply, and the land modules) import from outside that wave. Standard library
imports are not listed. A new import from the host, or from a third party,
fails here until it is added on purpose, so the seam cannot grow by accident.
Round 6 shrinks the list as each module takes what it needs from the host
object instead. Modelled on tests/test_round318.py. Synthetic: it only parses
source; nothing is imported or run.

Round 783 (round 6, patch 1): create_readback and lost_answers take the
search, the write fence and the write log from the host object. Each now
names only portal.cm_host (the host side of the seam, where the default
host is built) in place of requests, google.cloud and the src modules.
That is still a hard import: the default host must leave the wave modules
(passed in by every caller) before the lift out. HOST_SIDE pins what
cm_host itself imports, so a new src call behind the host changes this
fence too.

Round 791 (round 6, patch 2): land_pass takes the loop hook
(loop_hooks.from_manage) and the closing write log row
(negative_review.close_row) from the host object, so it names only
portal.cm_host. manage_land already imported nothing from outside the wave.

Round 806 (round 6, patch 3): manage_actions takes the studio services
(studio_host), the loop hooks, the Microsoft change and the negative review
from the host object, so it names only portal.cm_host. HOST_SIDE adds
portal.msads_change and portal.studio_host for cm_host.
"""
import ast
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

WAVE = ["src/write/guards.py", "src/write/audit.py", "src/write/manage.py", "src/write/search.py",
        "portal/geo_targeting.py", "portal/manage_actions.py", "portal/write_land.py", "portal/manage_land.py",
        "portal/land_pass.py", "portal/lost_answers.py", "portal/create_readback.py"]

# What each first wave file imports from outside the wave, today (Nov 14 2026,
# round 806).
OUTSIDE = {
    "src/write/guards.py": ["src.accounts", "src.config", "src.write.msads_manage"],
    "src/write/audit.py": ["google.cloud", "src.config", "src.load_bq", "src.store"],
    "src/write/manage.py": ["requests", "src.auth", "src.config"],
    "src/write/search.py": ["requests", "src.auth", "src.config"],
    "portal/geo_targeting.py": [],
    "portal/manage_actions.py": ["portal.cm_host"],   # round 806: studio, loop, msads and review from the host object
    "portal/write_land.py": ["portal.meta_manage"],
    "portal/manage_land.py": [],
    "portal/land_pass.py": ["portal.cm_host"],   # round 791: the loop hook and the closing row from the host object
    "portal/lost_answers.py": ["portal.cm_host"],   # round 858: the follow up engine and forget_lost_try from the host object
    "portal/create_readback.py": ["portal.cm_host"],
}

# The host side of the seam (round 783): what portal/cm_host.py imports, the
# functions the default host delegates to. Not part of the wave.
HOST_SIDE = {
    "portal/cm_host.py": ["campaign_management.build", "google.cloud", "portal.campaign_management.build", "portal.cm_validate", "portal.loop_hooks", "portal.loops", "portal.msads_change", "portal.negative_review",
                          "portal.pmax_host", "portal.studio_host", "requests", "src.accounts", "src.auth", "src.config", "src.load_bq", "src.store", "src.write.audit"],
}


def _mod(path):
    return path[:-3].replace("/", ".")


def outside_imports(root, path, wave=WAVE):
    """The modules `path` imports from outside `wave`, standard library left
    out. Every import counts, also those inside a function or a try block
    (the flat and the package spelling of one module are one name)."""
    root = pathlib.Path(root)
    in_wave = {_mod(p) for p in wave}
    portal_mods = {p.stem for p in (root / "portal").glob("*.py")}
    pkg = _mod(path).rsplit(".", 1)[0]
    names = set()
    for node in ast.walk(ast.parse((root / path).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = pkg.split(".")
                base = ".".join(parts[:len(parts) - (node.level - 1)] + ([node.module] if node.module else []))
                if node.module:
                    names.add(base)
                else:
                    names.update(base + "." + a.name for a in node.names)
            elif node.module in ("portal", "src", "src.write"):
                names.update(node.module + "." + a.name for a in node.names)
            else:
                names.add(node.module)
    out = set()
    for name in names:
        if "." not in name and name in portal_mods:
            name = "portal." + name
        if name in in_wave or name.split(".")[0] in sys.stdlib_module_names:
            continue
        out.add(name)
    return sorted(out)


class Fence(unittest.TestCase):
    def test_every_wave_file_exists(self):
        for path in WAVE:
            self.assertTrue((ROOT / path).is_file(), path)
        self.assertEqual(sorted(OUTSIDE), sorted(WAVE))

    def test_the_wave_imports_only_what_is_written_down(self):
        for path in WAVE:
            with self.subTest(path=path):
                self.assertEqual(outside_imports(ROOT, path), OUTSIDE[path],
                                 f"{path} imports from outside the first wave: add it here on purpose, "
                                 "or take it from the host object (survey round 6)")

    def test_the_whole_seam(self):
        seam = sorted({m for v in OUTSIDE.values() for m in v})
        # Round 858: lost_answers takes loops and pmax_host from the host, so neither is in the seam.
        self.assertEqual(seam, ["google.cloud", "portal.cm_host", "portal.meta_manage",
                                "requests", "src.accounts", "src.auth", "src.config",
                                "src.load_bq", "src.store", "src.write.msads_manage"])


class HostSide(unittest.TestCase):
    def test_the_host_side_imports_only_what_is_written_down(self):
        for path, expected in HOST_SIDE.items():
            with self.subTest(path=path):
                self.assertNotIn(path, WAVE)
                self.assertEqual(outside_imports(ROOT, path, wave=[]), expected,
                                 f"{path} reaches a new host function: add it here on purpose")


class FenceCatches(unittest.TestCase):
    """The scanner itself, on a scratch tree: a new host import is seen in
    every spelling the code base uses."""

    def scan(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "portal").mkdir()
            (root / "portal" / "budgets.py").write_text("")
            (root / "portal" / "geo_targeting.py").write_text("")
            (root / "portal" / "x.py").write_text(body)
            return outside_imports(root, "portal/x.py", wave=["portal/x.py", "portal/geo_targeting.py"])

    def test_a_flat_import_inside_a_function(self):
        self.assertEqual(self.scan("def f():\n    import budgets\n"), ["portal.budgets"])

    def test_the_package_fallback(self):
        self.assertEqual(self.scan("try:\n    import budgets\nexcept ImportError:\n    from portal import budgets\n"),
                         ["portal.budgets"])

    def test_src_and_third_party(self):
        self.assertEqual(self.scan("from src import auth\nimport requests\nimport json\n"),
                         ["requests", "src.auth"])

    def test_the_wave_and_the_standard_library_are_not_listed(self):
        self.assertEqual(self.scan("import geo_targeting\nimport re, time\nfrom portal import geo_targeting\n"), [])


if __name__ == "__main__":
    unittest.main()
