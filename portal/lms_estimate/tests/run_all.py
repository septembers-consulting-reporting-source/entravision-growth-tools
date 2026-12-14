"""Run every check in this folder. Run: python3 tests/run_all.py
Exits 1 when any check fails. Each check runs in its own interpreter.

Round 579: it also counts. Every check file prints one line per check
(PASS, FAIL or SKIP); this runner counts them per file and in total, so the
check counts quoted in HANDOFF.md can be read off the gate instead of being
counted by hand. A file is failed when it exits non zero, prints any FAIL
line, or passes nothing at all (a check file that silently ran no checks is
not green).

Round 622: each check file runs with its own empty temporary folder (TMPDIR,
TEMP and TMP point at it). A check file that leaves anything there has failed
to clean up after itself, and is failed too: on a shared build machine every
run would otherwise leave dozens of folders behind."""
import os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CHECKS = ["check_fixture.py", "check_library.py", "check_library_es.py", "check_push.py", "check_render.py", "check_package.py", "check_match.py", "check_geo.py", "check_estimates.py", "check_edits.py", "check_themes.py", "check_variants.py", "check_tracking.py", "check_build_defaults.py", "check_zipradius.py", "check_ziplocal.py", "check_ziparea.py", "check_postal.py", "check_places.py", "check_area.py", "check_actuals.py", "check_demographics.py", "check_zipmap.py", "check_placemap.py", "check_handoff.py"]


def tally(stdout):
    """Count the PASS, FAIL and SKIP lines a check file printed."""
    n = {"PASS": 0, "FAIL": 0, "SKIP": 0}
    for line in stdout.splitlines():
        word = line.split(" ", 1)[0]
        if word in n:
            n[word] += 1
    return n


def main():
    failed, total = [], {"PASS": 0, "FAIL": 0, "SKIP": 0}
    for name in CHECKS:
        tmp = tempfile.mkdtemp(prefix="lms-gate-")
        env = dict(os.environ, TMPDIR=tmp, TEMP=tmp, TMP=tmp)
        try:
            try:
                r = subprocess.run([sys.executable, os.path.join(HERE, name)], capture_output=True, text=True,
                                   timeout=600, env=env)  # review N579-7
            except subprocess.TimeoutExpired as e:  # review N622-3: a FAIL for this file, the rest still run
                out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
                r = subprocess.CompletedProcess(e.cmd, 124, out + f"\nFAIL timed out after {e.timeout} s\n", "")
            left = sorted(os.listdir(tmp))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        last = (r.stdout.strip().splitlines() or ["(no output)"])[-1]
        n = tally(r.stdout)
        for k in total:
            total[k] += n[k]
        skipped = f", {n['SKIP']} skipped" if n["SKIP"] else ""
        print(f"{name}: {last} [{n['PASS']} passed{skipped}]")
        if left:
            print(f"  {name} left {len(left)} temporary entries behind: {', '.join(left[:5])}")
        if r.returncode != 0 or n["FAIL"] or not n["PASS"] or left:
            failed.append(name)
            if not n["PASS"] and r.returncode == 0 and not n["FAIL"]:
                print(f"  {name} passed no checks")
            print(r.stdout[-3000:], r.stderr[-3000:])
    skipped = f", {total['SKIP']} skipped" if total["SKIP"] else ""
    counts = f"{len(CHECKS)} check files, {total['PASS']:,} checks{skipped}"
    print(f"\nALL GREEN ({counts})" if not failed else f"\n{len(failed)} FAILED: {', '.join(failed)} ({counts})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
