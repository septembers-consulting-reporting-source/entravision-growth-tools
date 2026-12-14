"""Tracking pattern checks (rounds 762 and 764). Run: python3 tests/check_tracking.py
Parsing a pattern, the level order (ad, ad group, campaign, client, standard),
the tagged landing address for an ad and the checks on it. Round 764: the
length is looked at before any pattern runs (a 200,000 character address is
refused in well under a second) and phone numbers without their usual marks
are caught. No network."""
import os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import tracking as T  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

def err(pattern):
    try:
        T.parse(pattern)
    except T.TrackingError as e:
        return str(e)
    return None

def codes(row_or_list, level=None):
    found = row_or_list["findings"] if isinstance(row_or_list, dict) else row_or_list
    return [f["code"] for f in found if level is None or f["level"] == level]

SITE = "https://www.joesgarage.com"
AD = {"label": "c42", "campaign": "Joe's Garage: $5,000 plan", "ad_group": "Brake Repair", "final_url": SITE + "/brakes"}

# ---- A. parsing
p = T.parse(T.STANDARD_PATTERN)
check("the standard pattern parses", [x["name"] for x in p][:3] == ["utm_source", "utm_medium", "utm_campaign"] and len(p) == 9, p)
check("the standard pattern carries the value tags the owner named",
      {t for x in p for t in x["tags"]} >= {"campaignid", "adgroupid", "keyword", "matchtype", "device"})
check("a leading question mark is taken off", T.parse("?a=1")[0] == {"name": "a", "value": "1", "tags": []})
check("a pattern that is not text is refused", "must be text" in (err(None) or "") and "must be text" in (err(5) or ""))
check("an empty pattern is refused", err("  ") == "The tracking pattern is empty.")
check("a space is refused", "space" in (err("a=1 &b=2") or ""))
check("an address in front is refused", "no address of its own" in (err("https://x.com/?a=1") or ""))
check("a fragment is refused", "no address of its own" in (err("a=1#top") or ""))
check("a second question mark is refused", "no address of its own" in (err("a=1?b=2") or ""))
check("a doubled & is refused", "empty part" in (err("a=1&&b=2") or ""))
check("a part with no = is refused", "name=value" in (err("a=1&b") or ""))
check("a parameter with no value is refused", "has no value" in (err("a=1&utm_term=") or ""))
check("an unknown tag is refused by name", "{campaing}" in (err("utm_campaign={campaing}") or ""))
check("Google's landing page tag is not a suffix tag", "{lpurl}" in (err("u={lpurl}") or ""))
check("an unclosed brace is refused", "cannot go in an address" in (err("a={keyword") or ""))
check("a character that needs escaping is refused", "cannot go in an address" in (err("a=b@c") or "") and "cannot go" in (err("a=b/c") or ""))
check("an escaped character is fine", T.parse("a=b%40c")[0]["value"] == "b%40c")
check("a half escape is refused", "cannot go in an address" in (err("a=b%4") or ""))
check("the same parameter twice in a pattern is refused", "twice" in (err("utm_source=a&UTM_SOURCE=b") or ""))
check("a pattern at the length limit parses", err("a=" + "b" * (T.PATTERN_MAX - 2)) is None)
check("a pattern one over the length limit is refused", "limit" in (err("a=" + "b" * (T.PATTERN_MAX - 1)) or ""))
many = "&".join(f"p{i}=1" for i in range(T.PARAMETERS_MAX))
check("the most parameters allowed parse", err(many) is None)
check("one parameter more is refused", "parameters" in (err(many + "&z=1") or ""))
check("problem() gives the sentence, or nothing", T.problem("a=1") == "" and T.problem("a") != "")
check("a blank or missing pattern is not set", not T.is_set("  ") and not T.is_set(None) and T.is_set(" a=1 "))

# ---- B. filling and joining
check("a build value is lower case with underscores", T.slug("Joe's Garage: $5,000 plan") == "joe_s_garage_5_000_plan")
check("a build value keeps letters outside plain ASCII, escaped", T.slug("Plomería Peña") == "plomer%C3%ADa_pe%C3%B1a")
check("an empty build value is empty", T.slug(None) == "" and T.slug(" - ") == "")
s = T.fill("utm_campaign={campaign}&utm_content={adgroup}&utm_term={keyword}&c={client}&a={ad}",
           {"client": "Joe's Garage", "campaign": "Fall Plan", "adgroup": "Brake Repair", "ad": "c42"})
check("build tags are filled and Google's tags are left as written",
      s == "utm_campaign=fall_plan&utm_content=brake_repair&utm_term={keyword}&c=joe_s_garage&a=c42", s)
try:
    T.fill("utm_campaign={campaign}", {"campaign": ""})
    missing = None
except T.TrackingError as e:
    missing = (e.code, str(e))
check("a build tag with nothing to fill it is refused by name",
      missing and missing[0] == "tracking_value_missing" and "campaign name" in missing[1], missing)
check("the suffix starts the query", T.join(SITE + "/brakes", "a=1") == SITE + "/brakes?a=1")
check("the suffix joins a query that is there", T.join(SITE + "/brakes?x=1", "a=1") == SITE + "/brakes?x=1&a=1")
check("the suffix goes before a fragment", T.join(SITE + "/brakes?x=1#top", "a=1") == SITE + "/brakes?x=1&a=1#top")
check("an open ? or & is not doubled", T.join(SITE + "/?", "a=1") == SITE + "/?a=1" and T.join(SITE + "/?x=1&", "a=1") == SITE + "/?x=1&a=1")
check("no suffix leaves the address alone", T.join(SITE + "/brakes#top", "") == SITE + "/brakes#top")

# ---- C. the level order
LEVELS = {"standard": "lv=standard", "client": "lv=client",
          "campaign": {"Joe's Garage: $5,000 plan": "lv=campaign"},
          "ad_group": {"Joe's Garage: $5,000 plan": {"Brake Repair": "lv=adgroup"}},
          "ad": {"c42": "lv=ad"}}
def without(*names):
    return {k: v for k, v in LEVELS.items() if k not in names}
check("an ad's own pattern wins over everything", T.resolve(LEVELS, AD) == ("lv=ad", "ad"))
check("then the ad group's", T.resolve(without("ad"), AD) == ("lv=adgroup", "ad_group"))
check("then the campaign's", T.resolve(without("ad", "ad_group"), AD) == ("lv=campaign", "campaign"))
check("then the client's", T.resolve(without("ad", "ad_group", "campaign"), AD) == ("lv=client", "client"))
check("then the saved standard", T.resolve(without("ad", "ad_group", "campaign", "client"), AD) == ("lv=standard", "standard"))
check("with nothing saved, the built in standard", T.resolve({}, AD) == (T.STANDARD_PATTERN, "standard")
      and T.resolve(None, None) == (T.STANDARD_PATTERN, "standard"))
other = dict(AD, label="c43", ad_group="Oil Change")
check("another ad in the same campaign takes the campaign's", T.resolve(LEVELS, other) == ("lv=campaign", "campaign"))
check("an ad in another campaign takes the client's", T.resolve(LEVELS, dict(other, campaign="Other")) == ("lv=client", "client"))
check("an ad group pattern belongs to its own campaign only",
      T.resolve(without("ad", "campaign"), dict(AD, campaign="Other")) == ("lv=client", "client"))
check("names are matched case and spacing aside",
      T.resolve(LEVELS, dict(AD, label=" C42 ")) == ("lv=ad", "ad")
      and T.resolve(without("ad"), dict(AD, ad_group="brake   repair", campaign="JOE'S GARAGE: $5,000 PLAN"))[1] == "ad_group")
check("a blank pattern at a level is not a pattern", T.resolve(dict(LEVELS, ad={"c42": "  "}), AD)[1] == "ad_group")
check("a level that is not what it should be is skipped, never an error",
      T.resolve({"ad": "x", "ad_group": [1], "campaign": 5, "client": 7, "standard": None}, AD) == (T.STANDARD_PATTERN, "standard"))
check("the narrower pattern replaces the wider one whole",
      T.tag_ad(AD, LEVELS, client_name="Joe", site=SITE)["url"] == SITE + "/brakes?lv=ad")

# ---- D. one ad's tagged address
row = T.tag_ad(AD, {}, client_name="Joe's Garage", site=SITE)
check("the row says where the pattern came from", row["level"] == "standard" and row["pattern"] == T.STANDARD_PATTERN)
check("the full tagged landing address",
      row["url"] == SITE + "/brakes?utm_source=google&utm_medium=cpc&utm_campaign=joe_s_garage_5_000_plan"
      "&utm_content=brake_repair&utm_term={keyword}&campaignid={campaignid}&adgroupid={adgroupid}"
      "&matchtype={matchtype}&device={device}", row["url"])
check("a clean row has no findings", row["findings"] == [] and row["suffix"] and row["landing_url"] == SITE + "/brakes")
row = T.tag_ad(AD, {"ad": {"c42": "utm_campaign={campaign}&utm_campaign=x"}}, client_name="Joe", site=SITE)
check("a saved pattern that does not parse blocks and tags nothing",
      codes(row, "block") == ["tracking_parameter_twice"] and row["suffix"] == "" and row["url"] == SITE + "/brakes"
      and "this ad" in row["findings"][0]["message"] and row["findings"][0]["where"] == "tracking, ad c42", row)
row = T.tag_ad(dict(AD, campaign=""), {"client": "utm_campaign={campaign}"}, client_name="Joe", site=SITE)
check("a missing build value blocks", codes(row, "block") == ["tracking_value_missing"] and "the client" in row["findings"][0]["message"], row)

row = T.tag_ad(dict(AD, final_url=SITE + "/brakes?utm_source=newsletter"), {}, client_name="Joe", site=SITE)
check("a parameter doubled with the landing address's own query is caught",
      codes(row, "block") == ["tracking_parameter_twice"] and "utm_source" in row["findings"][0]["message"], row)
row = T.tag_ad(dict(AD, final_url=SITE + "/brakes?UTM_Source=newsletter"), {}, client_name="Joe", site=SITE)
check("doubled is doubled whatever the case", codes(row, "block") == ["tracking_parameter_twice"], row)
row = T.tag_ad(dict(AD, final_url=SITE + "/brakes?page=2"), {}, client_name="Joe", site=SITE)
check("the landing address's other parameters are fine", row["findings"] == [] and "?page=2&utm_source=google" in row["url"], row)

row = T.tag_ad(AD, {"client": "utm_source=google&lead=joe%40example.com"}, client_name="Joe", site=SITE)
check("an email in a parameter is caught", codes(row, "block") == ["tracking_personal_data"]
      and "email" in row["findings"][0]["message"] and "lead" in row["findings"][0]["message"], row)
row = T.tag_ad(AD, {"client": "utm_source=google&lead=joe%2540example.com"}, client_name="Joe", site=SITE)
check("an email escaped twice is caught", codes(row, "block") == ["tracking_personal_data"], row)
row = T.tag_ad(dict(AD, final_url=SITE + "/brakes?email=joe@example.com"), {}, client_name="Joe", site=SITE)
check("an email in the landing address's own query is caught", codes(row, "block") == ["tracking_personal_data"], row)
for label, pattern in (("with dashes", "utm_source=google&tel=310-555-0100"), ("with dots", "tel=310.555.0100"),
                       ("with a country code", "tel=1-310-555-0100"), ("escaped, with a plus", "tel=%2B442079460958")):
    row = T.tag_ad(AD, {"client": pattern}, client_name="Joe", site=SITE)
    check(f"a phone number in a parameter is caught ({label})",
          codes(row, "block") == ["tracking_personal_data"] and "phone" in row["findings"][0]["message"], row)
row = T.tag_ad(dict(AD, campaign="Call 310 555 0100"), {"client": "utm_campaign={campaign}"}, client_name="Joe", site=SITE)
check("a phone number that comes in with a build value is caught", codes(row, "block") == ["tracking_personal_data"], row)
row = T.tag_ad(AD, {"client": "utm_source=google&utm_id=3105550100"}, client_name="Joe", site=SITE)
check("a bare ten digit number is a warning, never a block",
      codes(row) == ["tracking_long_number"] and codes(row, "block") == [], row)
row = T.tag_ad(AD, {"client": "utm_source=google&utm_id=20261112&v=2026-11-12&n=123456789012"}, client_name="Joe", site=SITE)
check("a date and other numbers are not phone numbers", row["findings"] == [], row)
row = T.tag_ad(dict(AD, final_url=SITE + "/brakes?q=plan+20261112"), {}, client_name="Joe", site=SITE)
check("a plus sign typed in a query is a space, not the start of a number", row["findings"] == [], row)

row = T.tag_ad(dict(AD, final_url="https://www.joesgarage.com.example.net/brakes"), {}, client_name="Joe", site=SITE)
check("an off domain final URL is caught", codes(row, "block") == ["tracking_off_site"], row)
row = T.tag_ad(dict(AD, final_url="https://notjoesgarage.com/brakes"), {}, client_name="Joe", site=SITE)
check("a look alike domain is off the site", codes(row, "block") == ["tracking_off_site"], row)
row = T.tag_ad(dict(AD, final_url="https://shop.joesgarage.com/brakes"), {}, client_name="Joe", site=SITE)
check("a subdomain of the client's site is on it", row["findings"] == [], row)
row = T.tag_ad(AD, {}, client_name="Joe", site="")
check("no client website means nothing can be checked, so it blocks", codes(row, "block") == ["tracking_off_site"], row)
for bad in ("", "www.joesgarage.com/brakes", "ftp://www.joesgarage.com/x", "https://joe:pw@www.joesgarage.com/",
            "https://www.joesgarage.com/a b"):
    row = T.tag_ad(dict(AD, final_url=bad), {}, client_name="Joe", site=SITE)
    check(f"a landing address that is not a clean http or https address blocks ({bad[:24] or 'empty'})",
          codes(row, "block") == ["tracking_bad_url"], row)
long_ok = SITE + "/" + "a" * (T.URL_MAX - len(SITE) - 1 - len("?a=1"))
row = T.tag_ad(dict(AD, final_url=long_ok), {"client": "a=1"}, client_name="Joe", site=SITE)
check("a tagged address at Google's length limit passes", len(row["url"]) == T.URL_MAX and row["findings"] == [], len(row["url"]))
row = T.tag_ad(dict(AD, final_url=long_ok + "a"), {"client": "a=1"}, client_name="Joe", site=SITE)
check("one character over the limit blocks", codes(row, "block") == ["tracking_url_too_long"], row["findings"])
check("every finding has the push's four fields",
      all(set(f) == {"level", "code", "message", "where"} and f["level"] in ("block", "warn")
          for f in T.tag_ad(dict(AD, final_url="x"), {}, client_name="J", site=SITE)["findings"]))
check("a row that is not an ad is still a row, never an error",
      T.tag_ad(None, None, client_name=None, site=None)["level"] == "standard")

# ---- E. round 764: the length is looked at first, and phone numbers without their usual marks
import time  # noqa: E402

def timed(fn):
    t0 = time.perf_counter()
    got = fn()
    return got, time.perf_counter() - t0

def staged(name, make, good):
    """A long input must be refused fast. The 50,000 character one is tried
    first: with the length check gone it takes seconds, not hours, so the check
    fails instead of hanging; the 200,000 character one runs only after it."""
    got, took = timed(lambda: make(50_000))
    ok = took < 1.0 and good(got)
    if ok:
        got, took = timed(lambda: make(200_000))
        ok = took < 1.0 and good(got)
    check(name, ok, (round(took, 2), str(got)[:300]))

def only_too_long(row):
    return codes(row) == ["tracking_url_too_long"] and row["suffix"] == "" and row["url"] == row["landing_url"]

staged("a 200,000 character landing address that strains the email pattern is refused in well under a second, by its length alone",
       lambda n: T.tag_ad(dict(AD, final_url=SITE + "/?e=" + "a" * n), {}, client_name="Joe", site=SITE), only_too_long)
staged("a 200,000 character landing address that strains the phone pattern is refused in well under a second, by its length alone",
       lambda n: T.tag_ad(dict(AD, final_url=SITE + "/?t=" + "1-" * (n // 2)), {}, client_name="Joe", site=SITE), only_too_long)
staged("a 200,000 character landing address of escapes is refused in well under a second, by its length alone",
       lambda n: T.tag_ad(dict(AD, final_url=SITE + "/?t=" + "%2540" * (n // 5)), {}, client_name="Joe", site=SITE), only_too_long)
staged("a 200,000 character address given straight to the URL checks is refused in well under a second, with the length finding only",
       lambda n: T.url_findings(SITE + "/?e=" + "a" * n + "&e=joe@example.com&tel=310-555-0100", SITE, "here"),
       lambda found: codes(found) == ["tracking_url_too_long"] and "nothing else about it was checked" in found[0]["message"])
staged("a 200,000 character value given straight to the personal data check is refused in well under a second, never read",
       lambda n: T.personal_data("e", "a" * n), lambda got: got == ("block", T.TOO_LONG_TO_CHECK))
staged("a 200,000 character name given straight to the personal data check is refused in well under a second, never read",
       lambda n: T.personal_data("a" * n, "1"), lambda got: got == ("block", T.TOO_LONG_TO_CHECK))
check("the personal data check reads a name and a value up to the limit and refuses one character more",
      T.personal_data("e", "a" * (T.URL_MAX - 1)) is None and T.personal_data("e", "a" * T.URL_MAX) == ("block", T.TOO_LONG_TO_CHECK)
      and T.personal_data("e", "a" * (T.URL_MAX - 20) + "joe@example.com")[1] == "an email address")
worst, took = timed(lambda: [T.url_findings(SITE + "/?" + body, SITE, "here") for body in (
    "e=" + "a" * (T.URL_MAX - len(SITE) - 4), "e=" + "a@" * ((T.URL_MAX - len(SITE) - 4) // 2),
    "t=" + "1-" * ((T.URL_MAX - len(SITE) - 4) // 2), "t=" + "(310)" * ((T.URL_MAX - len(SITE) - 4) // 5),
    "&".join("p%d=%s" % (i, "3" * 9) for i in range(150)))])
check("the worst addresses that fit the limit are still checked in well under a second", took < 1.0 and all(len(w) <= 1 for w in worst[:2]), round(took, 2))
staged("a pattern of 200,000 characters is refused by its length in well under a second, at every door",
       lambda n: (T.problem("e=" + "a" * n), T.tag_ad(AD, {"ad": {"c42": "e=" + "a@" * (n // 2)}}, client_name="Joe", site=SITE)),
       lambda got: "limit is 1,000" in got[0] and codes(got[1]) == ["tracking_unreadable"] and got[1]["suffix"] == "")
check("a pattern value can never be longer than PATTERN_MAX, so what a pattern adds to an address is bounded",
      T.PATTERN_MAX < T.URL_MAX and err("a=" + "b" * (T.PATTERN_MAX - 1)) is not None
      and max(len(x["value"]) for x in T.parse("a=" + "b" * (T.PATTERN_MAX - 2))) == T.PATTERN_MAX - 2)
staged("a 200,000 character build value is cut to a short slug in well under a second",
       lambda n: T.tag_ad(dict(AD, campaign="ab " * (n // 3)), {"client": "c={campaign}&g={adgroup}"}, client_name="Joe", site=SITE),
       lambda row: row["findings"] == [] and len(row["suffix"]) <= 2 * T.SLUG_MAX + 30 and T.slug("x" * 5000) == "x" * T.SLUG_MAX)
check("only the first SLUG_INPUT_MAX characters of a build value are read",
      T.slug("- " * (T.SLUG_INPUT_MAX // 2) + "abc") == "" and T.slug("- " * (T.SLUG_INPUT_MAX // 2 - 2) + "abc") == "abc")
row = T.tag_ad(dict(AD, final_url=SITE + "/" + "a" * T.URL_MAX), {"ad": {"c42": "a={nope}"}}, client_name="Joe", site=SITE)
check("an over long landing address gets the length finding only, and its row still says where the pattern came from",
      only_too_long(row) and row["level"] == "ad" and "landing address is 2,075 characters" in row["findings"][0]["message"], row["findings"])
row = T.tag_ad(dict(AD, final_url="https://evil.example.net/" + "a" * T.URL_MAX + "?e=joe@example.com"), {}, client_name="Joe", site=SITE)
check("an over long address is refused for its length even when it is also off the site and holds an email", only_too_long(row), row["findings"])

def pd(value, name="tel"):
    return T.personal_data(name, value)
def blocked(value, name="tel"):
    return pd(value, name) == ("block", "a phone number")
def warned(value):
    got = pd(value)
    return bool(got) and got[0] == "warn"
for label, value in (("ten digits with brackets and no separator", "(310)5550100"), ("the same, escaped", "%28310%295550100"),
                     ("brackets, then a hyphen", "(310)555-0100"), ("a 1 and brackets", "1(310)5550100"),
                     ("escaped spaces", "310%20555%200100"), ("escaped hyphens", "310%2D555%2D0100"),
                     ("escaped dots, lower case", "310%2e555%2e0100"), ("plus signs for spaces", "310+555+0100"),
                     ("slashes, escaped", "310%2F555%2F0100"), ("two separators in a row", "310%20-%20555%20-%200100"),
                     ("+1 and ten digits, escaped", "%2B13105550100"), ("+1 and ten digits, typed", "+13105550100"),
                     ("+1 with spaces", "%2B1%20310%20555%200100"), ("+1 with brackets", "%2B1(310)5550100"),
                     ("escaped twice", "310%252D555%252D0100"), ("escaped three times", "310%25252D555%25252D0100"),
                     ("+1, escaped three times", "%25252B13105550100"), ("another country, escaped twice", "%252B442079460958"),
                     ("an en dash, escaped", "310%E2%80%93555%E2%80%930100")):
    check(f"a phone number is caught: {label}", blocked(value), pd(value))
check("a phone number in a parameter's name is caught too", blocked("1", name="310-555-0100") and blocked("1", name="%28310%295550100"))
check("an email escaped three times is caught", pd("joe%252540example.com") == ("block", "an email address"), pd("joe%252540example.com"))
check("four levels of escaping are not read (the rule stops at three)", pd("310%2525252D555%2525252D0100") is None and T.DECODE_LEVELS == 3)
for label, value in (("eleven digits starting with 1", "13105550100"), ("ten digits", "3105550100"),
                     ("ten digits after an underscore", "call_3105550100"), ("ten digits, escaped twice round it", "%2520" + "3105550100"),
                     ("eleven digits after a typed plus sign and a word", "plan+13105550100"),
                     ("ten digits glued to a short word before them (as round 762 warned)", "tel3105550100"),
                     ("ten digits glued to two letters", "ph3105550100"), ("ten digits with a letter after them", "3105550100x"),
                     ("eleven digits glued to a short word", "phone13105550100")):
    check(f"a bare number that can be a phone number is a warning, never a block: {label}", warned(value), pd(value))
check("the warning says how many digits", pd("13105550100")[1] == "an eleven digit number that starts with 1, which may be a phone number"
      and pd("3105550100")[1] == "a ten digit number, which may be a phone number")
row = T.tag_ad(AD, {"client": "utm_source=google&n=13105550100"}, client_name="Joe", site=SITE)
check("an eleven digit number starting with 1 reaches the row as a warning", codes(row) == ["tracking_long_number"] and codes(row, "block") == []
      and "eleven digit number that starts with 1" in row["findings"][0]["message"], row["findings"])
GCLID = "EAIaIQobChMI3105550100abcDEF13105550100xyz_BwE"
for label, value in (("a Google click id", GCLID), ("a second click id form", "Cj0KCQiA3105550100-Q13105550100ARIsA"),
                     ("a five digit ZIP", "90210"), ("a ZIP with its four", "90210-1234"), ("a four digit year", "2026"),
                     ("a date", "2026-11-12"), ("a date with dots", "12.11.2026"), ("a price", "1299.99"), ("a price with a comma", "1%2C299.00"),
                     ("a time stamp of ten digits", "1731400000"), ("a time stamp of thirteen digits", "1731400000000"),
                     ("ten digits that cannot be a United States number", "0123456789"), ("ten digits with a 1 in the fourth place", "3101550100"),
                     ("eleven digits not starting with 1", "23105550100"), ("twelve digits", "123456789012"), ("nine digits", "310555010"),
                     ("an escape that would make ten digits", "x%2012345678"), ("a version", "1.2.3"), ("a place on a map", "-118.243683"),
                     ("a campaign id of eight digits", "21614840"), ("ten digits with letters on both sides", "ab3105550100cd"),
                     ("ten digits after more than eight letters", "abcdefghi3105550100"), ("ten digits before more than eight letters", "3105550100abcdefghi"), ("ten digits in a run with other digits", "a1b3105550100"), ("words and a short number", "fall+plan+2026")):
    check(f"an ordinary number is not a phone number: {label}", pd(value) is None, pd(value))
row = T.tag_ad(dict(AD, final_url=SITE + "/brakes?gclid=" + GCLID + "&zip=90210&year=2026&price=49.99"), {}, client_name="Joe", site=SITE)
check("a landing address with a click id, a ZIP, a year and a price has no findings", row["findings"] == [], row["findings"])

# ---- F. the file itself
src = open(os.path.join(ROOT, "tracking.py"), encoding="utf-8").read()
check("no em dash, no network, stdlib only", chr(0x2014) not in src and "urlopen" not in src and "socket" not in src
      and "requests" not in src and "http.client" not in src)
check("nothing in the tracking file takes a model", "model(" not in src and "def generate" not in src)

print("\nALL GREEN" if not fails else f"\n{len(fails)} FAILED: {', '.join(fails)}")
sys.exit(1 if fails else 0)
