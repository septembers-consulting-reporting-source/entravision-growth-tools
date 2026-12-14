"""PDF HTML checks (no Chromium needed). Run: python3 tests/check_render.py
Every text field from the package is escaped, the logo is a small local PNG
or JPEG, and valid but sparse packages still build."""
import copy, json, os, sys, tempfile

# Round 622: every temporary folder this file makes lives under one folder of
# its own, removed when the file exits, so a run leaves nothing behind.
import atexit as _atexit, shutil as _shutil  # noqa: E401,E402
tempfile.tempdir = tempfile.mkdtemp(prefix="lms-check-")
_atexit.register(_shutil.rmtree, tempfile.tempdir, True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import render  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

pkg = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json")))
h, f = render.build(pkg)
check("builds without any global setup", "<section" in h)
check("no Ford placeholder URL or hard coded Ford text",
      "yourfordstore" not in h and "in ford dealer" not in h)

# 1. Injection: put markup in every text field the PDF shows
X = '<script>alert(1)</script>"\'><img src=x onerror=alert(2)>'
bad = copy.deepcopy(pkg)
e = bad["estimate"]
for k in ("name", "prepared_for", "prepared_by", "url", "language", "network", "id"):
    e[k] = X
bad["geo"]["label"] = X
bad["geo"]["forecast_proxy"] = X
bad["category"]["name"] = X
bad["category"]["path"] = [X, X, X]
bad["category"]["positives"] = ['"' + X + '"'] + bad["category"]["positives"][1:]
bad["category"]["negatives"] = [X] + bad["category"]["negatives"][1:]
bad["category"]["rsa"]["headlines"][0] = X
bad["category"]["rsa"]["descriptions"][0] = X
bad["forecast_period"] = X
bad["forecast_month"] = X
for m in bad.get("category_matches", []):
    m["path"] = X + " > " + X
hb, _ = render.build(bad)
check("no raw script tag from package text", "<script" not in hb.lower(), hb.lower().count("<script"))
check("no raw img tag from package text", "<img" not in hb.lower())
radius = copy.deepcopy(pkg)
radius["geo"]["radius_mi"] = X
try:
    render.build(radius)
    check("a radius that is not a number is refused", False, "built")
except (ValueError, TypeError):
    check("a radius that is not a number is refused", True)

# 2. Logo: local PNG or JPEG, at most 2 MB
d = tempfile.mkdtemp()
png = os.path.join(d, "logo.png")
open(png, "wb").write(b"\x89PNG\r\n\x1a\n" + b"\0" * 64)
hl, _ = render.build(pkg, logo=png)
check("a PNG logo is embedded as image/png", "data:image/png;base64," in hl)
txt = os.path.join(d, "notes.txt")
open(txt, "w").write("secret")
for label, path in (("a text file as the logo is refused", txt),):
    try:
        render.build(pkg, logo=path)
        check(label, False, "built")
    except ValueError:
        check(label, True)
big = os.path.join(d, "big.png")
open(big, "wb").write(b"\x89PNG\r\n\x1a\n" + b"\0" * (2 * 1024 * 1024))
try:
    render.build(pkg, logo=big)
    check("a logo over 2 MB is refused", False, "built")
except ValueError:
    check("a logo over 2 MB is refused", True)

# 3. Sparse but valid packages still build (review R318-T9)
sparse = copy.deepcopy(pkg)
sparse["category"]["rsa"] = {"headlines": ["Ford Dealer", "Local Ford", "Test Drive"], "descriptions": ["One.", "Two."]}
sparse["category"]["negatives"] = []
sparse["geo"] = {"label": "Three cities", "location_ids": [1013962, 1014044, 1014221]}
sparse["estimate"].pop("prepared_for", None)
sparse["keyword_volumes"] = {k: dict(v, bid_low=str(v["bid_low"]) if v.get("bid_low") else v.get("bid_low"))
                             for k, v in sparse["keyword_volumes"].items()}
try:
    hs, _ = render.build(sparse)
    check("3 headlines, no negatives, city list geo, no prepared for, text bids: builds", "<section" in hs)
except Exception as ex:  # noqa: BLE001
    check("3 headlines, no negatives, city list geo, no prepared for, text bids: builds", False, repr(ex))

# 4. Huge but bounded inputs stay small (review R319-S1): the axes use a nice
# step (1, 2, 2.5 or 5 x 10^n) with at most about 12 ticks, whatever the values.
check("nice steps", [render.nice_step(x) for x in (27300, 7655.9, 1e12, 7)] == [5000, 1000, 100000000000, 1],
      [render.nice_step(x) for x in (27300, 7655.9, 1e12, 7)])
huge = copy.deepcopy(pkg)
huge["tiers"] = [500, 1000000]
huge["forecast_points"] = [{"budget": b, "clicks": c} for b, c in
                           ((1000, 900000), (1000, 1100000), (100000, 6000000), (500000, 9000000),
                            (1000000, 10000000), (1000000, 9500000))]
import time as _time  # noqa: E402
t0 = _time.time()
hh, _f = render.build(huge)
check("tiers 500 and 1,000,000 with clicks to 10,000,000: HTML under 1 MB", len(hh.encode()) < 1_000_000, len(hh.encode()))
check("and it builds in under 5 seconds", _time.time() - t0 < 5, _time.time() - t0)
import re as _re  # noqa: E402
chart = hh[hh.index('<svg viewBox="0 0 560 400"'):]
chart = chart[:chart.index("</svg>")]
axis = len(_re.findall(r'class="ax"', chart))
check("at most about 12 ticks on each axis", axis <= 26, axis)
import gc, warnings  # noqa: E402
with warnings.catch_warnings(record=True) as _w:
    warnings.simplefilter("always", ResourceWarning)
    render.font_faces(); gc.collect()
check("font files are closed after reading (review R319-T5)",
      not [x for x in _w if issubclass(x.category, ResourceWarning)], [str(x.message) for x in _w])
check("ford axes unchanged: $5K and 1,000 click steps", all(x in h for x in ('>$5K<', '>$30K<', '>1,000<', '>8,000<')))

# round 323: keywords and exclusions added for one estimate are named in the method page
base_pkg = json.load(open(os.path.join(ROOT, "data", "ford_dealers_la.json")))
check("method text without additions is unchanged",
      render.keywords_source(base_pkg) == "The 26 keywords and 665 exclusions come straight from the Ford Dealers - General category, the same set the campaign launches with.",
      render.keywords_source(base_pkg))
p2 = copy.deepcopy(base_pkg)
p2["category"]["positives"] += ['"ford lease deals"', "<b>x</b>"]
p2["custom_keywords"] = ['"ford lease deals"', "<b>x</b>"]
p2["estimate_negatives"] = ["free"]
t2 = render.keywords_source(p2)
check("method text names the added keywords and exclusions",
      "The 26 keywords" in t2 and "plus 2 keywords added for this estimate and 1 exclusion added" in t2, t2)
p2["category"]["name"] = "<script>x</script>"
check("method text escapes the category name", "<script>" not in render.keywords_source(p2))
h2, _f2 = render.build(p2)
check("a package with added keywords renders", "plus 2 keywords added" in h2 and "<b>x</b>" not in h2)
check("R323-1 added exclusions are counted and checked on the keyword page",
      "666 negatives" in h2 and render.all_negatives(p2)[-1] == "free", render.all_negatives(p2)[-1:])
for _n in ('"ford dealer"', "[ford dealer]"):
    _p = copy.deepcopy(base_pkg); _p["estimate_negatives"] = [_n]
    check(f"R323-1 overlap of {_n} is found like the push finds it",
          "1 exclusion overlaps a keyword and needs review." in render.build(_p)[0])
check("Ford alone has no overlap", "No exclusion blocks any of the keywords above." in render.build(base_pkg)[0])
check("R323-5 added keywords are marked not forecast", "added, not in the forecast" in h2 and "the category's keywords" in h2)

# round 324: the printable estimate's options (notes, every city)
h0, _ = render.build(base_pkg)
check("no options keeps five pages", h0.count('class="page"') == 5 and "5 / 5" in h0 and "6 / 6" not in h0)
p3 = copy.deepcopy(base_pkg)
p3["print_options"] = {"notes": "Line one <b>bold</b>\n\nLine two", "all_locations": False}
h3, _ = render.build(p3)
check("notes add a sixth page", h3.count('class="page"') == 6 and "1 / 6" in h3 and "6 / 6" in h3 and ">Notes<" in h3)
check("notes are escaped and keep their lines", "<p>Line one &lt;b&gt;bold&lt;/b&gt;</p><p>Line two</p>" in h3)
p4 = copy.deepcopy(base_pkg)
p4["geo"] = dict(p4["geo"], cities=[{"id": str(9000000 + i), "name": f"City {i}", "miles": i / 10} for i in range(200)])
p4["print_options"] = {"all_locations": True}
h4, _ = render.build(p4)
check("every city asked for lists them, capped with a count", h4.count("mi</span> City ") == render.MAX_LISTED_CITIES == 120 and "and 80 more" in h4 and "200 Google city locations" in h4)
check("every city without a city list adds no page", render.build(dict(base_pkg, print_options={"all_locations": True}))[0].count('class="page"') == 5)
p5 = copy.deepcopy(p4); p5["print_options"] = {"notes": "Hi", "all_locations": True}
h5 = render.build(p5)[0]
check("R324-1 notes and cities print on their own pages, 7 in all", h5.count('class="page"') == 7 and "6 / 7" in h5 and "7 / 7" in h5 and ">Locations<" in h5 and ">Notes<" in h5)
check("R324-1 notes are cut to 22 rows", render.print_options({"print_options": {"notes": "\n".join(f"l{i}" for i in range(40))}})["notes"].count("\n") == 21)
check("R324-1 a long line counts for its printed rows",
      render.print_options({"print_options": {"notes": "\n".join(["a"] * 24) + "\n" + "b" * 1400}})["notes"].count("b") == 0
      and render.note_rows("x" * 81) == 2 and render.note_rows("") == 1 and render.note_rows("W" * 50) == 2 and render.note_rows("i" * 130) == 1)
check("R324-1 dashes and other wide marks count full width", render.note_rows("\u2014" * 73) == 2 and render.note_rows("\u2e3b" * 15) == 2)
check("R324-4 a bad miles value prints 0.0", render._miles("abc") == 0.0 and render._miles(float("nan")) == 0.0 and render._miles("2.5") == 2.5)
check("caller's package is not changed", "_render_total" not in p5)
p6 = copy.deepcopy(p4); p6["geo"]["cities"][0]["name"] = "<script>x</script>"
check("city names are escaped", "<script>x</script>" not in render.build(p6)[0])
check("notes are capped", len(render.print_options({"print_options": {"notes": "x" * 5000}})["notes"]) == render.MAX_NOTES)

# Round 391 review B2: removed keywords are named and the clicks are said to come from the earlier set.
import edits as _edits  # noqa: E402
ed = copy.deepcopy(pkg)
_c, _s = _edits.apply(ed["category"], drop_keywords="[ford]\n\"ford coupe\"")
ed["category"], ed["estimate_edits"] = _c, _s
_edits.apply_to(ed, _s)
he, _ = render.build(ed)
check("R391 removed keywords are named in the printable estimate", "2 keywords were removed for this estimate ([ford], &quot;ford coupe&quot;)" in he
      or "2 keywords were removed for this estimate ([ford], \"ford coupe\")" in he)
check("R391 and the clicks are said to come from the earlier keyword set", "come from the earlier keyword set until the forecast is run again" in he)
check("R391 an unedited estimate says nothing about removals", "removed for this estimate" not in h)

# Round 606 (owner's decision, Oct 28 2026): no empty "Category match" table.
check("R606 the Ford fixture keeps its category match table and page title",
      "Category match for ford.com" in h and "Your ads and category match" in h and h.count('<table class="match">') == 1)
_picked = copy.deepcopy(pkg)
_picked["category_matches"] = []
hp, _ = render.build(_picked)
check("R606 a category picked directly prints no category match section",
      "Category match" not in hp and '<table class="match">' not in hp and "category match" not in hp.lower())
check("R606 and page 4 is titled Your ads, still five pages", ">Your ads<" in hp and hp.count('class="page"') == 5)
check("R606 the same numbers print either way (only page 4 changes)",
      [x for x in h.split('<section class="page">')[1:4]] == [x for x in hp.split('<section class="page">')[1:4]])
_nosite = copy.deepcopy(pkg)
_nosite["estimate"]["url"] = ""
hn, _ = render.build(_nosite)
check("R606 no website prints no category match section and a neutral ad address",
      "Category match" not in hn and "yourwebsite.com" in hn and "yourdealership" not in hn)
_nourl = copy.deepcopy(_picked)
_nourl["estimate"].pop("url", None)
try:
    render.build(_nourl)
    check("R606 an estimate with no url key at all still builds", True)
except Exception as ex:  # noqa: BLE001
    check("R606 an estimate with no url key at all still builds", False, repr(ex))

# Round 626 (decisions Oct 29 item 7): the printable estimate says where the clicks came from.
import re as _re  # noqa: E402
def _txt(h_):
    return _re.sub(r"\s+", " ", _re.sub(r"<[^>]+>", " ", h_.split("<body>", 1)[-1])).replace("&#x27;", "'")
t0 = _txt(h)
check("R626 the Ford fixture (no basis field) keeps its Keyword Planner wording",
      t0.count("Forecast built on Google Ads Keyword Planner data.") == 5 and "weighted by search volume" in t0
      and render.basis(pkg) == "google")
_ent = copy.deepcopy(_picked)
_ent["forecast_points_kind"] = "pasted"
_ent["keyword_volumes"] = {}
te = _txt(render.build(_ent)[0])
check("R626 entered points: every footer says so, none claims Keyword Planner",
      te.count("Forecast built on forecast points entered for this estimate.") == 5
      and "Forecast built on Google Ads Keyword Planner data" not in te)
check("R626 volumes not read print as not read, never 0 searches or low volume",
      "Not read" in te and "low volume" not in te and "not read" in te
      and "0 monthly searches" not in te.replace("Not read monthly searches", ""))
check("R626 the default market rate is never passed off as Google's bid (round 717: not shown at all)",
      "Google's top of page bid for these keywords" not in te and "$5.00" not in te
      and "keyword volumes were not read for these keywords" in te)
# Round 717 (the owner's decision of Nov 8, item 2.2): no zones, limits, next click cost or
# recommended plan from a default market rate.
_hz = render.build(_ent)[0]
check("R717 default rate: no budget zone or next click rows on the plans",
      "Budget zone</dt>" not in _hz and "Cost of the next click</dt>" not in _hz)
check("R717 default rate: no plan marked recommended (badge, card, curve dot or leads row)",
      'class="badge">Recommended' not in _hz and 'class="plan rec"' not in _hz and '<tr class="rec">' not in _hz
      and f'fill="{render.DEEP}" stroke="#fff" stroke-width="2"' not in _hz)
check("R717 default rate: no zone bands on the curve and no limits in the callout",
      'class="zl"' not in _hz and "Efficient up to" not in _hz and "Competitive up to" not in _hz
      and "Budget zones are not shown." in te)
check("R717 default rate: the title is Your plans and step 4 says why zones are left out",
      "Your plans" in te and "Recommended plans" not in te
      and "Not shown for this estimate: keyword volumes were not read for these keywords" in te)
check("R717 default rate: the market rate prints as not read, never as a number",
      "market rate: Google's top of page bid was not read" in te and "default market rate" not in te)
_nb = copy.deepcopy(_ent)
_nb["keyword_volumes"] = {"ford": {"monthly_searches": 40}}
tn = _txt(render.build(_nb)[0])
check("R717 volumes read without any bid: not available, with that reason",
      "market rate: no keyword had both a top of page bid and searches" in tn
      and "Not shown for this estimate: no keyword had both a top of page bid and searches" in tn)
check("R717 Google's bid keeps every zone, limit and the recommendation (Ford)",
      "Budget zone</dt>" in h and 'class="badge">Recommended' in h and "Efficient up to" in h
      and 'class="zl"' in h and "Recommended plans" in h)
check("R626 step 2 and the data source row name the entered points",
      "They were not read from Google Ads Keyword Planner by this tool." in te
      and "Forecast points entered for this estimate" in te and "Keyword Planner forecast those keywords" not in te)
_smp = copy.deepcopy(_ent)
_smp.update(forecast_points_kind="sample", forecast_points_sample="Ford Dealers - General, Los Angeles County, California")
ts = _txt(render.build(_smp)[0])
check("R626 sample runs: every footer and step 2 name the sample, not this category",
      ts.count("Forecast built on sample Keyword Planner runs, not this category's own.") == 5
      and "sample Keyword Planner runs for Ford Dealers - General, Los Angeles County, California, not for this category" in ts)
_gg = copy.deepcopy(_smp)
_gg["forecast_points_source"] = "Google Ads Keyword Planner, 2026-10-30"
check("R626 Keyword Planner points win over any kind", render.basis(_gg) == "google")
check("R626 an unknown kind reads as the package's own runs", render.basis(dict(pkg, forecast_points_kind="x")) == "google")
check("R626-B1 entered points never credit Google's forecast or runs",
      all(c not in te for c in ("Google's forecast", "Google's own runs", "Google's monthly average", "closest Google forecast area")))
_nb = copy.deepcopy(_ent)
_nb["keyword_volumes"] = {"x": {"monthly_searches": 40}}
tn = _txt(render.build(_nb)[0])
check("R626-B2 volumes read with no bid keep the default label", render.market_is_default(_nb)
      and "Google's top of page bid for these keywords" not in tn and "no keyword had both a top of page bid and searches" in tn)
_xs = copy.deepcopy(_smp)
_xs["forecast_points_sample"] = X
check("R626 the sample name is escaped", "<script>alert(1)" not in render.build(_xs)[0])

# Round 633: several categories print one keywords page and one ads page per ad group
import push as _p633  # noqa: E402
_g2 = dict(copy.deepcopy(pkg["category"]), id=99, name="Second Group", positives=["[second kw]"], negatives=["zzz"],
           rsa={"headlines": ["Second One", "Second Two", "Second Three"], "descriptions": ["Second d.", "Second e."]})
_m, _d = _p633.merge_groups([pkg["category"], _g2])
_mp = dict(copy.deepcopy(pkg), category=_m, negatives_dropped=_d)
_mh = render.build(_mp)[0]
_mpages = _re.findall(r'<section class="page">.*?</section>', _mh, _re.S)
check("R633 several groups: 2 + 2 per group + method pages", len(_mpages) == 7, len(_mpages))
check("R633 page numbers run 1 to 7", _re.findall(r"<span>(\d+) / 7</span></footer>", _mh) == [str(n) for n in range(1, 8)])
check("R633 the second group's own ad and keywords on its pages", "Second One" in _mpages[5] and "second kw" in _mpages[4]
      and "second kw" not in _mpages[2], [p[:80] for p in _mpages])
check("R633 the Ford fixture still prints 5 pages numbered 1 to 5",
      _re.findall(r"<span>(\d+) / 5</span></footer>", render.build(copy.deepcopy(pkg))[0]) == ["1", "2", "3", "4", "5"])

# Round 644: an area built from places and ZIP lists prints by line
import area as _A644
_rows644 = [{"criteria_id": "21176", "name": "Texas", "canonical_name": "Texas,United States", "type": "State", "state": "Texas"},
            {"criteria_id": "1026201", "name": "Austin", "canonical_name": "Austin,Texas,United States", "type": "City", "state": "Texas"}]
_l644, _s644 = _A644.parse_lines("Texas\nAustin, TX\n90012, 99999", _rows644)
_geo644 = _A644.package_geo(_A644.build(_l644, _rows644, {"90012": "9031927"}))
_p644 = dict(copy.deepcopy(pkg), geo=_geo644)
_h644 = render.build(_p644)[0]
_pg644 = _re.findall(r'<section class="page">.*?</section>', _h644, _re.S)
check("R644 page 1 lists the area by line", all(x in _pg644[0] for x in ("Texas (state)", "Austin, Texas (city)", "ZIP codes \u00b7 2 ZIP codes")), _pg644[0][:200])
check("R644 page 1 says a pending ZIP code is not targeted", "not targeted until it has a Google id" in _pg644[0])
check("R644 the drawing counts the Google locations", "3 locations" in _pg644[0])
_p644b = dict(copy.deepcopy(_p644), print_options={"all_locations": True})
_h644b = render.build(_p644b)[0]
_pg644b = _re.findall(r'<section class="page">.*?</section>', _h644b, _re.S)
check("R644 every location: a page listing every line and the pending ZIP codes",
      len(_pg644b) == len(_pg644) + 1 and "3 area lines" in _pg644b[-1] and "3 Google locations" in _pg644b[-1]
      and "1 ZIP code waiting for Google ids" in _pg644b[-1] and "<li>99999</li>" in _pg644b[-1], _pg644b[-1][:300])
_many = _A644.package_geo(_A644.build([{"kind": "zips", "zips": [f"{90000 + i:05d}"]} for i in range(11)], _rows644, {}))
_hm = render.build(dict(copy.deepcopy(pkg), geo=_many))[0]
check("R644 page 1 shows the first lines and how many more (4 since round 650)", _hm.count("<li>ZIP codes") == 4 and "and 7 more lines" in _hm)
_x644 = _A644.package_geo({"location_ids": ["1"], "lines": [{"kind": "place", "label": "<script>x</script>", "count": 1}]})
check("R644 line labels are escaped", "<script>x</script>" not in render.build(dict(copy.deepcopy(pkg), geo=_x644))[0])
check("R644 a radius area prints as before (no area lines)", "arealines" not in render.build(copy.deepcopy(pkg))[0].split("<body>", 1)[1])

# Round 650: the area's Census figures on page 1, as the host read them for this print
_p650 = dict(copy.deepcopy(_p644), area_figures={"items": [["Population", "48,000"], ["Households", "21,000"],
                                                            ["Median household income", "$45,300"]],
                                                  "notices": ["<b>1 ZIP code</b> has no Census figures."],
                                                  "source": "U.S. Census Bureau, American Community Survey 5-year estimates 2020 to 2024"})
_pg650 = _re.findall(r'<section class="page">.*?</section>', render.build(_p650)[0], _re.S)
check("R650 page 1 prints the area figures with their source",
      all(x in _pg650[0] for x in ("<b>Area figures</b>", "Population <b>48,000</b>", "Median household income <b>$45,300</b>",
                                   "2020 to 2024")), _pg650[0][-600:])
check("R650 figure labels and values are escaped",
      "<i>P</i>" not in render.build(dict(copy.deepcopy(_p644), area_figures={"items": [["<i>P</i>", "<i>1</i>"]]}))[0])
check("R650 the figures are escaped", "<b>1 ZIP code</b>" not in _pg650[0] and "&lt;b&gt;1 ZIP code" in _pg650[0])
check("R650 a Census that did not answer prints one plain line",
      "could not be read" in render.build(dict(copy.deepcopy(_p644), area_figures={"error": "The Census figures could not be read."}))[0])
check("R650 no figures read, no heading", "Area figures" not in render.build(copy.deepcopy(_p644))[0]
      and "Area figures" not in render.build(dict(copy.deepcopy(_p644), area_figures={"items": []}))[0]
      and "Area figures" not in render.build(dict(copy.deepcopy(_p644), area_figures="x"))[0])
check("R650 the Ford fixture still prints 5 pages", len(_re.findall(r'<section class="page">', render.build(copy.deepcopy(pkg))[0])) == 5)

# Round 654: the area's ZIP map in page 1's drawing slot, as the host drew it for this print
import zipmap as _zm654
_sq = lambda x, y, h: ((x - h, y - h), (x + h, y - h), (x + h, y + h), (x - h, y + h))
_d654 = _zm654.draw({"90012": (_sq(-118.24, 34.06, .01),), "90013": (_sq(-118.24, 34.04, .008),)},
                    width=render.MAP_W, max_height=render.MAP_H)
_h654 = render.build(dict(copy.deepcopy(_p644), area_map={"drawing": _d654, "label": "Map of the area's 2 ZIP codes"}))[0]
_pg654 = _re.findall(r'<section class="page">.*?</section>', _h654, _re.S)
check("R654 page 1 prints the ZIP map in the drawing slot instead of the schematic",
      '<div class="zmap"><svg' in _pg654[0] and 'class="geo"' not in _pg654[0] and _pg654[0].count("<title>ZIP ") == 2)
check("R654 the map is no larger than the slot", _d654["width"] == render.MAP_W and _d654["height"] <= render.MAP_H)
check("R654 the map's label loses its quote", "aria-label='Map of the areas 2 ZIP codes'" in _pg654[0])
check("R654 a map that could not be read keeps the schematic and one line",
      (lambda h: 'class="geo"' in h and "could not be read" in h)(
          render.build(dict(copy.deepcopy(_p644), area_map={"error": "The ZIP map could not be read when this was printed."}))[0]))
check("R654 an error line is escaped", "<i>x</i>" not in render.build(dict(copy.deepcopy(_p644), area_map={"error": "<i>x</i>"}))[0])
check("R654 a drawing larger than the slot, or not a drawing, keeps the schematic",
      all('class="geo"' in render.build(dict(copy.deepcopy(_p644), area_map=m))[0].split('<section class="page">')[1]
          for m in ({"drawing": _zm654.draw({"90012": (_sq(-118.24, 34.06, .01),)}, width=640)}, {"drawing": "x"},
                    {"drawing": dict(_d654, paths=[{"zip": "<x>", "d": "M1 1z"}])}, "x",
                    {"drawing": dict(_d654, height=render.MAP_H + 50)}, {"drawing": dict(_d654, height=True)},
                    {"drawing": dict(_d654, height="150")})))
check("R654 no map read, the schematic as before", 'class="geo"' in render.build(copy.deepcopy(_p644))[0] and "zmap\"" not in render.build(copy.deepcopy(_p644))[0])


# Round 701 (the owner's decisions Nov 6 2026): question 20, one negatives line per category
# on the printable estimate; question 22, each place line's Census figures on its own row.
_pg701 = _re.findall(r'<section class="page">.*?</section>', render.build(copy.deepcopy(pkg))[0], _re.S)
_n701 = render.negatives_by_category(copy.deepcopy(pkg))
check("R701 one category gives one negatives line with every negative it sends",
      len(_n701) == 1 and _n701[0][0] == pkg["category"]["name"] and len(_n701[0][1]) == len(set(render.all_negatives(pkg))))
check("R701 the method page carries the negatives line, capped at three named and a count",
      "Negatives by category" in _pg701[-1] and f"({len(_n701[0][1]) - 3:,} more)" in _pg701[-1]
      and "Negatives: " + ", ".join(render.esc(render._clip(n, render.NEG_TEXT_MAX)) for n in _n701[0][1][:3]) in _pg701[-1])
check("R701 the Ford fixture still prints 5 pages with the line", len(_pg701) == 5)
_p701 = dict(copy.deepcopy(_mp), estimate_negatives=["added one"])
_n701m = render.negatives_by_category(_p701)
check("R701 several categories: one line each, in order, with each category's own negatives plus the added ones",
      [x[0] for x in _n701m] == ["Ford Dealers - General", "Second Group"] and _n701m[1][1] == ["zzz", "added one"]
      and _n701m[0][1][-1] == "added one")
check("R701 negatives the one campaign view leaves out are counted on their line",
      all(x[2] == len([n for n in g["negatives"]]) - len(v["negatives"]) for x, g, v in
          zip(_n701m, _p701["category"]["groups"], _p633.ad_groups(_p701))))
_h701m = render.build(_p701)[0]
check("R701 several categories print one line each", _h701m.count('<div class="nrow">') == 2 and "Second Group</b> · Negatives: zzz, added one" in _h701m)
_g701 = [dict(copy.deepcopy(_g2), id=200 + i, name=f"Group {i} " + "x" * 60, negatives=["<b>n</b>" * 10, "a", "b", "c"]) for i in range(7)]
_m701, _d701 = _p633.merge_groups([pkg["category"]] + _g701)
_h701l = render.build(dict(copy.deepcopy(pkg), category=_m701, negatives_dropped=_d701))[0]
check("R701 a long list is capped: at most NEG_LINES lines and the rest counted", _h701l.count('<div class="nrow">') == render.NEG_LINES
      and f"the first {render.NEG_LINES} of 8" in _h701l)
_l701 = render.negatives_lines(dict(copy.deepcopy(pkg), category=_m701, negatives_dropped=_d701))
check("R701 names and negatives are clipped and escaped", "<b>n</b>" not in _l701 and "x" * 40 not in _l701 and "\u2026" in _l701)
check("R701 a category with no negatives says so", "No negatives" in render.negatives_lines(
      dict(copy.deepcopy(pkg), category=dict(copy.deepcopy(pkg["category"]), negatives=[]))))
check("R701 house style in the new words: no em dash", "—" not in render.negatives_lines(_p701) + render.place_rows(
      [{"label": "A", "items": [], "note": "n"}]))
_it = lambda p: [["Population", p], ["Households", "1"], ["Median household income", "$1"]]
_pl701 = [{"label": f"Place {i}, Texas (city)", "items": _it(f"{i},000"), "note": ""} for i in range(1, 6)]
_pl701[1] = {"label": "Twin, Texas (city)", "items": [], "note": "The Census names more than one place this way, so no figures are shown."}
_f701 = {"items": _it("48,000"), "notices": [], "source": "Census ACS 5-year estimates 2020 to 2024", "places": _pl701}
_s701 = render.area_figures(dict(copy.deepcopy(_p644), area_figures=_f701))
check("R701 each place line gets its own row under the ZIP total", "ZIP codes combined · Population <b>48,000</b>" in _s701
      and _s701.count('<div class="prow">') == render.PLACE_ROWS and "Place 1, Texas (city) · Population <b>1,000</b>" in _s701)
check("R701 a place with no figures says why on its row", "Twin, Texas (city) · <span class=\"mut\">The Census names more than one" in _s701)
check("R701 rows past the cap are counted", f"{len(_pl701) - render.PLACE_ROWS} more place lines on the screen." in _s701)
check("R701 a places only area prints its rows with no ZIP total",
      (lambda h: "each place line on its own row" in h and h.count('<div class="prow">') == 2 and "ZIP codes combined" not in h)(
          render.area_figures(dict(copy.deepcopy(_p644), area_figures={"items": [], "places": _pl701[:2], "source": "x"}))))
check("R701 place rows are escaped and long labels clipped",
      (lambda h: "<i>" not in h and "y" * 60 not in h)(render.place_rows([{"label": "<i>" + "y" * 80, "items": [["<i>a", "<i>b"]]}])))
check("R701 no places, the strip as before", 'class="prow"' not in render.area_figures(dict(copy.deepcopy(_p644), area_figures=dict(_f701, places=[]))))

# Round 756 (the owner's decision Nov 10 2026, item 5): the print says when Spanish
# is the language target only and the keywords and ads are English.
_es = copy.deepcopy(pkg); _es["estimate"]["language"] = "Spanish"
_eh = render.build(_es)[0]
check("R756 English prints the language as before, with no note",
      "Google Search · English</div>" in h and "Google Search, English</td>" in h and "language target only" not in h)
check("R756 Spanish target with English copy: both language lines say target only",
      _eh.count("Spanish (language target only; the keywords and ads are in English)") == 2
      and "Google Search · Spanish (language target only" in _eh and "Google Search, Spanish (language target only" in _eh,
      _eh.count("language target only"))
_es2 = copy.deepcopy(_es); _es2["estimate"]["copy_language"] = "Spanish"
check("R756 a package whose keywords and ads are Spanish prints Spanish with no target only note (round 792: with the build note)",
      "language target only" not in render.build(_es2)[0]
      and "Google Search · Spanish" + render.COPY_BUILT.format(language="Spanish") + "</div>" in render.build(_es2)[0])
_es3 = copy.deepcopy(_es); _es3["estimate"]["language"] = '<b>"Spanish"'
check("R756 the language stays escaped and an unknown one prints with no note",
      '<b>"Spanish"' not in render.build(_es3)[0] and "language target only" not in render.build(_es3)[0])
check("R756 language_text never raises on a package with no estimate", render.language_text({}) == "")

# Round 792: a package built from the library's Spanish set prints the Spanish keywords and ad, and says the
# forecast was worked out on the English keywords; English packages print exactly as before.
_es_rsa = {"headlines": ["Concesionario Ford", "Ford nuevos y usados", "Visite hoy"],
           "descriptions": ["Encuentre su Ford en Los Angeles.", "Precios claros y ofertas cada mes."]}
_w = _p633.with_copy(_es, [{"positives": ["[concesionario ford]"], "negatives": ["gratis"], "rsa": _es_rsa}], "Spanish")
_wh = render.build(_w)[0]
check("R792 the print shows the Spanish ad and keyword and the build note on both language lines",
      "Concesionario Ford" in _wh and "concesionario ford" in _wh
      and _wh.count(render.COPY_BUILT.format(language="Spanish")) == 2 and "language target only" not in _wh,
      _wh.count("keywords and ads in Spanish"))
check("R792 an English package prints the same page as before", render.build(copy.deepcopy(pkg))[0] == h)
check("R792 the build note keeps the house style", "-" not in render.COPY_BUILT and "\u2014" not in render.COPY_BUILT)
check("R792 a copy language of English, or one with markup, prints no build note and nothing unescaped",
      render.language_text(dict(_es, estimate=dict(_es["estimate"], language="English", copy_language="English"))) == "English"
      and "<b>" not in render.language_text(dict(_es, estimate=dict(_es["estimate"], copy_language="<b>x"))))

_wv = _p633.with_copy(_es, [{"positives": ["[concesionario ford]", "[ford]"], "negatives": [], "rsa": _es_rsa}], "Spanish")
_wvh = render.build(_wv)[0]
check("R792 review B2: with volumes read, the Spanish keywords print not read (never n/a or low volume) and page 1 "
      "says the searches are the English keywords'",
      render.volumes_read(_wv) and not [t for t in __import__("re").findall(r'<table class="kw">.*?</table>', _wvh, __import__("re").S)
                                        if "low volume" in t or "n/a" in t]
      and _wvh.count("<span class='mut'>not read</span>") >= 4
      and "monthly searches for the English keywords in the area" in _wvh
      and "monthly searches for these keywords in the area" in h
      and "searches were read for the English keywords, not these" in _wvh
      and "searches were read for the English keywords" not in h, render.volumes_read(_wv))
check("R792 translated(): only a copy language other than English",
      render.translated(_wv) and not render.translated(pkg) and not render.translated({})
      and not render.translated({"estimate": {"copy_language": "en"}}))

# Round 992 (decisions Nov 29 item 3): volumes read with no searches never print as 0 searches;
# item 2: volumes read for the county say so on page 1 and page 3.
import re as _re992
_z992 = copy.deepcopy(pkg)
_z992["keyword_volumes"] = {k: {"monthly_searches": 0, "competition": None, "bid_low": None, "bid_high": None}
                            for k in list(pkg["keyword_volumes"])[:5]}
_zh992 = render.build(_z992)[0]
check("R992 volumes with no searches never print 0 monthly searches",
      not _re992.search(r"<b>0</b><span>monthly searches", _zh992) and "monthly searches: not available for this area" in _zh992
      and "Not available" in _zh992, _re992.findall(r"<b>[^<]*</b><span>monthly searches[^<]*", _zh992))
check("R992 page 3 says not available, never n/a or low volume, for an answer with no searches",
      "searches are not available for this area" in _zh992
      and not [t for t in _re992.findall(r'<table class="kw">.*?</table>', _zh992, _re992.S) if "low volume" in t or "n/a" in t]
      and "<span class='mut'>not available</span>" in _zh992)
check("R992 no zones and the reason names the area", render.no_zones(_z992)
      and render.no_zones_why(_z992) == "Google gave no monthly searches for this area" and not render.volumes_usable(_z992))
_c992 = copy.deepcopy(pkg)
_c992["keyword_volumes_area"] = "Dallas County, <b>Texas"
_ch992 = render.build(_c992)[0]
check("R992 county volumes are named on page 1 and page 3, escaped",
      "monthly searches for these keywords in Dallas County, &lt;b&gt;Texas" in _ch992
      and "market rate for a top of page click in Dallas County, &lt;b&gt;Texas" in _ch992
      and "searches and bids are Google's monthly average for Dallas County, &lt;b&gt;Texas" in _ch992
      and "<b>Texas" not in _ch992)
check("R992 a package with its own volumes prints as before", render.build(copy.deepcopy(pkg))[0] == h
      and render.volumes_usable(pkg) and render.volumes_area(pkg) == "")
_e992 = dict(copy.deepcopy(pkg), keyword_volumes={}, keyword_volumes_empty=True)
_eh992 = render.build(_e992)[0]
check("R992 review B992-1: an answer with no rows prints not available, never not read or 0",
      "monthly searches: not available for this area" in _eh992 and "were not read" not in _eh992
      and not _re992.search(r"<b>0</b><span>monthly searches", _eh992) and render.volumes_read(_e992))
check("R992 a county label with no usable volumes is never shown",
      render.volumes_area(dict(_z992, keyword_volumes_area="Dallas County, Texas")) == "")

print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
