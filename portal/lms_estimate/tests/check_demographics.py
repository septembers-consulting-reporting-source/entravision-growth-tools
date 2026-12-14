"""Round 648: Census ACS figures for an area (demographics.py). No network: a
fake opener answers like the Census data API."""
import io, json, os, sys, urllib.error, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import demographics as D  # noqa: E402

fails = []


def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got!r})"))
    if not ok:
        fails.append(name)


def err(fn):
    try:
        fn()
    except D.CensusError as exc:
        return exc.code, str(exc)
    return None, None


def row(pop, hh, med, brackets):
    return {"pop": pop, "hh": hh, "med": med, "b": brackets}


# 16 brackets each; the published median is what Census would print.
DATA = {
    "90012": row(36000, 14000, 52000, [2000, 900, 800, 700, 700, 650, 600, 550, 500, 1000, 1300, 1500, 1000, 700, 600, 500]),
    "90013": row(12000, 7000, 31000, [1800, 600, 500, 400, 400, 350, 300, 300, 250, 450, 500, 500, 300, 150, 120, 80]),
    "90014": row(9000, 5000, -666666666, [0] * 16),
    "90015": row(-666666666, 4000, 41000, [500, 300, 300, 250, 250, 250, 200, 200, 200, 350, 400, 400, 200, 100, 60, 40]),
    "90210": row(21000, 8000, 250001, [100, 50, 50, 50, 50, 50, 50, 50, 50, 100, 150, 300, 400, 400, 800, 5300]),
}


class Resp:
    def __init__(self, status, body):
        self.status, self._b = status, body

    def read(self, n=-1):
        return self._b if n < 0 else self._b[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    """Answers like api.census.gov; records each URL; `fail` maps a year to an HTTP code."""
    def __init__(self, fail=None, raise_=None, body=None):
        self.urls, self.fail, self.raise_, self.body = [], fail or {}, raise_, body

    def open(self, req, timeout=None):
        url = req.full_url
        self.urls.append(url)
        if self.raise_:
            raise self.raise_
        year = url.split("/data/", 1)[1].split("/", 1)[0]
        if year in self.fail:
            raise urllib.error.HTTPError(url, self.fail[year], "x", {}, io.BytesIO(b""))
        if self.body is not None:
            return Resp(200, self.body)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        names = q["get"][0].split(",")
        zips = q["for"][0].split(":", 1)[1].split(",")
        rows = [names + [D.GEO]]
        for z in zips:
            if z in DATA:
                d = DATA[z]
                vals = {D.POP: d["pop"], D.HH: d["hh"], D.MEDIAN: d["med"]}
                vals.update(dict(zip(D.BRACKET_VARS, d["b"])))
                rows.append([str(vals[n]) for n in names] + [z])
        if len(rows) == 1:
            return Resp(204, b"")
        return Resp(200, json.dumps(rows).encode())


D.time.sleep = lambda s: None   # no real waits in the retries

# One ZIP: the published median, as Census prints it.
D.clear_cache()
op = Opener()
s = D.summarize(["90012"], opener=op)
check("one ZIP: population and households as published", (s["population"], s["households"]) == (36000, 14000), s)
check("one ZIP: the published median (B19013)", s["median_income"] == 52000 and "published" in s["median_method"], s)
check("one ZIP: the year, the dataset and the source line",
      s["year"] == "2024" and s["dataset"] == "ACS 5-year" and "5-year estimates 2020 to 2024" in s["source"], s["source"])
check("the request asks every figure for the ZCTAs, on the fixed https address",
      op.urls[0].startswith("https://api.census.gov/data/2024/acs/acs5?") and "B19001_017E" in urllib.parse.unquote(op.urls[0])
      and "zip code tabulation area:90012" in urllib.parse.unquote_plus(op.urls[0]), op.urls[0])

# Several ZIPs: sums and the interpolated median.
D.clear_cache()
s = D.summarize(["90012", "90013"], opener=Opener())
check("several ZIPs: population and households are summed", (s["population"], s["households"]) == (48000, 21000), s)
counts = [a + b for a, b in zip(DATA["90012"]["b"], DATA["90013"]["b"])]
want, _ = D.median_from_brackets(counts)
check("several ZIPs: the median is read from the summed brackets, never averaged", s["median_income"] == want
      and "interpolation" in s["median_method"] and want not in (52000, 31000, (52000 + 31000) // 2), (s["median_income"], want))
check("interpolation: a hand worked case",
      D.median_from_brackets([10, 10, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]) == (10000, False)
      and D.median_from_brackets([0] * 11 + [4, 0, 0, 0, 0]) == (87500, False)
      and D.median_from_brackets([0] * 15 + [3]) == (200000, True)
      and D.median_from_brackets([0] * 16) == (None, False))
check("interpolation: rounded to the hundred", D.median_from_brackets([1, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])[0] % 100 == 0)

# Missing and unpublished figures.
D.clear_cache()
s = D.summarize(["90012", "00601", "99999"], opener=Opener())
check("a ZIP Census has no ZCTA for is listed and said, never guessed",
      s["zips_missing"] == ["00601", "99999"] and s["zips_found"] == 1 and "2 ZIP codes have no Census figures" in " ".join(s["notices"]), s)
D.clear_cache()
s = D.summarize(["90012", "90015"], opener=Opener())
check("a figure Census does not publish is left out of the sum and said",
      s["population"] == 36000 and s["households"] == 18000 and "does not publish some figures for 1 ZIP code" in " ".join(s["notices"]), s)
D.clear_cache()
s = D.summarize(["90014"], opener=Opener())
check("one ZIP with no published median and no bracket counts: no median, said plainly",
      s["median_income"] is None and "no median income" in " ".join(s["notices"]), s)
D.clear_cache()
s = D.summarize(["90210"], opener=Opener())
check("the published top code reads $250,000 or more", s["median_income"] == 250000 and s["median_top"] is True
      and ("Median household income", "$250,000 or more") in D.figures(s), D.figures(s))
D.clear_cache()
s = D.summarize(["99998"], opener=Opener())
check("no ZIP found: no figures at all, not zeros", s["population"] is None and s["households"] is None
      and s["median_income"] is None and D.figures(s) == [], s)

# Speed: batches and the cache.
D.clear_cache()
op = Opener()
many = [f"{90000 + i:05d}" for i in range(450)] + ["90012"]
D.summarize(many, opener=op)
check("ZCTAs go 200 to a request", len(op.urls) == 3, len(op.urls))
op2 = Opener()
s = D.summarize(["90012", "90013"], opener=op2)
check("a ZCTA already read is never fetched again", op2.urls == [], op2.urls)
D.clear_cache()
op3 = Opener()
D.summarize(["90012"], opener=op3)
D.summarize(["90012", "90013"], opener=op3)
check("only the ZCTAs not read yet are asked", len(op3.urls) == 2 and "90012" not in urllib.parse.unquote(op3.urls[1]), op3.urls)

# The year: fallback once, then refuse.
D.clear_cache()
op = Opener(fail={"2024": 404})
s = D.summarize(["90012"], opener=op)
check("a year not published yet uses the year before once, and says so",
      s["year"] == "2023" and "not published yet" in s["notices"][0] and "2019 to 2023" in s["source"], s)
D.clear_cache()
check("two years not published is an error, never figures",
      err(lambda: D.summarize(["90012"], opener=Opener(fail={"2024": 404, "2023": 404})))[0] == "unavailable")
check("a year that is not a year is refused", err(lambda: D.summarize(["90012"], year="20x4", opener=Opener()))[0] == "invalid_input")

# Failures: retried once, never cached, never partial.
D.clear_cache()
op = Opener(fail={"2024": 503})
check("a server error is retried once, then unavailable", err(lambda: D.summarize(["90012"], opener=op))[0] == "unavailable"
      and len(op.urls) == 2, op.urls)
check("a failed request is never cached", D.summarize(["90012"], opener=Opener())["population"] == 36000)
D.clear_cache()
check("no answer is unavailable", err(lambda: D.summarize(["90012"], opener=Opener(raise_=OSError("down"))))[0] == "unavailable")
for body, what in ((b"<html>", "not JSON"), (b'{"a": 1}', "not a table"), (b'[["NAME"], ["x"]]', "columns missing")):
    D.clear_cache()
    check(f"a reply that is {what} is unavailable", err(lambda: D.summarize(["90012"], opener=Opener(body=body)))[0] == "unavailable")
D.clear_cache()
check("a 400 is not retried", (lambda op: (err(lambda: D.summarize(["90012"], opener=op))[0], len(op.urls)))(Opener(fail={"2024": 400}))
      == ("unavailable", 1))

# Inputs.
check("not a list is refused", err(lambda: D.summarize("90012", opener=Opener()))[0] == "invalid_input")
check("a ZIP that is not 5 digits is refused by name", err(lambda: D.summarize(["9001", "90012"], opener=Opener()))[1]
      == "These are not 5 digit ZIP codes: 9001.")
check("no ZIP codes is refused", err(lambda: D.summarize([], opener=Opener()))[0] == "invalid_input")
check("over the ZIP limit is refused", err(lambda: D.summarize([f"{i:05d}" for i in range(D.MAX_ZIPS + 1)], opener=Opener()))[0]
      == "invalid_input")
D.clear_cache()
s = D.summarize(["90012", "90012"], opener=Opener())
check("a ZIP twice is counted once", s["population"] == 36000 and s["zips_asked"] == 1, s)

# The key: sent only as a query value to the fixed host, never in an error.
D.clear_cache()
op = Opener()
D.summarize(["90012"], key="k-123", opener=op)
check("a key goes only to the Census host", "key=k-123" in op.urls[0] and op.urls[0].startswith("https://api.census.gov/"))
D.clear_cache()
code, msg = err(lambda: D.summarize(["90012"], key="k-123", opener=Opener(fail={"2024": 500})))
check("an error never carries the key or the address", "k-123" not in msg and "census.gov" not in msg, msg)

# Review fixes.
D.clear_cache()
try:
    D.summarize(["90012"], key="k-123", opener=Opener(fail={"2024": 500}))
    _ctx = "no error"
except D.CensusError as exc:
    _ctx = exc.__context__
check("R648-2 the error carries no chained exception (whose address holds the key)", _ctx is None, _ctx)


class SlowClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 30.0
        return self.t


D.clear_cache()
_real = D.time.monotonic
D.time.monotonic = SlowClock()
try:
    code, _m = err(lambda: D.summarize(["90012"], opener=Opener(fail={"2024": 404})))
finally:
    D.time.monotonic = _real
check("R648-3 one time budget covers the year fallback too", code == "unavailable" and "too long" in _m, (code, _m))


class TimeoutSeen(Opener):
    def open(self, req, timeout=None):
        self.timeouts = getattr(self, "timeouts", []) + [timeout]
        return super().open(req, timeout)


D.clear_cache()
_to = TimeoutSeen()
D.summarize(["90012"], opener=_to)
check("R648-3 no request waits longer than the time left", all(0 < t <= D.TIMEOUT for t in _to.timeouts), _to.timeouts)
DATA["90016"] = row(5000, 2000, 60000, [100] * 15 + [-666666666])
D.clear_cache()
s = D.summarize(["90012", "90016"], opener=Opener())
check("R648-4 a bracket Census does not publish is said", "does not publish some figures for 1 ZIP code" in " ".join(s["notices"]), s["notices"])
check("R648-5 an item that is not text is named without turning it into text",
      err(lambda: D.summarize([["x"] * 100000], opener=Opener()))[1] == "These are not 5 digit ZIP codes: (not text).")

# figures(): plain words for the screen and print.
check("figures: plain words with thousands separators",
      D.figures({"zips_found": 2, "population": 48000, "households": 21000, "median_income": 45300, "median_top": False})
      == [("Population", "48,000"), ("Households", "21,000"), ("Median household income", "$45,300")])
check("figures: nothing for an odd summary", D.figures(None) == [] and D.figures({"zips_found": 0}) == [])

# Round 649: the ZIP codes an estimate's area gives.
check("area_zips: a ZIP radius area gives its ZIP codes once",
      D.area_zips({"zip_radius": {"zips": [{"zip": "90012"}, {"zip": "90013"}, {"zip": "90012"}, {"zip": "9001"}, "x"]}})
      == (["90012", "90013"], 0, 0))
check("area_zips: an area of lines gives its ZIP and radius lines' ZIP codes and counts place lines",
      D.area_zips({"area": {"lines": [{"kind": "place"}, {"kind": "zips", "zips": ["90012"]},
                                      {"kind": "radius", "zips": ["90013", "90012"]}, {"kind": "zips"}, "x"]}}) == (["90012", "90013"], 1, 1))
check("area_zips: a city radius or an odd block gives none",
      all(D.area_zips(g) == ([], 0, 0) for g in (None, {}, {"cities": [1]}, {"area": {"lines": "x"}})))
# Round 684: peek, summarize's answer from the cache alone, never a request.
_real_request = D._request
_asked = []


def _no_request(*a, **k):
    _asked.append(a)
    raise AssertionError("peek made a request")


D.clear_cache()
D._request = _no_request
check("peek: nothing cached is None, with no request", D.peek(["90012", "90013"]) is None and _asked == [], _asked)
D._request = _real_request
full = D.summarize(["90012", "90013", "99999"], opener=Opener())
D._request = _no_request
check("peek: every row cached gives summarize's answer exactly",
      D.peek(["90012", "90013", "99999"]) == full and _asked == [], (D.peek(["90012", "90013", "99999"]), _asked))
check("peek: a ZIP Census has no row for counts as cached (it is known to be missing)",
      D.peek(["99999", "90012"]) is not None and D.peek(["99999", "90012"])["zips_missing"] == ["99999"])
check("peek: one ZIP not cached yet is None", D.peek(["90012", "90015"]) is None)
check("peek: another year is not the cached one", D.peek(["90012"], year="2023") is None)
check("peek: the key and opener are taken and never used",
      D.peek(["90012"], key="k", opener=Opener(raise_=OSError("x"))) == D.peek(["90012"]) and _asked == [])
check("peek: bad input raises the same error as summarize", err(lambda: D.peek(["9001x"]))
      == err(lambda: D.summarize(["9001x"], opener=Opener())) and err(lambda: D.peek([]))[0] == "invalid_input"
      and err(lambda: D.peek("90012"))[0] == "invalid_input" and err(lambda: D.peek(["90012"], year="x"))[0] == "invalid_input")
D._request = _real_request
D.clear_cache()
fb = D.summarize(["90012"], opener=Opener(fail={D.ACS_YEAR: 404}))
D._request = _no_request
check("peek: a year that was not published follows the same fallback, with its notice",
      D.peek(["90012"]) == fb and fb["year"] == str(int(D.ACS_YEAR) - 1) and "not published yet" in fb["notices"][0], D.peek(["90012"]))
D._request = _real_request
later = D.summarize(["90012", "90013"], opener=Opener())   # review R684-2: the year is published later
D._request = _no_request
check("peek: a year published later is read from then on", D.ACS_YEAR not in D._UNPUBLISHED
      and D.peek(["90012"]) is not None and D.peek(["90012"])["year"] == D.ACS_YEAR
      and D.peek(["90013"]) is not None and D.peek(["90013"])["year"] == D.ACS_YEAR
      and D.peek(["90012", "90013"]) == later and _asked == [], (D._UNPUBLISHED, D.peek(["90012"])))
D.clear_cache()
D._request = _real_request
D.summarize(["90012"], opener=Opener(fail={D.ACS_YEAR: 404}))
D._CACHE[(D.ACS_YEAR, "90013")] = None
D._request = _no_request
check("peek: the asked year is used when all its rows are cached, even after a 404",
      D.peek(["90013"]) is not None and D.peek(["90013"])["year"] == D.ACS_YEAR and _asked == [], D.peek(["90013"]))
D.clear_cache()
check("peek: clear_cache forgets the fallback too", D.peek(["90012"]) is None and D._UNPUBLISHED == set())
D._request = _real_request
check("peek: the answer handed out cannot change the cache",
      (lambda a: (a["zips_missing"].append("x"), D.peek(["90012"])))(D.summarize(["90012"], opener=Opener()))[1]["zips_missing"] == [])
D.clear_cache()

src = open(os.path.join(ROOT, "demographics.py"), encoding="utf-8").read()
check("demographics.py: no em dash, no third party import", chr(0x2014) not in src and "import requests" not in src)
try:
    D._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example/")
    _redir = False
except urllib.error.URLError:
    _redir = True
check("a redirect is refused, so the key never leaves the Census host", _redir)


# Round 701 (the owner's decision Nov 6 2026, question 22): each place line's own figures
class PlaceOpener:
    """Answers like api.census.gov for state, county and place tables; `fail` maps a year to a code."""
    def __init__(self, fail=None, raise_=None):
        self.urls, self.fail, self.raise_ = [], fail or {}, raise_

    def open(self, req, timeout=None):
        url = req.full_url
        self.urls.append(url)
        if self.raise_:
            raise self.raise_
        year = url.split("/data/", 1)[1].split("/", 1)[0]
        if year in self.fail:
            raise urllib.error.HTTPError(url, self.fail[year], "x", {}, io.BytesIO(b""))
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        names = q["get"][0].split(",")
        kind = q["for"][0].split(":", 1)[0]
        tables = {"state": [("Texas", 30000000, 10000000, 76000)],
                  "county": [("Travis County, Texas", 1300000, 548000, 97000), ("Harris County, Texas", 4800000, 1700000, 70000)],
                  "place": [("Austin city, Texas", 974000, 425000, 91000), ("Lakeway city, Texas", 19000, 7000, 260000),
                            ("Twin town, Texas", 10, 5, 1), ("Twin village, Texas", 20, 6, 2), ("Wells Branch CDP, Texas", 14000, 6000, -666666666)]}
        rows = [names + [kind]]
        for name, pop, hh, med in tables[kind]:
            vals = {D.POP: pop, D.HH: hh, D.MEDIAN: med}
            rows.append([name if n == "NAME" else str(vals.get(n, 1)) for n in names] + ["48"])
        return Resp(200, json.dumps(rows).encode())


def prow(i, name, typ, state="Texas"):
    return {"criteria_id": str(i), "name": name, "canonical_name": name, "type": typ, "state": state}


D.clear_cache()
_pr = [prow(1, "Texas", "State"), prow(2, "Travis County", "County"), prow(3, "Austin", "City"), prow(4, "Twin", "City"),
       prow(5, "Nowhere", "City"), prow(6, "Texas's 10th Congressional District 2026 redistricting", "Congressional District"),
       prow(7, "Lakeway", "City"), prow(8, "Wells Branch", "City"), prow(3, "Austin", "City")]
check("R701 place_peek is None before anything is read, with no request", D.place_peek(_pr) is None)
_po = PlaceOpener()
_pa = D.place_figures(_pr, opener=_po)
_pl = {x["id"]: x for x in _pa["lines"]}
check("R701 one row per place line, in order, each once", [x["id"] for x in _pa["lines"]] == ["1", "2", "3", "4", "5", "6", "7", "8"])
check("R701 one request per state and kind (state, county, place), never per place", len(_po.urls) == 3, _po.urls)
check("R701 a state's own figures", _pl["1"]["items"] == [["Population", "30,000,000"], ["Households", "10,000,000"],
                                                         ["Median household income", "$76,000"]], _pl["1"])
check("R701 a county matched by its exact Census name", _pl["2"]["items"][0] == ["Population", "1,300,000"])
check("R701 a city matched by its name and kind", _pl["3"]["items"][0] == ["Population", "974,000"] and _pl["3"]["label"] == "Austin, Texas (city)")
check("R701 two Census places by one name give no figures, never a guess", _pl["4"]["items"] == [] and "more than one" in _pl["4"]["note"])
check("R701 a name the Census does not have gives no figures", _pl["5"]["items"] == [] and "no place by this name" in _pl["5"]["note"])
check("R701 a congressional district has no figures and says so", _pl["6"]["items"] == [] and "no figures" in _pl["6"]["note"])
check("R701 the published median is topped at $250,000 or more", _pl["7"]["items"][2] == ["Median household income", "$250,000 or more"])
check("R701 a census designated place when no incorporated place matches; an unpublished median is left out",
      [x[0] for x in _pl["8"]["items"]] == ["Population", "Households"])
check("R701 the place source names the release", "2020 to 2024" in _pa["source"] and "by state, county and place" in _pa["source"])
_po2 = PlaceOpener()
check("R701 a repeat area costs nothing and peek gives the same answer",
      D.place_figures(_pr, opener=_po2) == _pa and _po2.urls == [] and D.place_peek(_pr, opener=_no_request) == _pa)
check("R701 place figures are never added to a ZIP summary", "population" not in _pa)
check("R701 a district only area needs no request", D.place_figures([_pr[5]], opener=_no_request)["lines"][0]["items"] == [])
D.clear_cache()
_pf = D.place_figures(_pr[:3], opener=PlaceOpener(fail={"2024": 404}))
check("R701 a year not published falls back once and says so", _pf["year"] == "2023" and "not published yet" in _pf["notices"][0])
check("R701 peek follows the same fallback", D.place_peek(_pr[:3]) == _pf)
D.clear_cache()
check("R701 the Census not answering raises unavailable, and nothing is cached",
      err(lambda: D.place_figures(_pr[:3], opener=PlaceOpener(raise_=OSError("x"))))[0] == "unavailable" and D.place_peek(_pr[:3]) is None)
check("R701 an error never carries the key",
      "SECRET" not in str(err(lambda: D.place_figures(_pr[:2], key="SECRET", opener=PlaceOpener(fail={"2024": 500, "2023": 500})))))
check("R701 bad place lines are refused before any request",
      all(err(lambda b=b: D.place_figures(b, opener=_no_request))[0] == "invalid_input" for b in
          ("x", [{"criteria_id": "1"}], [prow(i, f"P{i}", "City") for i in range(D.MAX_PLACE_LINES + 1)]))
      and err(lambda: D.place_peek("x"))[0] == "invalid_input")
D.clear_cache()

print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
