"""HANDOFF.md agrees with the package. Run: python3 tests/check_handoff.py

Round 579. HANDOFF.md is the first thing the next engineer reads, so the
parts of it that can drift from the code are checked here:
  * section 4 lists every Python file in the package, its tests and its
    tools, and every path it lists exists;
  * every row of the section 10 status table has exactly three cells
    (Item, Status, Verified by), and every package check file it cites exists;
  * section 1's gate line names the real number of check files in
    tests/run_all.py;
  * section 12's open questions are in number order with no number twice;
  * round 621: the Last updated line stays short enough to read first (at most
    LAST_UPDATED_MAX characters: the newest rounds only; the history is the
    change log, section 13);
  * round 1051: the Last updated line keeps naming round 762 and round 764
    (LAST_UPDATED_KEEP), which host suites require there;
  * round 1050: the Ford dry run's numbers. Round 1047 made the push send up
    to three ads per ad group (701 operations where it was 699), and section 9's
    command comment and the section 10 status row still said 699 and 1 RSA. The
    check builds the Ford dry run (push.build_operations, no network, about 5 ms)
    and holds every "--customer 123-456-7890  # N operations" comment in
    sections 1 to 9 and the "Push to account dry run" row to what it gives today.
    History (sections 11 and 13) is left alone: it records what a round saw.
Standard library only; reads files and builds one dry run in memory, sends nothing."""
import os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))

LAST_UPDATED_MAX = 3000
# Round 1051: rounds the Last updated line must keep naming, because host suites
# require them there (tests/test_round762.py and tests/test_round764.py). Round
# 1048 trimmed them out and the host gate went red; this catches it in the
# package gate, which the Mac can run.
LAST_UPDATED_KEEP = ("round 762", "round 764 (")

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)


def sections(text):
    """Split HANDOFF.md into {number: body} by its '## N.' headings."""
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"## (\d+)\. ", line)
        if m:
            cur = int(m.group(1))
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "\n".join(v) for k, v in out.items()}


def table_rows(body):
    """The data rows of the first markdown table in a section."""
    rows = [l for l in body.splitlines() if l.startswith("|")]
    return [r for r in rows[2:]] if len(rows) > 2 else []


def cells(row):
    """Cells of one markdown table row (a pipe inside backticks is not a border)."""
    parts, buf, tick, prev = [], "", False, ""
    for ch in row.strip()[1:]:
        if ch == "`":
            tick = not tick
        if ch == "|" and not tick and prev != "\\":
            parts.append(buf.strip())
            buf = ""
        else:
            buf += ch
        prev = ch
    if buf.strip():
        # Review N579-1 and N579-2: a row with no closing pipe, or an odd
        # number of backticks, still yields its last cell instead of losing it.
        parts.append(buf.strip())
    return parts


def python_files():
    """Every .py file the package ships, relative to the package folder."""
    found = set()
    for sub in ("", "tests", "tools"):
        folder = os.path.join(ROOT, sub)
        for name in os.listdir(folder):
            if name.endswith(".py") and os.path.isfile(os.path.join(folder, name)):
                found.add(f"{sub}/{name}" if sub else name)
    return found


def run(text, root=ROOT, checks=None):
    sec = sections(text)
    check("HANDOFF.md has sections 1, 4, 10 and 12", all(k in sec for k in (1, 4, 10, 12)), sorted(sec))
    if not all(k in sec for k in (1, 4, 10, 12)):
        return

    # Section 4: the file table.
    listed = {}
    for row in table_rows(sec[4]):
        c = cells(row)
        m = re.fullmatch(r"`([^`]+)`", c[0]) if c else None
        if m:
            listed[m.group(1)] = row
    on_disk = python_files() if root == ROOT else set()
    missing = sorted(p for p in on_disk if p not in listed)
    check("section 4 lists every Python file in the package, tests and tools", not missing, missing)
    gone = sorted(p for p in listed if not os.path.exists(os.path.join(root, p.rstrip("/"))))
    check("every path section 4 lists exists", not gone, gone)

    # Section 10: the status table.
    rows = table_rows(sec[10])
    check("section 10 has status rows", len(rows) >= 10, len(rows))
    wrong = [((cells(r) or [r])[0][:50], len(cells(r))) for r in rows if len(cells(r)) != 3]
    check("every section 10 row has exactly three cells", not wrong, wrong)
    cited = set()
    for r in rows:
        c = cells(r)
        if len(c) == 3:
            for p in re.findall(r"`(tests/check_[a-z_]+\.py)`", c[2]):
                cited.add(p)
    absent = sorted(p for p in cited if not os.path.exists(os.path.join(root, p)))
    check("every package check file section 10 cites exists", not absent, absent)

    # Section 1: the gate line.
    if checks is None:
        import run_all
        checks = run_all.CHECKS
    m = re.search(r"run_all\.py\s+#.*?\((\d+) check files", sec[1])
    check("section 1's gate line names the number of check files", bool(m) and int(m.group(1)) == len(checks),
          (m.group(1) if m else None, len(checks)))

    # Section 12: open questions in order.
    nums = [int(n) for n in re.findall(r"^(\d+)\. ", sec[12], re.M)]
    check("section 12's open questions are numbered", len(nums) >= 3, nums)
    check("section 12's open questions are in number order", nums == sorted(nums), nums)
    check("no open question number is used twice", len(nums) == len(set(nums)), nums)

    # Round 1050: the Ford dry run's numbers, as push builds them today.
    ops, rsas = ford_dry_run()
    stated, row = ford_numbers(sec)
    check("sections 1 to 9 state the Ford dry run's operation count somewhere", bool(stated), stated)
    check("every Ford dry run operation count in sections 1 to 9 is what push builds today",
          bool(stated) and all(n == ops for n in stated), (stated, ops))
    check("section 10 has the Push to account dry run row", bool(row), row[:60])
    check("the Push to account dry run row states today's operations and RSAs",
          f"{ops:,} operations" in row and f"{rsas} RSAs" in row, (ops, rsas))

    # Round 621: the Last updated line is read first, so it holds the newest
    # rounds only; every round's full entry is in the change log (section 13).
    line = next((l for l in text.splitlines() if l.startswith("Last updated:")), "")
    check("the Last updated line is present and short (newest rounds only)",
          0 < len(line) <= LAST_UPDATED_MAX, len(line))
    lost = [k for k in LAST_UPDATED_KEEP if k not in line.lower()]
    check("the Last updated line still names the rounds host suites require there", not lost, lost)


_FORD = []


def ford_dry_run():
    """Round 1050: (operations, RSAs) of the Ford dry run at the $5,000 tier, built once per run."""
    if not _FORD:
        import json
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        import push
        with open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8") as fh:
            pkg = json.load(fh)
        r = push.build_operations(pkg, 5000, "123-456-7890")
        _FORD.append((len(r["operations"]), r["summary"]["counts"]["rsas"]))
    return _FORD[0]


def ford_numbers(sec):
    """Round 1050: the Ford dry run numbers sections 1 to 9 and the status row state."""
    early = "\n".join(sec.get(k, "") for k in range(1, 10))
    stated = [int(n.replace(",", "")) for n in
              re.findall(r"--customer 123-456-7890\s+#\s*([\d,]+) operations", early)]
    row = next((r for r in table_rows(sec.get(10, "")) if r.startswith("| Push to account dry run |")), "")
    return stated, row


def mutations():
    """The checks above must catch the mistakes they are for."""
    good = open(os.path.join(ROOT, "HANDOFF.md"), encoding="utf-8").read()
    global fails
    if fails:
        check("the mutation checks run only on a HANDOFF.md that passes", False, len(fails))
        return
    row = "| Forecast, both modes, standard library | Done, round 318 | `tests/check_fixture.py` |"
    s10 = good.index("## 10. ")
    def in10(t, a, b):
        # Review B579-2: change the text inside section 10 only.
        return t[:s10] + t[s10:].replace(a, b, 1)
    cases = [
        ("a two cell status row", "every section 10 row has exactly three cells",
         lambda t: in10(t, row, "| Forecast, both modes, standard library | Done, round 318 |")),
        ("a four cell status row", "every section 10 row has exactly three cells",
         lambda t: in10(t, row, row + " extra |")),
        ("a file missing from section 4", "section 4 lists every Python file in the package, tests and tools",
         lambda t: re.sub(r"^\| `tests/check_postal\.py` \|.*\n", "", t, flags=re.M)),
        ("a stale gate line", "section 1's gate line names the number of check files",
         lambda t: re.sub(r"\((\d+) check files", "(3 check files", t, count=1)),
        ("questions out of order", "section 12's open questions are in number order",
         lambda t: t.replace("\n1. Entravision developer token", "\n13. Entravision developer token", 1)),
        ("a question number used twice", "no open question number is used twice",
         lambda t: t.replace("\n2. Closed Oct 14 2026", "\n1. Closed Oct 14 2026", 1)),
        ("a cited check that does not exist", "every package check file section 10 cites exists",
         lambda t: in10(t, row, row.replace("check_fixture", "check_nothing"))),
        ("a Last updated line that keeps every round", "the Last updated line is present and short (newest rounds only)",
         lambda t: t.replace("Last updated:", "Last updated:" + " Round 0 (history)." * 200, 1)),
        ("a stale Ford operation count in section 9", "every Ford dry run operation count in sections 1 to 9 is what push builds today",
         lambda t: t.replace("123-456-7890   # %d operations" % ford_dry_run()[0], "123-456-7890   # 699 operations", 1)),
        ("a status row that still says 1 RSA", "the Push to account dry run row states today's operations and RSAs",
         lambda t: in10(t, "with %d RSAs in its ad group" % ford_dry_run()[1], "with 1 RSA in its ad group")),
        ("a Push to account dry run row taken out", "section 10 has the Push to account dry run row",
         lambda t: in10(t, "| Push to account dry run |", "| Push dry run |")),
        ("a Last updated line trimmed of round 762", "the Last updated line still names the rounds host suites require there",
         lambda t: t.replace(next(l for l in t.splitlines() if l.startswith("Last updated:")),
                             next(l for l in t.splitlines() if l.startswith("Last updated:")).replace("round 762", "round 0"), 1)),
        ("a status table with no rows", "section 10 has status rows",
         lambda t: t[:s10] + re.sub(r"^\|.*\n", "", t[s10:t.index("## 11. ")], flags=re.M) + t[t.index("## 11. "):]),
    ]
    for label, expect, change in cases:
        bad = change(good)
        assert bad != good, label
        saved, fails = fails, []
        out = sys.stdout
        sys.stdout = open(os.devnull, "w")
        try:
            run(bad)
        finally:
            sys.stdout.close()
            sys.stdout = out
        caught, fails = list(fails), saved
        check(f"catches {label} by its own check", expect in caught, caught)


# Round 643 (decision Oct 29 item 10): every connection the package uses is in the
# "Connections: what to swap and why" table of section 2.
def connections_table(text):
    m = re.search(r"### Connections: what to swap and why[^\n]*\n(?:(?!#)[^\n]*\n)*?(\|[^\n]*(?:\n\|[^\n]*)*)", text)   # review R643-5: never past the next heading
    return m.group(1) if m else ""


def used_connections(root):
    """Settings the package reads, the outside addresses it calls, and its data folders."""
    names, urls = set(), set()
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__", "data", "fonts", "exporter")]
        for f in files:
            if not f.endswith(".py"):
                continue
            src = open(os.path.join(dirpath, f), encoding="utf-8").read()
            names |= set(re.findall(r'"((?:LMS|ZIP)_[A-Z_]+)"', src))
            # review R643-4: any name read from the environment, directly or through a constant
            consts = dict(re.findall(r'^([A-Z_]+) = "([A-Z][A-Z0-9_]+)"', src, re.M))
            for arg in re.findall(r'os\.(?:environ\.get|getenv)\(\s*([A-Za-z_"][A-Za-z0-9_"]*)', src):
                names.add(arg.strip('"') if arg.startswith('"') else consts.get(arg, arg))
            urls |= set(re.findall(r'^([A-Z_]*URL) = ', src, re.M))
    folders = {d for d in os.listdir(os.path.join(root, "data")) if os.path.isdir(os.path.join(root, "data", d))}
    return names, urls, folders


def different_table(text):
    """Round 655: part 2's table of the "What is different from what you have" section."""
    m = re.search(r"\*\*2\. Our data and yours, file by file\.\*\*\n\n(\|[^\n]*(?:\n\|[^\n]*)*)", text)
    return m.group(1) if m else ""


def shipped_data(root):
    """Each data file the package ships, as part 2 names it: a dated file by its name up to the date
    (`data/geo/postal_us_`), the library by its folder, any other file by its path."""
    out = set()
    data = os.path.join(root, "data")
    for name in sorted(os.listdir(data)):
        full = os.path.join(data, name)
        if name == "library" and os.path.isdir(full):
            out.add("`data/library/`")
        elif os.path.isdir(full):
            for f in sorted(os.listdir(full)):
                if f.lower() == "readme.md" or f.startswith("."):
                    continue
                m = re.match(r"(.*?_)\d{4}-\d{2}-\d{2}\.", f)
                out.add(f"`data/{name}/{m.group(1) if m else f}")
        elif not name.startswith(".") and name.lower() != "readme.md":
            out.add(f"`data/{name}`")
    return sorted(out)


def connections(text):
    _table = connections_table(text)
    check("section 2 has the connections table", _table.count("\n|") >= 8, _table[:80])
    _names, _urls, _folders = used_connections(ROOT)
    check("every setting the package reads is in the connections table",
          not [n for n in _names if f"`{n}`" not in _table], sorted(n for n in _names if f"`{n}`" not in _table))
    check("every outside address the package calls is in the connections table",
          not [u for u in _urls if u not in _table], sorted(u for u in _urls if u not in _table))
    check("every data folder the package ships is in the connections table",
          not [d for d in _folders if f"`data/{d}/" not in _table], sorted(d for d in _folders if f"`data/{d}/" not in _table))
    check("the table never holds a credential value", not re.search(r"AIza|ya29\.|-----BEGIN|[0-9a-f]{32}", _table))
    # Round 655 (the owner's decision Oct 29 item 10): every data file the package ships has a row in
    # part 2 of "What is different from what you have".
    _diff = different_table(text)
    _miss = [n for n in shipped_data(ROOT) if n not in _diff]
    check("every data file the package ships has a row in What is different, part 2", not _miss, _miss)
    check("a shipped file taken out of part 2 is caught (self test)",
          "places_us_" not in different_table(text.replace("`data/geo/places_us_<date>.csv`", "the places file")))
    check("the table reader stops at the next heading (self test)",
          connections_table("### Connections: what to swap and why\n\nno table\n\n## 3. Rules\n\n| a |\n") == "")
    check("a setting taken out of the table is caught (self test)",
          "`LMS_PLACES_SOURCE`" not in connections_table(text.replace("`LMS_PLACES_SOURCE`", "LMS_PLACES")))


if __name__ == "__main__":
    run(open(os.path.join(ROOT, "HANDOFF.md"), encoding="utf-8").read())
    connections(open(os.path.join(ROOT, "HANDOFF.md"), encoding="utf-8").read())
    mutations()
    print("\nALL GREEN" if not fails else f"\n{len(fails)} FAILED")
    sys.exit(1 if fails else 0)
