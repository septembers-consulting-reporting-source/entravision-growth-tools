"""Saved estimate checks (round 327). Run: python3 tests/check_estimates.py
`contract(store)` is what any estimate store must pass, including one the
host app brings. No network; the folder store writes only to a temporary folder."""
import copy, datetime, json, os, re, sys, tempfile, threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import estimates as es  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def raises(fn):
    try:
        fn()
    except es.EstimateError:
        return True
    return False

PKG = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json"), encoding="utf-8"))


def contract(store, label):
    first = store.save(PKG, by="rep@example.com")
    eid = first["id"]
    check(f"{label}: an id is made", es.ID_RE.fullmatch(eid) is not None, eid)
    check(f"{label}: version 1, who and when", first["version"] == 1 and first["saved_by"] == "rep@example.com" and first["saved_at"].endswith("+00:00"))
    check(f"{label}: the package comes back exactly", store.get(eid)["package"] == PKG)
    changed = copy.deepcopy(PKG); changed["estimate"]["name"] = "Ford Dealers, Pasadena"
    second = store.save(changed, by="rep@example.com", estimate_id=eid)
    check(f"{label}: saving again adds version 2", second["version"] == 2 and second["id"] == eid)
    check(f"{label}: version 1 is kept as it was", store.get(eid, 1)["package"]["estimate"]["name"] == PKG["estimate"]["name"])
    check(f"{label}: the newest version is the default", store.get(eid)["summary"]["name"] == "Ford Dealers, Pasadena")
    check(f"{label}: versions are listed oldest first", [v["version"] for v in store.versions(eid)] == [1, 2])
    other = store.save(PKG, by="other@example.com")
    rows = store.list()
    check(f"{label}: the list has one row per estimate", sorted(r["id"] for r in rows) == sorted([eid, other["id"]]), rows)
    check(f"{label}: list rows carry the summary", all({"name", "prepared_for", "url", "date", "valid_until", "tiers", "category"} <= set(r) for r in rows))
    check(f"{label}: limit", len(store.list(limit=1)) == 1)
    for bad in (0, 501, "5", True, None):
        check(f"{label}: limit {bad!r} is refused", raises(lambda b=bad: store.list(limit=b)))
    for bad in ("../x", "est_123", "est_ABCDEF0123456789", "", None, 5, "est_0123456789abcdef/../../etc"):
        check(f"{label}: id {bad!r} is refused", raises(lambda b=bad: store.get(b)))
    check(f"{label}: an unknown id is refused", raises(lambda: store.get("est_0123456789abcdef")))
    check(f"{label}: saving under an unknown id is refused", raises(lambda: store.save(PKG, by="x", estimate_id="est_0123456789abcdef")))
    for bad in (0, 3, True, "1"):
        check(f"{label}: version {bad!r} is refused", raises(lambda b=bad: store.get(eid, b)))
    for bad in (None, [], {"x": 1}, {"estimate": "x"}, dict(PKG, bad=float("nan")), dict(PKG, bad={1, 2})):
        check(f"{label}: package {str(bad)[:30]!r} is refused", raises(lambda b=bad: store.save(b, by="x")))
    big = dict(PKG, blob="x" * (es.MAX_PACKAGE_BYTES + 1))
    check(f"{label}: a package over 2 MB is refused", raises(lambda: store.save(big, by="x")))
    mine = copy.deepcopy(PKG); rec = store.save(mine, by="x"); mine["estimate"]["name"] = "changed after save"
    check(f"{label}: changing the caller's dict after saving changes nothing", store.get(rec["id"])["package"]["estimate"]["name"] == PKG["estimate"]["name"])
    got = store.get(rec["id"]); got["package"]["estimate"]["name"] = "changed after get"
    check(f"{label}: changing a returned record changes nothing", store.get(rec["id"])["package"]["estimate"]["name"] == PKG["estimate"]["name"])
    check(f"{label}: no delete method", not hasattr(store, "delete"))
    approval_contract(store, label, eid)
    comparison_contract(store, label)   # round 829
    return eid


def approval_contract(store, label, eid):
    """Round 389: Pending until a team member approves; per version; first approval stands."""
    check(f"{label}: approval: every version starts pending", all(v["approval"] == "pending" and v["approved_by"] == ""
                                                                   for v in store.versions(eid)), store.versions(eid))
    check(f"{label}: approval: a new save comes back pending", store.save(PKG, by="a")["approval"] == "pending")
    check(f"{label}: approval: get says pending", store.get(eid, 1)["approval"] == "pending" and es.approval_state(store.get(eid)) == "pending")
    check(f"{label}: approval: none recorded yet", store.approval(eid, 1) is None)
    a = store.approve(eid, 1, by="lead@example.com")
    check(f"{label}: approval: who and when", a["approved_by"] == "lead@example.com" and a["version"] == 1 and a["id"] == eid
          and a["approved_at"].endswith("+00:00"), a)
    check(f"{label}: approval: read back", store.approval(eid, 1) == a, store.approval(eid, 1))
    check(f"{label}: approval: that version is approved, the other still pending",
          [v["approval"] for v in store.versions(eid)][:2] == ["approved", "pending"], store.versions(eid))
    check(f"{label}: approval: get of that version says approved by whom", store.get(eid, 1)["approval"] == "approved"
          and store.get(eid, 1)["approved_by"] == "lead@example.com")
    again = store.approve(eid, 1, by="someone.else@example.com")
    check(f"{label}: approval: the first approval stands", again["approved_by"] == "lead@example.com" and again == a, again)
    newest = store.versions(eid)[-1]["version"]
    store.approve(eid, newest, by="rep@example.com")
    check(f"{label}: approval: the maker may approve their own version", store.approval(eid, newest)["approved_by"] == "rep@example.com")
    row = next(r for r in store.list(limit=500) if r["id"] == eid)
    check(f"{label}: approval: the list row of an approved newest version says approved", row["approval"] == "approved"
          and row["approved_by"] == "rep@example.com", row)
    nv = store.save(PKG, by="rep@example.com", estimate_id=eid)
    row = next(r for r in store.list(limit=500) if r["id"] == eid)
    check(f"{label}: approval: editing an approved estimate makes a pending version", nv["approval"] == "pending"
          and row["approval"] == "pending" and row["version"] == nv["version"], row)
    check(f"{label}: approval: the approved version stays approved and readable", store.get(eid, newest)["approval"] == "approved"
          and store.get(eid, 1)["approval"] == "approved")
    for bad in (None, 0, -1, True, "1", 1.0, nv["version"] + 1):
        check(f"{label}: approval: version {bad!r} is refused", raises(lambda b=bad: store.approve(eid, b, by="x")))
    for bad in ("", "   ", None):
        check(f"{label}: approval: approver {bad!r} is refused", raises(lambda b=bad: store.approve(eid, nv["version"], by=b)))
    check(f"{label}: approval: a refused approval left it pending", store.approval(eid, nv["version"]) is None)
    check(f"{label}: approval: an unknown estimate is refused", raises(lambda: store.approve("est_0123456789abcdef", 1, by="x")))
    check(f"{label}: approval: a bad id is refused", raises(lambda: store.approve("../x", 1, by="x")) and raises(lambda: store.approval("../x", 1)))
    check(f"{label}: approval: no unapprove or delete", not any(hasattr(store, n) for n in ("unapprove", "revoke", "delete")))


# ---------------------------------------------------------------- round 829: the comparison kept on the estimate
CID = "1234567890"
def SENT(**kw):
    base = {"customer_id": "123-456-7890", "campaign": f"customers/{CID}/campaigns/111",
            "campaign_name": "Ford Dealers LA search", "budget": f"customers/{CID}/campaignBudgets/222",
            "ad_groups": [f"customers/{CID}/adGroups/333"], "monthly_budget": 5000, "daily_budget": 164.47,
            "bid_strategy": "MAXIMIZE_CLICKS", "sent_at": "2026-10-29T10:15:00+00:00", "send_key": "est_x/v1"}
    base.update(kw)
    return base
CAMP = f"customers/{CID}/campaigns/111"


def COMPARED(**kw):
    base = {"customer_id": "123-456-7890", "campaign": CAMP, "compared_on": "2026-12-05", "state": "complete",
            "window": {"start": "2026-11-01", "end": "2026-11-30", "days": 30}, "tier": 5000, "share": 1,
            "category_ids": [2161484, "77"], "category_name": "Ford Dealers  General",
            "clicks": {"forecast": 612.25, "actual": 590}, "cost": {"forecast": 4934.21, "actual": 4810.5},
            "conversions": {"forecast": 31.5, "actual": None},
            "rows": [{"metric": "Clicks", "forecast": 612.25, "low": 500.1, "high": 700.9, "actual": 590, "verdict": "within"},
                     {"metric": "Cost per click", "forecast": 8.06, "low": 7, "high": 9, "actual": None, "verdict": ""}],
            "time_zone": "America/Los_Angeles", "raw": {"results": [{"metrics": {"clicks": "590"}}]},
            "client_email": "someone@example.com"}
    base.update(kw)
    return base


def _said(fn):
    try:
        fn()
    except es.EstimateError as e:
        return str(e)
    return ""


def comparison_contract(store, label):
    """Round 829: what any store must do to keep a 30 day comparison on the estimate.
    A store from before round 829 (neither method) is skipped and says so; a store
    with only one of the two methods fails."""
    has = [hasattr(store, n) for n in ("record_comparison", "comparisons")]
    if not any(has):
        print(f"SKIP R829 {label}: this store is from before round 829 and keeps no comparisons")
        return None
    check(f"R829 {label}: the store has both record_comparison and comparisons", all(has), has)
    if not all(has):
        return None
    eid = store.save(PKG, by="rep@example.com")["id"]
    store.save(PKG, by="rep@example.com", estimate_id=eid)
    store.approve(eid, 1, by="lead@example.com")
    check(f"R829 {label}: no comparison before a send", store.comparisons(eid) == [])
    check(f"R829 {label}: a version with no send cannot keep a comparison",
          _said(lambda: store.record_comparison(eid, 1, COMPARED(), by="lead@example.com")) == es.NO_SEND_TO_COMPARE)
    store.record_sent(eid, 1, SENT(), by="lead@example.com")
    r = store.record_comparison(eid, 1, COMPARED(), by="lead@example.com")
    check(f"R829 {label}: the comparison keeps the key, category, tier, window and totals",
          r["id"] == eid and r["version"] == 1 and r["customer_id"] == CID and r["campaign"] == CAMP
          and r["compared_on"] == "2026-12-05" and r["state"] == "complete" and r["tier"] == 5000 and r["share"] == 1
          and r["window"] == {"start": "2026-11-01", "end": "2026-11-30", "days": 30}
          and r["category_ids"] == [2161484, 77] and r["category_name"] == "Ford Dealers General"
          and r["clicks"] == {"forecast": 612.25, "actual": 590} and r["cost"] == {"forecast": 4934.21, "actual": 4810.5}
          and r["conversions"] == {"forecast": 31.5, "actual": None} and len(r["rows"]) == 2
          and r["recorded_by"] == "lead@example.com" and r["recorded_at"].endswith("+00:00"), r)
    check(f"R829 {label}: nothing else is kept (no Google text, no time zone, no personal data)",
          set(r) == set(es.COMPARISON_FIELDS) | {"id", "version", "recorded_by", "recorded_at"}
          and "someone@example.com" not in json.dumps(r) and "America" not in json.dumps(r), sorted(r))
    check(f"R829 {label}: read back", store.comparisons(eid) == [r] and store.comparisons(eid, 1) == [r]
          and store.comparisons(eid, 2) == [], store.comparisons(eid))
    again = store.record_comparison(eid, 1, COMPARED(clicks={"forecast": 1, "actual": 2}, tier=900), by="other@example.com")
    check(f"R829 {label}: the same campaign the same day again keeps the first and returns it",
          again == r and store.comparisons(eid) == [r], again)
    r2 = store.record_comparison(eid, 1, COMPARED(compared_on="2026-12-06", category_name="x" * 500,
                                                  rows=[{"metric": "m" * 100, "forecast": 1.23456789, "actual": 0}]),
                                 by="lead@example.com")
    check(f"R829 {label}: another day is its own comparison, oldest first",
          [x["compared_on"] for x in store.comparisons(eid)] == ["2026-12-05", "2026-12-06"], store.comparisons(eid))
    check(f"R829 {label}: text is capped and numbers keep 4 places",
          len(r2["category_name"]) == es.SUMMARY_TEXT_MAX and len(r2["rows"][0]["metric"]) == es.COMPARE_METRIC_MAX
          and r2["rows"][0]["forecast"] == 1.2346 and r2["rows"][0]["low"] is None and r2["rows"][0]["verdict"] == "", r2)
    check(f"R829 {label}: a campaign this version was not sent as is refused",
          _said(lambda: store.record_comparison(eid, 1, COMPARED(campaign=f"customers/{CID}/campaigns/999"), by="x"))
          == es.NO_SEND_TO_COMPARE)
    check(f"R829 {label}: an account this version was not sent to is refused",
          _said(lambda: store.record_comparison(eid, 1, COMPARED(customer_id="5555555555",
                                                                 campaign="customers/5555555555/campaigns/111"), by="x"))
          == es.NO_SEND_TO_COMPARE)
    w = {"start": "2026-11-01", "end": "2026-11-30", "days": 30}
    bads = [("an account of 9 digits", COMPARED(customer_id="123456789")),
            ("a campaign in another account", COMPARED(campaign="customers/1111111111/campaigns/111")),
            ("a campaign id alone", COMPARED(campaign="111")),
            ("a campaign with a path trick", COMPARED(campaign=f"{CAMP}/../2")),
            ("a day that is not one", COMPARED(compared_on="yesterday")),
            ("a day not in the calendar", COMPARED(compared_on="2026-02-30")),
            ("a comparison that had not started", COMPARED(state="not_started")),
            ("no window", COMPARED(window=None)),
            ("31 days", COMPARED(window=dict(w, start="2026-10-31", days=31))),
            ("days that do not add up", COMPARED(window=dict(w, days=29))),
            ("a window that ends on the day compared", COMPARED(window={"start": "2026-11-06", "end": "2026-12-05", "days": 30})),
            ("a window that ends before it starts", COMPARED(window={"start": "2026-11-30", "end": "2026-11-01", "days": 1})),
            ("days as text", COMPARED(window=dict(w, days="30"))),
            ("a tier of 0", COMPARED(tier=0)), ("a tier of nan", COMPARED(tier=float("nan"))),
            ("a tier of True", COMPARED(tier=True)), ("a tier over 100 million", COMPARED(tier=100_000_001)),
            ("a share of 0", COMPARED(share=0)), ("a share over 1", COMPARED(share=1.5)),
            ("41 rows", COMPARED(rows=[{"metric": "Clicks"}] * 41)), ("rows as text", COMPARED(rows="Clicks")),
            ("a row that is not a dict", COMPARED(rows=["x"])), ("a row with no metric", COMPARED(rows=[{"forecast": 1}])),
            ("a verdict that is not one", COMPARED(rows=[{"metric": "Clicks", "verdict": "great"}])),
            ("a negative actual", COMPARED(rows=[{"metric": "Clicks", "actual": -1}])),
            ("an endless forecast", COMPARED(rows=[{"metric": "Clicks", "forecast": float("inf")}])),
            ("clicks as text", COMPARED(clicks="590")), ("clicks in words", COMPARED(clicks={"actual": "590"})),
            ("a cost over a trillion", COMPARED(cost={"actual": 2e12})),
            ("21 category ids", COMPARED(category_ids=list(range(1, 22)))),
            ("a category id in words", COMPARED(category_ids=["abc"])), ("a category id of True", COMPARED(category_ids=[True])),
            ("not a dict", "x")]
    for what, bad in bads:
        check(f"R829 {label}: {what} is refused", raises(lambda b=bad: store.record_comparison(eid, 1, b, by="x")))
    for bad in ("", "  ", None):
        check(f"R829 {label}: keeper {bad!r} is refused",
              raises(lambda b=bad: store.record_comparison(eid, 1, COMPARED(compared_on="2026-12-09"), by=b)))
    for bad in (0, 3, True, "1", None):
        check(f"R829 {label}: version {bad!r} is refused", raises(lambda b=bad: store.record_comparison(eid, b, COMPARED(), by="x")))
    check(f"R829 {label}: an unknown estimate is refused",
          raises(lambda: store.record_comparison("est_0123456789abcdef", 1, COMPARED(), by="x"))
          and raises(lambda: store.comparisons("est_0123456789abcdef")))
    check(f"R829 {label}: a bad id is refused", raises(lambda: store.comparisons("../x"))
          and raises(lambda: store.record_comparison("../x", 1, COMPARED(), by="x")))
    check(f"R829 {label}: refused comparisons kept nothing", len(store.comparisons(eid)) == 2)
    check(f"R829 {label}: changing a returned comparison changes nothing",
          (lambda x: (x[0]["clicks"].update(actual=-5), store.comparisons(eid)[0]["clicks"]["actual"] == 590)[1])(store.comparisons(eid)))
    check(f"R829 {label}: the sent record and the versions are untouched",
          len(store.sent_records(eid)) == 1 and [v["version"] for v in store.versions(eid)] == [1, 2])
    check(f"R829 {label}: no way to remove or replace a comparison",
          not any(hasattr(store, n) for n in ("delete_comparison", "remove_comparison", "replace_comparison")))
    return eid


contract(es.MemoryStore(), "memory")
with tempfile.TemporaryDirectory() as tmp:
    fs = es.FolderStore(os.path.join(tmp, "estimates folder"))
    check("folder: an empty or missing folder lists nothing", fs.list() == [])
    eid = contract(fs, "folder")
    d = os.path.join(tmp, "estimates folder", eid)
    vfiles = sorted(n for n in os.listdir(d) if n.startswith("v"))
    check("folder: one file per version", vfiles[:2] == ["v1.json", "v2.json"] and all(n.endswith(".json") for n in vfiles), os.listdir(d))
    check("folder: one approval file per approved version, create only", "a1.json" in os.listdir(d)
          and oct(os.stat(os.path.join(d, "a1.json")).st_mode & 0o777) == "0o600", os.listdir(d))
    check("folder: files are private to the owner", oct(os.stat(os.path.join(d, "v1.json")).st_mode & 0o777) == "0o600")
    fs2 = es.FolderStore(os.path.join(tmp, "estimates folder"))
    check("folder: a second store over the same folder reads the same", fs2.get(eid)["version"] == 3)
    # create only: many writers at once never replace a version
    errs, recs = [], []
    def w():
        try:
            recs.append(fs.save(PKG, by="t", estimate_id=eid)["version"])
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=w) for _ in range(12)]
    [t.start() for t in ts]; [t.join() for t in ts]
    check("folder: 12 writers at once get 12 distinct versions", not errs and sorted(recs) == list(range(4, 16)), (errs, sorted(recs)))
    # unreadable or tampered files
    open(os.path.join(tmp, "estimates folder", "notes.txt"), "w").write("x")
    os.makedirs(os.path.join(tmp, "estimates folder", "est_ffffffffffffffff"))
    open(os.path.join(tmp, "estimates folder", "est_ffffffffffffffff", "v1.json"), "w").write("{broken")
    swapped = os.path.join(tmp, "estimates folder", "est_eeeeeeeeeeeeeeee")
    os.makedirs(swapped)
    rec = json.load(open(os.path.join(d, "v1.json"))); open(os.path.join(swapped, "v1.json"), "w").write(json.dumps(rec))
    ids = [r["id"] for r in fs.list()]
    check("folder: stray files, broken and swapped records are left out of the list", "est_ffffffffffffffff" not in ids
          and "est_eeeeeeeeeeeeeeee" not in ids and eid in ids, ids)
    check("folder: a broken record is a plain error", raises(lambda: fs.get("est_ffffffffffffffff")))
    check("folder: a record filed under another id is a plain error", raises(lambda: fs.get("est_eeeeeeeeeeeeeeee")))

s = es.summary(PKG)
check("summary: name, prepared for, website, category", (s["name"], s["prepared_for"], s["url"], s["category"]) ==
      (PKG["estimate"]["name"], PKG["estimate"]["prepared_for"], PKG["estimate"]["url"], PKG["category"]["name"]), s)
check("summary: valid 90 days from the estimate date", s["valid_until"] == "2027-01-11", s["valid_until"])
check("summary: the tiers", len(s["tiers"]) == len(PKG["tiers"]) and all(isinstance(t, (int, float)) for t in s["tiers"]), s["tiers"])
check("status: valid on the last day, expired the day after", es.status(s, datetime.date(2027, 1, 11)) == "valid"
      and es.status(s, datetime.date(2027, 1, 12)) == "expired")
odd = es.summary({"estimate": {"name": " a\n\tb " + "x" * 300, "date": "soon", "expires_days": "lots"}, "tiers": [{"budget": float("inf")}, True, 5000]})
check("summary: odd values are tidied, never raise", odd["name"].startswith("a b") and len(odd["name"]) == 200 and odd["date"] == ""
      and odd["valid_until"] == "" and odd["tiers"] == [5000] and es.status(odd, datetime.date.today()) == "undated", odd)
check("summary: an untitled estimate", es.summary({"estimate": {}})["name"] == "Untitled estimate")
check("ids are random and well formed", len({es.new_id() for _ in range(200)}) == 200)

src = open(os.path.join(ROOT, "estimates.py"), encoding="utf-8").read()
# review R327 fixes
ms = es.MemoryStore()
check("R327-1 a failed memory save leaves the list working", raises(lambda: ms.save({"estimate": {}, "tiers": 5, "x": float("inf")}, by="a")) and ms.list() == [])
for bad in ({"estimate": {}, "category": "abc"}, {"estimate": {}, "category": [1]}, {"estimate": {}, "tiers": 5},
            {"estimate": {"date": "9999-12-31", "expires_days": 3650}}):
    try:
        r = ms.save(bad, by="a"); ok = isinstance(r["summary"], dict)
    except es.EstimateError:
        ok = True
    except Exception:  # noqa: BLE001
        ok = False
    check(f"R327-2 {str(bad)[:45]} saves or is a plain error", ok)
deep = {"estimate": {}}; cur = deep
for _ in range(100000):
    cur["n"] = {}; cur = cur["n"]
check("R327-2 a package nested 100,000 deep is a plain error", raises(lambda: ms.save(deep, by="a")))
check("R327-2 the list still works after all that", isinstance(ms.list(), list))
with tempfile.TemporaryDirectory() as tmp:
    root = os.path.join(tmp, "store")
    fs = es.FolderStore(root)
    check("R327-1 a failed folder save leaves no folder", raises(lambda: fs.save({"estimate": {}, "x": float("nan")}, by="a"))
          and (not os.path.isdir(root) or os.listdir(root) == []))
    a = fs.save(PKG, by="a"); d = os.path.join(root, a["id"])
    open(os.path.join(d, "v2.json"), "w").write('{"id": "est_')
    check("R327-3 a truncated newest version falls back to the last good one", fs.get(a["id"])["version"] == 1)
    check("R327-3 the estimate stays in the list", a["id"] in [r["id"] for r in fs.list()])
    check("R327-3 versions lists the readable ones", [v["version"] for v in fs.versions(a["id"])] == [1])
    check("R327-3 the next save takes the number after the damaged one", fs.save(PKG, by="a", estimate_id=a["id"])["version"] == 3)
    os.makedirs(os.path.join(d, "v4.json"))
    check("R327-3 a folder named like a version is skipped", fs.get(a["id"])["version"] == 3)
    check("R327-3 no temporary files are left behind", not [n for n in os.listdir(d) if n.startswith(".tmp-")], os.listdir(d))
    outside = os.path.join(tmp, "outside"); os.makedirs(outside)
    rec = json.load(open(os.path.join(d, "v1.json"))); rec["id"] = "est_1111111111111111"
    open(os.path.join(outside, "v1.json"), "w").write(json.dumps(rec))
    os.symlink(outside, os.path.join(root, "est_1111111111111111"))
    check("R327-O1 a linked estimate folder is not listed", "est_1111111111111111" not in [r["id"] for r in fs.list()])
    check("R327-O1 a linked estimate folder cannot be read", raises(lambda: fs.get("est_1111111111111111")))
    check("R327-O1 nothing is written through a linked folder", raises(lambda: fs.save(PKG, by="a", estimate_id="est_1111111111111111"))
          and os.listdir(outside) == ["v1.json"])
    b = fs.save(PKG, by="b"); db = os.path.join(root, b["id"])
    os.symlink(os.path.join(d, "v1.json"), os.path.join(db, "v2.json"))
    check("R327-O1 a linked version file is not read", fs.get(b["id"])["version"] == 1 and fs.get(b["id"])["id"] == b["id"])
    c = fs.save(PKG, by="c"); dc = os.path.join(root, c["id"])
    r1 = json.load(open(os.path.join(dc, "v1.json"))); r1["version"] = 99
    open(os.path.join(dc, "v2.json"), "w").write(json.dumps(r1))
    check("R327-O2 a version whose number disagrees with its file is skipped", fs.get(c["id"])["version"] == 1)
    r1["version"] = 1000000; open(os.path.join(dc, "v1000000.json"), "w").write(json.dumps(r1))
    check("R327-O3 versions past 999,999 are seen and the next save follows", fs.save(PKG, by="c", estimate_id=c["id"])["version"] == 1000001)
    afile = os.path.join(tmp, "a file"); open(afile, "w").write("x")
    check("R327-O4 a store path that is a file lists nothing", es.FolderStore(afile).list() == [])
    check("R327-O4 and saving there is a plain error", raises(lambda: es.FolderStore(afile).save(PKG, by="a")))

d700 = {}; x = d700
for _ in range(700):
    x["a"] = {}; x = x["a"]
ms2 = es.MemoryStore()
check("R327 recheck a package 700 levels deep is a plain error and stores nothing", raises(lambda: ms2.save({"estimate": d700}, by="a")) and ms2.list() == [])
class BadText:
    def __str__(self):
        raise RuntimeError("no")
check("R327 recheck a saver whose text cannot be read is a plain error", raises(lambda: ms2.save(PKG, by=BadText())) and ms2.list() == [])
with tempfile.TemporaryDirectory() as tmp2:
    f2 = es.FolderStore(tmp2)
    check("R327 recheck and the folder store makes no folder for it", raises(lambda: f2.save(PKG, by=BadText())) and os.listdir(tmp2) == [])
check("R327 recheck 64 levels is fine", isinstance(ms2.save({"estimate": {}, "deep": __import__("functools").reduce(lambda acc, _: {"a": acc}, range(60), {})}, by="a"), dict))

def message(fn):
    try:
        fn()
    except es.EstimateError as e:
        return str(e)
    return ""
for short in ("est_123", "est_0123456789abcde", "est_0123456789abcdef0"):
    check(f"an id of the wrong length {short!r} is refused as not an id", message(lambda x=short: es.MemoryStore().get(x)) == "that is not an estimate id")

# ---------------------------------------------------------------- round 328: DocumentStore
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fake_documents as fd  # noqa: E402

db = fd.DB()
ds = es.DocumentStore(db.collection("lms_estimates"))
d_eid = contract(ds, "document")
check("document: every document Firestore would take (shape and size checked by the fake)", len(db.docs) > 0)
check("document: the package is kept as JSON text in its version",
      all(isinstance(v.get("package_json"), str) for p_, v in db.docs.items() if "/versions/" in p_))
check("document: version documents are numbered v000001",
      f"lms_estimates/{d_eid}/versions/v000001" in db.docs and f"lms_estimates/{d_eid}/versions/v000002" in db.docs)
db.calls.clear(); ds.list(limit=7)
check("document: the list is one ordered query with the limit", db.calls == [("stream", "lms_estimates", ("saved_at", "DESCENDING"), 7)], db.calls)

# A package with arrays inside arrays (Firestore refuses those in a document) still saves.
nested = copy.deepcopy(PKG); nested["grid"] = [[1, 2], [3, [4]]]
rec = ds.save(nested, by="a")
check("document: arrays inside arrays save as text and come back", ds.get(rec["id"])["package"]["grid"] == [[1, 2], [3, [4]]])

# A lost list update: the version is kept, reads step past the stale row, the next save repairs it.
db2 = fd.DB(); s2 = es.DocumentStore(db2.collection("c"))
r1 = s2.save(PKG, by="a")
db2.fail = lambda op, path: op == "set"
renamed = copy.deepcopy(PKG); renamed["estimate"]["name"] = "Second"
check("document: a lost list update is a plain error", "list could not be updated" in message(lambda: s2.save(renamed, by="a", estimate_id=r1["id"])))
db2.fail = None
check("document: the version was kept and is the newest", s2.get(r1["id"])["version"] == 2 and s2.get(r1["id"])["summary"]["name"] == "Second")
check("document: the stale row still lists version 1", s2.list()[0]["version"] == 1)
check("document: versions see both", [v["version"] for v in s2.versions(r1["id"])] == [1, 2])
r3 = s2.save(PKG, by="a", estimate_id=r1["id"])
check("document: the next save takes 3 and repairs the row", r3["version"] == 3 and s2.list()[0]["version"] == 3)

# Someone else took the next number between the read and the create.
db3 = fd.DB(); s3 = es.DocumentStore(db3.collection("c"))
r = s3.save(PKG, by="a")
real_newest = s3._newest
s3._newest = lambda eid, head: 1   # as if the read happened before the other save
db3.docs[f"c/{r['id']}/versions/v000002"] = dict(db3.docs[f"c/{r['id']}/versions/v000001"], version=2)
got = s3.save(PKG, by="b", estimate_id=r["id"])
s3._newest = real_newest
check("document: a number taken meanwhile is skipped, never replaced", got["version"] == 3
      and db3.docs[f"c/{r['id']}/versions/v000002"]["saved_by"] == "a")

# Failing reads and writes are plain sentences.
db4 = fd.DB(); s4 = es.DocumentStore(db4.collection("c"))
r4 = s4.save(PKG, by="a")
for op in ("get", "stream", "create"):
    db4.fail = lambda o, path, op=op: o == op
    fn = {"get": lambda: s4.get(r4["id"]), "stream": lambda: s4.list(), "create": lambda: s4.save(PKG, by="a")}[op]
    check(f"document: a failed {op} is a plain error", raises(fn))
db4.fail = None
check("document: a failed create stored nothing new", len(s4.list()) == 1)
tries = []
db4.fail = lambda o, path: (o == "create" and not tries.append(path)) or False
check("document: a failed create is tried once, not as a taken number", raises(lambda: s4.save(PKG, by="a")) and len(tries) == 1, tries)
db4.fail = None

# A damaged version never hides the estimate; a damaged row never breaks the list.
db5 = fd.DB(); s5 = es.DocumentStore(db5.collection("c"))
r5 = s5.save(PKG, by="a"); s5.save(PKG, by="a", estimate_id=r5["id"])
db5.docs[f"c/{r5['id']}/versions/v000002"]["package_json"] = "{not json"
check("document: a damaged newest version falls back to the one before", s5.get(r5["id"])["version"] == 1)
check("document: asking for the damaged version is a plain error", raises(lambda: s5.get(r5["id"], 2)))
check("document: versions skip the damaged one", [v["version"] for v in s5.versions(r5["id"])] == [1])
db5.docs[f"c/{r5['id']}/versions/v000001"]["id"] = "est_ffffffffffffffff"
check("document: a version that names another estimate is refused", raises(lambda: s5.get(r5["id"], 1)))
db5.docs["c/est_aaaaaaaaaaaaaaaa"] = {"id": "../x", "saved_at": "9999", "version": 1}
db5.docs["c/est_bbbbbbbbbbbbbbbb"] = {"id": "est_bbbbbbbbbbbbbbbb", "saved_at": "9998", "version": 1, "tiers": ["x", 5, True, float("nan")], "name": "<b>" * 300}
rows5 = s5.list()
check("document: a row with a bad id is left out of the list", all(es.ID_RE.fullmatch(x["id"]) for x in rows5) and len(rows5) == 2)
odd = next(x for x in rows5 if x["id"] == "est_bbbbbbbbbbbbbbbb")
check("document: odd row values are cleaned", odd["tiers"] == [5] and len(odd["name"]) <= es.SUMMARY_TEXT_MAX and odd["prepared_for"] == "")

big = dict(PKG, blob="x" * (es.DocumentStore.MAX_DOCUMENT_BYTES + 1))
check("document: a package over 900 KB is refused before any write", raises(lambda: fd and es.DocumentStore(fd.DB().collection("c")).save(big, by="a")))
db6 = fd.DB(); s6 = es.DocumentStore(db6.collection("c"))
try:
    s6.save(big, by="a")
except es.EstimateError:
    pass
check("document: and nothing was written", db6.docs == {})
# Round 723 (decisions Nov 8 item 2.5): delete_pending is the one place that removes
# anything (one pending, never sent version); everywhere else stays append only.
def outside_delete(text):
    return re.sub(r"\n    def delete_pending\(.*?(?=\n    def |\nclass |\Z)", "\n", text, flags=re.S)


check("document: no delete call anywhere in the store but delete_pending",
      "delete(" not in outside_delete(src.split("class DocumentStore")[1])
      and src.count("def delete_pending(") == 3)

# Review R328-O1: a new estimate whose row was lost names its id, so it is saved again under it.
db7 = fd.DB(); s7 = es.DocumentStore(db7.collection("c"))
db7.fail = lambda op, path: op == "set"
try:
    s7.save(PKG, by="a"); lost = None
except es.EstimateError as e:
    lost = e.estimate_id
db7.fail = None
check("R328-O1 the lost row's error names the new id", lost is not None and es.ID_RE.fullmatch(lost) is not None)
again = s7.save(PKG, by="a", estimate_id=lost)
check("R328-O1 saving again under it lists one estimate with two versions", again["version"] == 2 and len(s7.list()) == 1
      and len([p_ for p_ in db7.docs if "/versions/" in p_]) == 2)
check("R328-O1 other errors carry no id", es.EstimateError("x").estimate_id is None)

# Review R328-O3: a create retried after a lost answer finds its own document and is not saved twice.
db8 = fd.DB(); s8 = es.DocumentStore(db8.collection("c"))
r8 = s8.save(PKG, by="a")
real_create = fd.Doc.create
def create_twice(self, data):
    real_create(self, data)
    raise fd.AlreadyExists(self.path)   # the first try landed; the retry is what answered
fd.Doc.create = create_twice
try:
    got8 = s8.save(PKG, by="a", estimate_id=r8["id"])
finally:
    fd.Doc.create = real_create
check("R328-O3 a retried create is this save, not a rival", got8["version"] == 2
      and len([p_ for p_ in db8.docs if "/versions/" in p_]) == 2 and s8.list()[0]["version"] == 2)
other = copy.deepcopy(PKG); other["estimate"]["name"] = "Someone else"
db8.docs[f"c/{r8['id']}/versions/v000003"] = dict(db8.docs[f"c/{r8['id']}/versions/v000002"], version=3, saved_by="b")
real_newest8 = s8._newest
s8._newest = lambda eid, head: 2
got9 = s8.save(other, by="a", estimate_id=r8["id"])
s8._newest = real_newest8
check("R328-O3 a different save under the same number is still skipped", got9["version"] == 4
      and db8.docs[f"c/{r8['id']}/versions/v000003"]["saved_by"] == "b")

# ---------------------------------------------------------------- round 389: approval, document store specifics
db9 = fd.DB(); s9 = es.DocumentStore(db9.collection("c"))
r9 = s9.save(PKG, by="rep@example.com")
a9 = s9.approve(r9["id"], 1, by="lead@example.com")
check("R389 document: the approval is its own create only document", f"c/{r9['id']}/approvals/v000001" in db9.docs
      and db9.docs[f"c/{r9['id']}/approvals/v000001"]["approved_by"] == "lead@example.com")
db9.calls.clear(); rows9 = s9.list(limit=5)
check("R389 document: the list shows the approval with no extra reads", rows9[0]["approval"] == "approved"
      and db9.calls == [("stream", "c", ("saved_at", "DESCENDING"), 5)], (rows9, db9.calls))
r9b = s9.save(PKG, by="rep@example.com", estimate_id=r9["id"])
check("R389 document: a new version's list row is pending (the save writes a fresh row)", s9.list()[0]["approval"] == "pending"
      and s9.list()[0]["version"] == 2 and "approved_version" not in db9.docs[f"c/{r9['id']}"])
s9.approve(r9["id"], 1, by="x@example.com")
check("R389 document: approving an older version leaves the newest row pending", s9.list()[0]["approval"] == "pending")
db9.docs[f"c/{r9['id']}"]["approved_version"] = 2; db9.docs[f"c/{r9['id']}"]["approved_by"] = ""
check("R389 document: a row flag without who approved is not an approval", s9.list()[0]["approval"] == "pending")
check("R389 document: get and approval read the approval document, not the row", s9.get(r9["id"])["approval"] == "pending"
      and s9.approval(r9["id"], 2) is None)
db9.fail = lambda op, path: op == "get" and "/approvals/" in path
check("R389 document: a failed approval read is an error, never pending or approved", raises(lambda: s9.approval(r9["id"], 1))
      and raises(lambda: s9.get(r9["id"], 1)))
db9.fail = lambda op, path: op == "create" and "/approvals/" in path
check("R389 document: a failed approval create is a plain error", message(lambda: s9.approve(r9["id"], 2, by="a")) == "the approval could not be saved")
db9.fail = None
check("R389 document: and it is still pending", s9.approval(r9["id"], 2) is None)
db9.fail = lambda op, path: op == "set"
a9b = s9.approve(r9["id"], 2, by="lead@example.com")
db9.fail = None
check("R389 document: a lost row update keeps the approval; only the list badge lags",
      s9.approval(r9["id"], 2) == a9b and s9.get(r9["id"])["approval"] == "approved")
db9.docs[f"c/{r9['id']}/approvals/v000002"]["version"] = 1
check("R389 document: an approval filed under another version is not an approval", s9.approval(r9["id"], 2) is None)
# Round 738 (outside review C731-1): an approval counts only once its version is held.
db38 = fd.DB(); s38 = es.DocumentStore(db38.collection("c"))
r38 = s38.save(PKG, by="rep@example.com"); s38.save(PKG, by="rep@example.com", estimate_id=r38["id"])
ap38 = f"c/{r38['id']}/approvals/v000001"
db38.fail = lambda op, path: op == "update" and path == ap38
check("R738 document: a hold that cannot be finished says so", message(lambda: s38.approve(r38["id"], 1, by="lead@example.com"))
      == es.APPROVAL_UNSURE)
db38.fail = None
check("R738 document: an unheld approval is no approval", db38.docs[ap38].get("held") is False
      and s38.approval(r38["id"], 1) is None and s38.get(r38["id"], 1)["approval"] == "pending")
check("R738 document: and no delete goes past it", message(lambda: s38.delete_pending(r38["id"], 1, by="lead@example.com"))
      == es.APPROVAL_UNFINISHED_NO_DELETE)
a38 = s38.approve(r38["id"], 1, by="other@example.com")
check("R738 document: approving again finishes it; readers never see the held field",
      db38.docs[ap38].get("held") is True and a38["approved_by"] == "lead@example.com" and "held" not in a38
      and s38.approval(r38["id"], 1) == a38)
db38.docs[ap38].pop("held")
check("R738 document: an approval saved before round 738 still counts", s38.approval(r38["id"], 1) == a38)
real_create9 = fd.Doc.create
def create_twice9(self, data):
    real_create9(self, data)
    raise fd.AlreadyExists(self.path)
r10 = s9.save(PKG, by="a")
fd.Doc.create = create_twice9
try:
    a10 = s9.approve(r10["id"], 1, by="lead@example.com")
finally:
    fd.Doc.create = real_create9
check("R389 document: a retried approval create reads back its own approval", a10["approved_by"] == "lead@example.com"
      and s9.approval(r10["id"], 1)["approved_by"] == "lead@example.com")
db9.docs[f"c/{r10['id']}/versions/v000001"]["package_json"] = "{broken"
r11 = s9.save(PKG, by="a"); db9.docs[f"c/{r11['id']}/versions/v000001"]["package_json"] = "{broken"
check("R389 document: a damaged version is never approved", raises(lambda: s9.approve(r11["id"], 1, by="a")) and s9.approval(r11["id"], 1) is None)
with tempfile.TemporaryDirectory() as tmp9:
    f9 = es.FolderStore(tmp9); r12 = f9.save(PKG, by="a")
    open(os.path.join(tmp9, r12["id"], "a1.json"), "w").write("{broken")
    check("R389 folder: a damaged approval file is pending, and is never replaced", f9.approval(r12["id"], 1) is None
          and raises(lambda: f9.approve(r12["id"], 1, by="a")) and open(os.path.join(tmp9, r12["id"], "a1.json")).read() == "{broken")
    r13 = f9.save(PKG, by="a")
    open(os.path.join(tmp9, r13["id"], "v1.json"), "w").write("{broken")
    check("R389 folder: a damaged version is never approved", raises(lambda: f9.approve(r13["id"], 1, by="a"))
          and not os.path.exists(os.path.join(tmp9, r13["id"], "a1.json")))
    r14 = f9.save(PKG, by="a"); errs14, got14 = [], []
    def ap(n):
        try:
            got14.append(f9.approve(r14["id"], 1, by=f"p{n}@example.com")["approved_by"])
        except Exception as e:  # noqa: BLE001
            errs14.append(e)
    ts14 = [threading.Thread(target=ap, args=(i,)) for i in range(10)]
    [t.start() for t in ts14]; [t.join() for t in ts14]
    check("R389 folder: ten approvers at once: one approval, everyone sees the same one", not errs14 and len(set(got14)) == 1
          and got14[0] == f9.approval(r14["id"], 1)["approved_by"], (errs14, got14))
# Review R389-F1: a save between approve's check and its row write never leaves the list on an older approved row.
db15 = fd.DB(); s15 = es.DocumentStore(db15.collection("c")); r15 = s15.save(PKG, by="a")
_orig_newest15, _calls15 = es.DocumentStore._newest, {"n": 0}
def _nw15(self, e, head):
    out = _orig_newest15(self, e, head); _calls15["n"] += 1
    if _calls15["n"] == 2:
        es.DocumentStore.save(self, PKG, by="b", estimate_id=r15["id"])
    return out
es.DocumentStore._newest = _nw15
try:
    s15.approve(r15["id"], 1, by="lead@example.com")
finally:
    es.DocumentStore._newest = _orig_newest15
row15 = s15.list()[0]
check("R389-F1 a save racing an approval: the list row is the newest version, pending", row15["version"] == 2
      and row15["approval"] == "pending" and s15.approval(r15["id"], 1) is not None, row15)
# Review R389-F2: a damaged approval says so plainly.
with tempfile.TemporaryDirectory() as tmp16:
    f16 = es.FolderStore(tmp16); r16 = f16.save(PKG, by="a")
    open(os.path.join(tmp16, r16["id"], "a1.json"), "w").write("{trunc")
    check("R389-F2 a damaged approval file says it is damaged", message(lambda: f16.approve(r16["id"], 1, by="a")) == es.DAMAGED_APPROVAL)
    # Review R389-F3: an approval file of the wrong shape is not an approval.
    r17 = f16.save(PKG, by="a"); d17 = os.path.join(tmp16, r17["id"])
    for bad in ({"id": r16["id"], "version": 1, "approved_by": "x", "approved_at": "t"},
                {"id": r17["id"], "version": 2, "approved_by": "x", "approved_at": "t"},
                {"id": r17["id"], "version": 1, "approved_by": " ", "approved_at": "t"},
                {"id": r17["id"], "version": 1, "approved_by": "x"}):
        p17 = os.path.join(d17, "a1.json")
        if os.path.exists(p17):
            os.unlink(p17)
        open(p17, "w").write(json.dumps(bad))
        check(f"R389-F3 an approval file {sorted(bad)} that does not match is pending", f16.approval(r17["id"], 1) is None
              and f16.versions(r17["id"])[0]["approval"] == "pending" and f16.get(r17["id"])["approval"] == "pending"
              and next(r for r in f16.list() if r["id"] == r17["id"])["approval"] == "pending")
r18 = s15.save(PKG, by="a"); db15.docs[f"c/{r18['id']}/approvals/v000001"] = {"id": r18["id"], "version": 1}
check("R389-F2 a damaged approval document says it is damaged and stays pending",
      message(lambda: s15.approve(r18["id"], 1, by="a")) == es.DAMAGED_APPROVAL and s15.approval(r18["id"], 1) is None)

check("R389 approval_state: anything but approved is pending", es.approval_state({"approval": "approved"}) == "approved"
      and es.approval_state({"approval": "APPROVED"}) == "pending" and es.approval_state(None) == "pending"
      and es.approval_state({}) == "pending")

_kept = outside_delete(src)
check("no em dash, no network imports, nothing removes files but its own temporary name (and delete_pending)",
      chr(0x2014) not in src and "urllib" not in src
      and "socket" not in src and "os.remove" not in src and _kept.count("unlink(") == 1 and "os.unlink(tmp)" in _kept
      and "rmdir" not in _kept and "rmtree" not in src and "os.replace" not in src and "os.rename" not in src
      and src.count("unlink(") == 2 and src.count("os.rmdir(d)") == 1)

# ---------------------------------------------------------------- round 617: the sent record
# CID and SENT are defined with round 829's comparison contract, above contract's first call.


def sent_contract(store, label):
    eid = store.save(PKG, by="rep@example.com")["id"]
    store.save(PKG, by="rep@example.com", estimate_id=eid)
    check(f"R617 {label}: no sent records yet", store.sent_records(eid) == [])
    check(f"R617 {label}: a pending version cannot be recorded as sent",
          message(lambda: store.record_sent(eid, 1, SENT(), by="lead@example.com")) == es.NOT_APPROVED_SENT)
    check(f"R617 {label}: and nothing was kept", store.sent_records(eid) == [])
    store.approve(eid, 1, by="lead@example.com")
    r = store.record_sent(eid, 1, SENT(), by="lead@example.com")
    check(f"R617 {label}: the record names the account, campaign, budget, ad groups and tier",
          r["customer_id"] == CID and r["campaign"].endswith("/campaigns/111") and r["budget"].endswith("/campaignBudgets/222")
          and r["ad_groups"] == [f"customers/{CID}/adGroups/333"] and r["monthly_budget"] == 5000 and r["daily_budget"] == 164.47
          and r["version"] == 1 and r["id"] == eid and r["recorded_by"] == "lead@example.com"
          and r["recorded_at"].endswith("+00:00"), r)
    check(f"R617 {label}: read back", store.sent_records(eid) == [r] and store.sent_records(eid, 1) == [r]
          and store.sent_records(eid, 2) == [], store.sent_records(eid))
    again = store.record_sent(eid, 1, SENT(campaign_name="other words"), by="someone@example.com")
    check(f"R617 {label}: a retried record of the same campaign returns the first", again == r, again)
    check(f"R617 {label}: another campaign for the same version and account is refused",
          message(lambda: store.record_sent(eid, 1, SENT(campaign=f"customers/{CID}/campaigns/999"), by="x")) == es.SENT_TAKEN)
    other = "9876543210"
    r2 = store.record_sent(eid, 1, SENT(customer_id=other, campaign=f"customers/{other}/campaigns/5", budget="",
                                        ad_groups=[], monthly_budget=None, daily_budget=None,
                                        sent_at="2026-10-29T03:00:00-07:00"), by="x")
    check(f"R617 {label}: another account is its own record, times kept in UTC",
          r2["customer_id"] == other and r2["sent_at"] == "2026-10-29T10:00:00+00:00" and r2["budget"] == ""
          and r2["monthly_budget"] is None, r2)
    check(f"R617 {label}: oldest first", [x["customer_id"] for x in store.sent_records(eid, 1)] == [other, CID],
          store.sent_records(eid, 1))
    bads = [("an account of 9 digits", SENT(customer_id="123456789")),
            ("an account in other digits", SENT(customer_id="١٢٣٤٥٦٧٨٩٠")),
            ("a campaign in another account", SENT(campaign="customers/1111111111/campaigns/1")),
            ("a campaign that is a budget", SENT(campaign=f"customers/{CID}/campaignBudgets/1")),
            ("a campaign with a path trick", SENT(campaign=f"customers/{CID}/campaigns/1/../2")),
            ("no campaign", SENT(campaign="")),
            ("a budget in another account", SENT(budget="customers/1111111111/campaignBudgets/1")),
            ("an ad group that is not one", SENT(ad_groups=["x"])),
            ("101 ad groups", SENT(ad_groups=[f"customers/{CID}/adGroups/{i}" for i in range(101)])),
            ("ad groups that are text", SENT(ad_groups="customers")),
            ("a budget of 0", SENT(monthly_budget=0)), ("a budget of nan", SENT(monthly_budget=float("nan"))),
            ("a budget of True", SENT(monthly_budget=True)), ("a budget as text", SENT(daily_budget="5")),
            ("a budget over 100 million", SENT(monthly_budget=100_000_001)),
            ("no time", SENT(sent_at="")), ("a time with no zone", SENT(sent_at="2026-10-29T10:00:00")),
            ("a time that is not one", SENT(sent_at="yesterday")), ("not a dict", "x")]
    for what, bad in bads:
        check(f"R617 {label}: {what} is refused", raises(lambda b=bad: store.record_sent(eid, 1, b, by="x")))
    for bad in ("", "  ", None):
        check(f"R617 {label}: recorder {bad!r} is refused", raises(lambda b=bad: store.record_sent(eid, 1, SENT(customer_id="5555555555", campaign="customers/5555555555/campaigns/1"), by=b)))
    for bad in (0, 3, True, "1", None):
        check(f"R617 {label}: version {bad!r} is refused", raises(lambda b=bad: store.record_sent(eid, b, SENT(), by="x")))
    check(f"R617 {label}: an unknown estimate is refused", raises(lambda: store.record_sent("est_0123456789abcdef", 1, SENT(), by="x"))
          and raises(lambda: store.sent_records("est_0123456789abcdef")))
    check(f"R617 {label}: a bad id is refused", raises(lambda: store.sent_records("../x")) and raises(lambda: store.record_sent("../x", 1, SENT(), by="x")))
    check(f"R617 {label}: refused records kept nothing", len(store.sent_records(eid)) == 2)
    check(f"R617 {label}: changing a returned record changes nothing",
          (lambda x: (x[0].update(campaign="z"), store.sent_records(eid)[0]["campaign"] != "z")[1])(store.sent_records(eid)))
    check(f"R617 {label}: no way to remove or replace a sent record",
          not any(hasattr(store, n) for n in ("delete_sent", "remove_sent", "unrecord", "replace_sent")))
    return eid


sent_contract(es.MemoryStore(), "memory")
with tempfile.TemporaryDirectory() as tmp:
    fs17 = es.FolderStore(os.path.join(tmp, "estimates folder"))
    e17 = sent_contract(fs17, "folder")
    d17 = os.path.join(tmp, "estimates folder", e17)
    check("R617 folder: one file per version and account", sorted(n for n in os.listdir(d17) if n.startswith("s"))
          == ["s1_1234567890.json", "s1_9876543210.json"], os.listdir(d17))
    open(os.path.join(d17, "s2_1234567890.json"), "w").write("{not json")
    fs17.approve(e17, 2, by="a")
    check("R617 folder: a damaged sent file is left out and never replaced",
          fs17.sent_records(e17, 2) == [] and "damaged" in message(lambda: fs17.record_sent(e17, 2, SENT(), by="a"))
          and open(os.path.join(d17, "s2_1234567890.json")).read() == "{not json")
    good = json.load(open(os.path.join(d17, "s1_1234567890.json")))
    open(os.path.join(d17, "s1_5555555555.json"), "w").write(json.dumps(good))
    check("R617 folder: a file whose name names another account is left out",
          [x["customer_id"] for x in fs17.sent_records(e17, 1)] == ["9876543210", "1234567890"])

db17 = fd.DB(); ds17 = es.DocumentStore(db17.collection("c"))
de17 = sent_contract(ds17, "document")
check("R617 document: one document per version and account",
      sorted(p_.rsplit("/", 1)[1] for p_ in db17.docs if "/sent/" in p_) == ["v000001_1234567890", "v000001_9876543210"])
db17.docs[f"c/{de17}/sent/v000001_1234567890"]["campaign"] = "customers/1234567890/campaigns/1/../9"
check("R617 document: a damaged sent document is left out", [x["customer_id"] for x in ds17.sent_records(de17)] == ["9876543210"])
check("R617 document: and it is never replaced", "damaged" in message(lambda: ds17.record_sent(de17, 1, SENT(), by="a")))
for op in ("stream", "create", "get"):
    dbx = fd.DB(); dsx = es.DocumentStore(dbx.collection("c"))
    ex = dsx.save(PKG, by="a")["id"]; dsx.approve(ex, 1, by="a")
    if op == "get":
        dsx.record_sent(ex, 1, SENT(), by="a")
        dbx.fail = lambda o, path: o == "get" and "/sent/" in path
        fn = lambda: dsx.record_sent(ex, 1, SENT(), by="a")
    else:
        dbx.fail = lambda o, path, op=op: o == op
        fn = (lambda: dsx.sent_records(ex)) if op == "stream" else (lambda: dsx.record_sent(ex, 1, SENT(), by="a"))
    check(f"R617 document: a failed {op} is a plain error", raises(fn))

check("R617 compare_from: 30 days after the send, UTC", es.compare_from({"sent_at": "2026-10-29T23:30:00-07:00"}) == "2026-11-29"
      and es.compare_from({"sent_at": "2026-10-29T10:15:00+00:00"}) == "2026-11-28")
check("R617-B1 a time at the edge of the calendar is refused, never a crash",
      raises(lambda: es.sent_record("est_0123456789abcdef", 1, SENT(sent_at="9999-12-31T23:00:00-05:00"), "a"))
      and raises(lambda: es.sent_record("est_0123456789abcdef", 1, SENT(sent_at="0001-01-01T00:00:00+01:00"), "a")))
with tempfile.TemporaryDirectory() as tmp:
    fsb = es.FolderStore(tmp); eb = fsb.save(PKG, by="a")["id"]; fsb.approve(eb, 1, by="a")
    okb = fsb.record_sent(eb, 1, SENT(), by="a")
    open(os.path.join(tmp, eb, "s1_1111111111.json"), "w").write(json.dumps(dict(okb, customer_id="1111111111",
        campaign="customers/1111111111/campaigns/1", budget="", ad_groups=[], sent_at="0001-01-01T00:00:00+01:00")))
    check("R617-B1 one record with an unreadable time never hides the others", fsb.sent_records(eb) == [okb], fsb.sent_records(eb))
check("R617 compare_from: a host date counts from that day", es.compare_from({"sent_at": "2026-10-29T03:00:00+00:00"}, "2026-10-28") == "2026-11-27"
      and raises(lambda: es.compare_from({}, "yesterday")) and raises(lambda: es.compare_from({"sent_at": "9999-12-31T00:00:00+00:00"})))
check("R617-N3 refusals use plain words", "budget is not a budget" in message(lambda: es.sent_record("est_0123456789abcdef", 1, SENT(budget="x"), "a")))
check("R617 compare_from: no time is refused", raises(lambda: es.compare_from({})) and raises(lambda: es.compare_from(None)))
src_after = open(os.path.join(ROOT, "estimates.py"), encoding="utf-8").read()
check("R617 still no em dash, no network import, nothing removed (but delete_pending)", chr(0x2014) not in src_after
      and "urllib" not in src_after and "socket" not in src_after and outside_delete(src_after).count("unlink(") == 1)

# ---------------------------------------------------------------- round 638: the sent record of one campaign per category
def CAMPS(n=3, **kw):
    rows = [{"campaign": f"customers/{CID}/campaigns/{111 + i}", "campaign_name": f"C{i}: plan",
             "budget": f"customers/{CID}/campaignBudgets/{222 + i}", "ad_groups": [f"customers/{CID}/adGroups/{333 + i}"],
             "monthly_budget": [3000, 1500.5, 499.5, 0][i] if i < 3 else 1, "daily_budget": 10.5} for i in range(n)]
    if n != 3:
        for r in rows:
            r["monthly_budget"] = None
    return rows


def camps_contract(store, label):
    eid = store.save(PKG, by="rep@example.com")["id"]
    store.approve(eid, 1, by="lead@example.com")
    r = store.record_sent(eid, 1, SENT(campaigns=CAMPS()), by="lead@example.com")
    check(f"R638 {label}: a one campaign per category send keeps every campaign, in order",
          [c["campaign"] for c in r["campaigns"]] == [f"customers/{CID}/campaigns/{n}" for n in (111, 112, 113)]
          and [c["monthly_budget"] for c in r["campaigns"]] == [3000, 1500.5, 499.5]
          and r["campaigns"][1]["ad_groups"] == [f"customers/{CID}/adGroups/334"] and r["campaign"] == r["campaigns"][0]["campaign"], r)
    check(f"R638 {label}: read back the same", store.sent_records(eid, 1) == [r], store.sent_records(eid, 1))
    check(f"R638 {label}: a retried record of the same send returns the first",
          store.record_sent(eid, 1, SENT(campaigns=CAMPS(), campaign_name="x"), by="b") == r)
    bads = [("one campaign", SENT(campaigns=CAMPS()[:1])), ("eleven campaigns", SENT(campaigns=CAMPS(11))),
            ("campaigns as text", SENT(campaigns="x")), ("a campaign that is not a dict", SENT(campaigns=CAMPS()[:2] + ["x"])),
            ("a first campaign that is not the record's", SENT(campaigns=CAMPS()[::-1])),
            ("a campaign twice", SENT(campaigns=CAMPS()[:2] + [dict(CAMPS()[1])])),
            ("budgets that do not add up to the plan", SENT(campaigns=CAMPS()[:2] + [dict(CAMPS()[2], monthly_budget=500)])),
            ("a campaign in another account", SENT(campaigns=CAMPS()[:2] + [dict(CAMPS()[2], campaign="customers/1111111111/campaigns/9")])),
            ("an ad group in another account", SENT(campaigns=CAMPS()[:2] + [dict(CAMPS()[2], ad_groups=["customers/1111111111/adGroups/9"])])),
            ("101 ad groups in a campaign", SENT(campaigns=CAMPS()[:2] + [dict(CAMPS()[2], ad_groups=[f"customers/{CID}/adGroups/{i}" for i in range(101)])])),
            ("a campaign budget of nan", SENT(campaigns=CAMPS()[:2] + [dict(CAMPS()[2], monthly_budget=float("nan"))]))]
    for what, bad in bads:
        check(f"R638 {label}: {what} is refused", raises(lambda b=bad: es.sent_record(eid, 1, b, "x")))
    check(f"R638 {label}: and the store refuses it too, keeping nothing new",
          raises(lambda: store.record_sent(eid, 1, dict(SENT(campaigns=CAMPS()[::-1]), customer_id=CID), by="x"))
          and store.sent_records(eid, 1) == [r])
    check(f"R638 {label}: budgets unknown on a campaign are not added up",
          len(es.sent_record(eid, 1, SENT(campaigns=CAMPS(2)), "x")["campaigns"]) == 2)
    check(f"R638 {label}: a record without campaigns has no campaigns key, as before",
          "campaigns" not in es.sent_record(eid, 1, SENT(), "x"))
    return eid


camps_contract(es.MemoryStore(), "memory")
with tempfile.TemporaryDirectory() as tmp:
    fs38 = es.FolderStore(os.path.join(tmp, "estimates folder"))
    e38 = camps_contract(fs38, "folder")
    d38 = os.path.join(tmp, "estimates folder", e38)
    rec38 = json.load(open(os.path.join(d38, "s1_1234567890.json")))
    rec38["campaigns"][2]["campaign"] = rec38["campaigns"][0]["campaign"]
    open(os.path.join(d38, "s1_1234567890.json"), "w").write(json.dumps(rec38))
    check("R638 folder: a record whose campaigns were damaged is left out", fs38.sent_records(e38, 1) == [])
    rec38["campaigns"][2]["campaign"] = "customers/1234567890/campaigns/113"
    rec38["campaigns"][1]["campaign_name"] = "x" * 300
    open(os.path.join(d38, "s1_1234567890.json"), "w").write(json.dumps(rec38))
    check("R638 folder: a record whose campaigns would not read back the same is left out", fs38.sent_records(e38, 1) == [])
    rec38["campaigns"][1]["campaign_name"] = "C1: plan"
    open(os.path.join(d38, "s1_1234567890.json"), "w").write(json.dumps(rec38))
    check("R638 folder: and put right it reads again", len(fs38.sent_records(e38, 1)) == 1)
db38 = fd.DB(); ds38 = es.DocumentStore(db38.collection("c"))
de38 = camps_contract(ds38, "document")
db38.docs[f"c/{de38}/sent/v000001_1234567890"]["campaigns"] = []
check("R638 document: a record whose campaigns were emptied is left out", ds38.sent_records(de38) == [])

# ---------------------------------------------------------------- round 829: each store's own files and documents
import contextlib, io  # noqa: E402

class OldStore:
    """A host store from before round 829: everything but the comparison methods."""
    def __init__(self):
        self._s = es.MemoryStore()
    def __getattr__(self, name):
        if name in ("record_comparison", "comparisons"):
            raise AttributeError(name)
        return getattr(self._s, name)

class HalfStore(OldStore):
    def record_comparison(self, *a, **k):
        return None

_out = io.StringIO()
with contextlib.redirect_stdout(_out):
    _old = comparison_contract(OldStore(), "old")
check("R829 a store from before round 829 is skipped and says so",
      _old is None and _out.getvalue().startswith("SKIP R829 old: this store is from before round 829"), _out.getvalue())
_out = io.StringIO()
_before = list(fails)
with contextlib.redirect_stdout(_out):
    comparison_contract(HalfStore(), "half")
_half_failed = fails[len(_before):]
del fails[len(_before):]
check("R829 a store with only one of the two methods fails the contract",
      _half_failed == ["R829 half: the store has both record_comparison and comparisons"], _half_failed)

with tempfile.TemporaryDirectory() as tmp:
    fs29 = es.FolderStore(os.path.join(tmp, "estimates folder"))
    e29 = comparison_contract(fs29, "folder files")
    d29 = os.path.join(tmp, "estimates folder", e29)
    names29 = sorted(n for n in os.listdir(d29) if n.startswith("c"))
    check("R829 folder: one file per version, account, campaign and day",
          names29 == ["c1_1234567890_111_20261205.json", "c1_1234567890_111_20261206.json"], names29)
    first29 = open(os.path.join(d29, names29[0])).read()
    open(os.path.join(d29, names29[1]), "w").write("{not json")
    check("R829 folder: a damaged comparison file is left out",
          [x["compared_on"] for x in fs29.comparisons(e29)] == ["2026-12-05"])
    check("R829 folder: and never replaced",
          _said(lambda: fs29.record_comparison(e29, 1, COMPARED(compared_on="2026-12-06"), by="a")) == es.DAMAGED_COMPARISON
          and open(os.path.join(d29, names29[1])).read() == "{not json")
    good29 = json.loads(first29)
    open(os.path.join(d29, "c1_1234567890_111_20261207.json"), "w").write(json.dumps(good29))
    check("R829 folder: a file whose name says another day is left out", len(fs29.comparisons(e29)) == 1)
    outside = os.path.join(tmp, "outside.json")
    open(outside, "w").write(json.dumps(dict(good29, compared_on="2026-12-08")))
    os.symlink(outside, os.path.join(d29, "c1_1234567890_111_20261208.json"))
    check("R829 folder: a linked comparison file is never read",
          len(fs29.comparisons(e29)) == 1
          and _said(lambda: fs29.record_comparison(e29, 1, COMPARED(compared_on="2026-12-08"), by="a")) == es.DAMAGED_COMPARISON
          and json.load(open(outside))["compared_on"] == "2026-12-08")
    check("R829 folder: the first comparison file is untouched", open(os.path.join(d29, names29[0])).read() == first29)
    check("R829 folder: no temporary file is left", not any(n.startswith(".tmp-") for n in os.listdir(d29)))

db29 = fd.DB(); ds29 = es.DocumentStore(db29.collection("c"))
de29 = comparison_contract(ds29, "document docs")
paths29 = sorted(p_.rsplit("/", 1)[1] for p_ in db29.docs if f"c/{de29}/comparisons/" in p_)
check("R829 document: one document per version, account, campaign and day in the comparisons collection",
      paths29 == ["v000001_1234567890_111_20261205", "v000001_1234567890_111_20261206"], paths29)
db29.docs[f"c/{de29}/comparisons/v000001_1234567890_111_20261206"]["tier"] = float("nan")
check("R829 document: a damaged comparison document is left out", [x["compared_on"] for x in ds29.comparisons(de29)] == ["2026-12-05"])
check("R829 document: and never replaced",
      _said(lambda: ds29.record_comparison(de29, 1, COMPARED(compared_on="2026-12-06"), by="a")) == es.DAMAGED_COMPARISON)
db29.docs[f"c/{de29}/comparisons/v000001_1234567890_111_20261207"] = dict(
    db29.docs[f"c/{de29}/comparisons/v000001_1234567890_111_20261205"])
check("R829 document: a document whose id says another day is left out", len(ds29.comparisons(de29)) == 1)
class Small(es.DocumentStore):
    MAX_DOCUMENT_BYTES = 500
dbs = fd.DB(); ss = Small(dbs.collection("c"))
es29 = ss.save({"estimate": {}}, by="a")["id"]; ss.approve(es29, 1, by="a"); ss.record_sent(es29, 1, SENT(), by="a")
before29 = dict(dbs.docs)
check("R829 document: a comparison over the document limit is refused before any write",
      "too large" in _said(lambda: ss.record_comparison(es29, 1, COMPARED(), by="a")) and dbs.docs == before29)
check("R829 document: the largest comparison allowed fits under the 900 KB limit and Firestore's 1 MiB",
      len(json.dumps(es.comparison_record(es29, 1, COMPARED(category_name="x" * 9999, category_ids=list(range(1, 21)),
          rows=[{"metric": "m" * 99, "forecast": 1e12 - 0.5, "low": 1e12 - 0.5, "high": 1e12 - 0.5, "actual": 1e12 - 0.5,
                 "verdict": "within"}] * es.COMPARE_ROWS_MAX), "x" * 300)).encode()) < es.DocumentStore.MAX_DOCUMENT_BYTES)
for op in ("stream", "create", "get"):
    dbx = fd.DB(); dsx = es.DocumentStore(dbx.collection("c"))
    ex = dsx.save(PKG, by="a")["id"]; dsx.approve(ex, 1, by="a"); dsx.record_sent(ex, 1, SENT(), by="a")
    if op == "get":
        dsx.record_comparison(ex, 1, COMPARED(), by="a")
        dbx.fail = lambda o, path: o == "get" and "/comparisons/" in path
    else:
        dbx.fail = lambda o, path, op=op: o == op and "/comparisons" in path
    fn = (lambda: dsx.comparisons(ex)) if op == "stream" else (lambda: dsx.record_comparison(ex, 1, COMPARED(), by="a"))
    check(f"R829 document: a failed comparison {op} is a plain error", raises(fn))
dbx = fd.DB(); dsx = es.DocumentStore(dbx.collection("c"))
ex = dsx.save(PKG, by="a")["id"]; dsx.approve(ex, 1, by="a"); dsx.record_sent(ex, 1, SENT(), by="a")
dbx.fail = lambda o, path: o == "get" and "/sent/" in path
check("R829 document: a failed read of the sent record is a plain error and keeps nothing",
      raises(lambda: dsx.record_comparison(ex, 1, COMPARED(), by="a")) and not any("/comparisons/" in p_ for p_ in dbx.docs))
dbx.fail = None
dbx.calls.clear(); dsx.record_comparison(ex, 1, COMPARED(), by="a")
check("R829 document: keeping a comparison writes one document and reads only the sent record",
      [c[0] for c in dbx.calls if c[0] in ("get", "stream")] == ["get"] and sum(1 for p_ in dbx.docs if "/comparisons/" in p_) == 1,
      dbx.calls)

# A campaign of a one campaign per category send (round 638) is compared on its own (round 640).
for label, mk in (("memory", es.MemoryStore), ("document", lambda: es.DocumentStore(fd.DB().collection("c")))):
    st = mk(); ec = st.save(PKG, by="a")["id"]; st.approve(ec, 1, by="a")
    st.record_sent(ec, 1, SENT(campaigns=CAMPS()), by="a")
    second = f"customers/{CID}/campaigns/112"
    rc = st.record_comparison(ec, 1, COMPARED(campaign=second, share=0.3001, tier=1500.5), by="a")
    check(f"R829 {label}: a campaign of a one campaign per category send keeps its own comparison and share",
          rc["campaign"] == second and rc["share"] == 0.3001 and st.comparisons(ec, 1) == [rc], rc)
    check(f"R829 {label}: a campaign that send did not make is refused",
          _said(lambda: st.record_comparison(ec, 1, COMPARED(campaign=f"customers/{CID}/campaigns/119"), by="a")) == es.NO_SEND_TO_COMPARE)

src29 = open(os.path.join(ROOT, "estimates.py"), encoding="utf-8").read()
check("R829 still no em dash, no network import, nothing removed (but delete_pending)", chr(0x2014) not in src29
      and "urllib" not in src29 and "socket" not in src29 and outside_delete(src29).count("unlink(") == 1
      and src29.count("def record_comparison(") == 3 and src29.count("def comparisons(") == 3)

# ---------------------------------------------------------------- round 837: the whole requested history (review C829-1)
def _day837(i):
    return (datetime.date(2026, 12, 1) + datetime.timedelta(days=i)).isoformat()


def history_contract(store, label, n1=500):
    """Round 837: n1 comparisons of version 1 and one of version 2; each request reads all of its own."""
    eid = store.save(PKG, by="a")["id"]
    store.save(PKG, by="a", estimate_id=eid)
    for v in (1, 2):
        store.approve(eid, v, by="a")
        store.record_sent(eid, v, SENT(), by="a")
    for i in range(n1):
        store.record_comparison(eid, 1, COMPARED(compared_on=_day837(i)), by="a")
    newest = store.record_comparison(eid, 2, COMPARED(compared_on=_day837(n1)), by="a")
    v2 = store.comparisons(eid, 2)
    check(f"R837 {label}: {n1} of version 1 do not hide the one of version 2", v2 == [newest], v2)
    every = store.comparisons(eid)
    check(f"R837 {label}: the whole history is {n1 + 1}, oldest first, version 2 last",
          len(every) == n1 + 1 and every[-1] == newest
          and [x["compared_on"] for x in every] == [_day837(i) for i in range(n1 + 1)], len(every))
    v1 = store.comparisons(eid, 1)
    check(f"R837 {label}: version 1 is its own {n1}", len(v1) == n1 and all(x["version"] == 1 for x in v1), len(v1))
    return eid


def ceiling_contract(store, label, eid):
    """Round 837: more than COMPARISONS_MAX for one request is refused, never read in part."""
    keep = es.COMPARISONS_MAX
    try:
        es.COMPARISONS_MAX = 1
        check(f"R837 {label}: a request at the ceiling is read", len(store.comparisons(eid, 2)) == 1)
        check(f"R837 {label}: a request over the ceiling is refused, not cut",
              _said(lambda: store.comparisons(eid)) == es.TOO_MANY_COMPARISONS
              and _said(lambda: store.comparisons(eid, 1)) == es.TOO_MANY_COMPARISONS)
        es.COMPARISONS_MAX = 501
        check(f"R837 {label}: exactly the ceiling is read whole", len(store.comparisons(eid)) == 501)
        es.COMPARISONS_MAX = 500
        check(f"R837 {label}: one over the ceiling is refused", _said(lambda: store.comparisons(eid)) == es.TOO_MANY_COMPARISONS)
    finally:
        es.COMPARISONS_MAX = keep


def newest_contract(store, label, eid):
    """Round 837 (review note R837-1): newest=n reads at most n, the latest days, oldest first."""
    every = store.comparisons(eid)
    got = store.comparisons(eid, newest=3)
    check(f"R837 {label}: newest=3 is the 3 latest days, oldest first", got == every[-3:], [x["compared_on"] for x in got])
    check(f"R837 {label}: newest above what is kept is all of it", store.comparisons(eid, newest=10_000) == every)
    keep = es.COMPARISONS_MAX
    try:
        es.COMPARISONS_MAX = 5
        check(f"R837 {label}: newest is not refused by the ceiling", len(store.comparisons(eid, newest=5)) == 5)
    finally:
        es.COMPARISONS_MAX = keep
    check(f"R837 {label}: newest with a version is refused",
          _said(lambda: store.comparisons(eid, 1, newest=3)) == es.NEWEST_WITH_VERSION)
    check(f"R837 {label}: a bad newest is refused", all(raises(lambda n=n: store.comparisons(eid, newest=n))
                                                       for n in (0, -1, True, 1.5, "3", es.COMPARISONS_MAX + 1)))


check("R837 the ceiling is documented and sane", es.COMPARISONS_MAX == 10_000 and es.COMPARISONS_PAGE == es.LIST_LIMIT_MAX == 500
      and "10,000" in es.TOO_MANY_COMPARISONS and "COMPARISONS_MAX" in es.__doc__ and chr(0x2014) not in es.TOO_MANY_COMPARISONS)

ms37 = es.MemoryStore()
_e37 = history_contract(ms37, "memory"); ceiling_contract(ms37, "memory", _e37); newest_contract(ms37, "memory", _e37)
with tempfile.TemporaryDirectory() as tmp:
    fs37 = es.FolderStore(os.path.join(tmp, "f"))
    _e37 = history_contract(fs37, "folder"); ceiling_contract(fs37, "folder", _e37); newest_contract(fs37, "folder", _e37)
    _read37 = []
    _orig37 = fs37._sent_in
    fs37._sent_in = lambda d, n: (_read37.append(n), _orig37(d, n))[1]
    fs37.comparisons(_e37, newest=4)
    check("R837 folder: newest reads only the files of the latest days",
          len(_read37) == 4 and all(n.endswith(_day837(i).replace("-", "") + ".json") for n, i in zip(sorted(_read37), range(497, 501))),
          sorted(_read37))

db37 = fd.DB(); ds37 = es.DocumentStore(db37.collection("c"))
de37 = history_contract(ds37, "document")
ceiling_contract(ds37, "document", de37)
newest_contract(ds37, "document", de37)
db37.queries.clear(); ds37.comparisons(de37, newest=7)
q37 = [q for q in db37.queries if "/comparisons" in q["path"]]
check("R837 document: newest is one query, the latest day first, no filter (no composite index)",
      [(q["where"], q["order"], q["limit"], q["returned"]) for q in q37] == [((), ("compared_on", "DESCENDING"), 7, 7)], q37)
db37.queries.clear(); ds37.comparisons(de37, 2)
q37 = [q for q in db37.queries if "/comparisons" in q["path"]]
check("R837 document: a version is asked for before any limit, one short page",
      len(q37) == 1 and q37[0]["where"] == (("version", 2),) and q37[0]["order"] == ("__name__", "ASCENDING")
      and q37[0]["limit"] == 500 and q37[0]["after"] is None, q37)
db37.queries.clear(); ds37.comparisons(de37)
q37 = [q for q in db37.queries if "/comparisons" in q["path"]]
check("R837 document: the whole history is read in pages of 500, each after the last",
      [(q["where"], q["limit"]) for q in q37] == [((), 500), ((), 500)]
      and q37[0]["after"] is None and q37[1]["after"] == "v000001_1234567890_111_" + _day837(499).replace("-", ""), q37)
db37.queries.clear(); ds37.comparisons(de37, 1)
q37 = [q for q in db37.queries if "/comparisons" in q["path"]]
check("R837 document: exactly a page ends with one empty read",
      [(q["where"], q["limit"]) for q in q37] == [((("version", 1),), 500), ((("version", 1),), 500)], q37)
_keep37 = es.COMPARISONS_MAX
try:
    es.COMPARISONS_MAX = 700
    db37.queries.clear(); _said(lambda: ds37.comparisons(de37))
    q37 = [q for q in db37.queries if "/comparisons" in q["path"]]
    check("R837 document: near the ceiling a page asks only for one more than the ceiling", [q["limit"] for q in q37] == [500, 201], q37)
    es.COMPARISONS_MAX = 300
    db37.queries.clear(); said37 = _said(lambda: ds37.comparisons(de37))
    q37 = [q for q in db37.queries if "/comparisons" in q["path"]]
    check("R837 document: over the ceiling stops after one more than the ceiling",
          said37 == es.TOO_MANY_COMPARISONS and [q["limit"] for q in q37] == [301], q37)
finally:
    es.COMPARISONS_MAX = _keep37
db37.docs[f"c/{de37}/comparisons/v000002_1234567890_111_20270101"] = dict(
    db37.docs[f"c/{de37}/comparisons/v000001_1234567890_111_20261201"], compared_on="2027-01-01")
check("R837 document: a document whose stored version is not its id's is still left out",
      len(ds37.comparisons(de37, 2)) == 1 and len(ds37.comparisons(de37)) == 501)
dbx = fd.DB(); dsx = es.DocumentStore(dbx.collection("c"))
ex = history_contract(dsx, "document second page", n1=3)
_calls = {"n": 0}
def _second_page_fails(o, path):
    if o == "stream" and "/comparisons" in path:
        _calls["n"] += 1
        return _calls["n"] == 2
    return False
_keep_page = es.COMPARISONS_PAGE
try:
    es.COMPARISONS_PAGE = 2
    check("R837 document: small pages still read the whole history", len(dsx.comparisons(dex := ex)) == 4)
    dbx.fail = _second_page_fails
    check("R837 document: a failed later page is a plain error, never part of the history",
          _said(lambda: dsx.comparisons(dex)) == "the comparisons could not be read")
finally:
    es.COMPARISONS_PAGE = _keep_page
    dbx.fail = None

# Round 838 (decision Nov 15 D1): a saved estimate belongs to a client, kept as {"id": slug} only.
import fake_documents as _fd838  # noqa: E402
def client_contract(store, label):
    p = copy.deepcopy(PKG)
    p["estimate"]["client"] = {"id": "acme-motors", "name": "Acme Motors", "extra": {"x": 1}}
    rec = store.save(p, by="rep@example.com")
    check(f"R838 {label}: only the client id is kept", store.get(rec["id"])["package"]["estimate"]["client"] == {"id": "acme-motors"},
          store.get(rec["id"])["package"]["estimate"].get("client"))
    check(f"R838 {label}: the returned record keeps only the id", rec["package"]["estimate"]["client"] == {"id": "acme-motors"})
    check(f"R838 {label}: the summary has the client id", rec["summary"]["client"] == "acme-motors")
    row = next(r for r in store.list() if r["id"] == rec["id"])
    check(f"R838 {label}: the list row has the client id", row.get("client") == "acme-motors", row)
    check(f"R838 {label}: the version row has the client id",
          store.versions(rec["id"])[-1].get("client") == "acme-motors", store.versions(rec["id"])[-1])
    plain = store.save(copy.deepcopy(PKG), by="rep@example.com")
    check(f"R838 {label}: no client is allowed and lists as blank", plain["summary"]["client"] == ""
          and "client" not in store.get(plain["id"])["package"]["estimate"])
    p2 = copy.deepcopy(PKG); p2["estimate"]["client"] = None
    check(f"R838 {label}: a client of None is dropped", "client" not in store.save(p2, by="x")["package"]["estimate"])
    for bad in ({"id": "Acme Motors"}, {"id": "../x"}, {"id": "a" * 65}, {"id": ""}, {"id": 7}, "acme-motors",
                {"name": "Acme"}, ["acme"], {"id": "-acme"}, {"id": "acme<b>"}):
        p3 = copy.deepcopy(PKG); p3["estimate"]["client"] = bad
        try:
            store.save(p3, by="x"); said = None
        except es.EstimateError as exc:
            said = str(exc)
        check(f"R838 {label}: client {str(bad)[:24]!r} is refused plainly", said == "the estimate's client is not a client id", said)
    check(f"R838 {label}: a refused client saved nothing new", len([r for r in store.list() if r["id"] not in (rec["id"], plain["id"])]) == 1)

client_contract(es.MemoryStore(), "memory")
with tempfile.TemporaryDirectory() as _tmp838:
    client_contract(es.FolderStore(_tmp838), "folder")
_db838 = _fd838.DB()
client_contract(es.DocumentStore(_db838.collection("c")), "document")
check("R838 summary of an old package without a client says blank", es.summary({"estimate": {}})["client"] == "")
check("R838 summary never shows a bad id", es.summary({"estimate": {"client": {"id": "BAD ID"}}})["client"] == "")

print("\nALL GREEN" if not fails else f"\n{len(fails)} FAILED: {', '.join(fails)}")
sys.exit(1 if fails else 0)
