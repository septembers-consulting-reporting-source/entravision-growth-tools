"""ZIP radius lookup checks (round 569). Run: python3 tests/check_zipradius.py
Every request goes to a fake opener: no network, no real key. The 90012,
20 mile shape (256 ZIPs boundary, 235 centroid, from the owner's live check
on Oct 26 2026) is rebuilt here with made up ZIP rows of the same counts."""
import email.message
import io
import json
import os
import sys
import urllib.error
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import zipradius as Z  # noqa: E402

fails = []
def check(name, ok, got=None):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"  (got {got})"))
    if not ok:
        fails.append(name)

KEY = "test-key-not-real-7f3a9c"


def reply(n, method="boundary", matched="Los Angeles, CA 90012", fmt_extra=None):
    zips = [{"zip": f"9{i:04d}", "distanceMiles": round(i * 0.07, 2), "centroidInRadius": method == "centroid" or i % 9,
             "matchedBy": "radius", "source": "census-zcta", "zipType": "standard", "state": "CA",
             "county": "Los Angeles County", "dma": "Los Angeles"} for i in range(n)]
    doc = {"location": {"lat": 34.0614, "lng": -118.2385, "matchedAddress": matched, "geocoder": "census"},
           "methodApplied": method, "count": n, "zipCodes": [z["zip"] for z in zips], "zips": zips,
           "notices": ["Some ZIPs may not be targetable on every ad platform."], "dataVersion": "2026-10-16"}
    doc.update(fmt_extra or {})
    return doc


class Resp(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status = status
    def __enter__(self):
        return self
    def __exit__(self, *a):
        self.close()


def http_error(code, retry_after=None, body=None):
    h = email.message.Message()
    if retry_after is not None:
        h["Retry-After"] = str(retry_after)
    payload = json.dumps(body or {"error": {"code": "x", "message": "the key " + KEY + " was echoed"}}).encode()
    return urllib.error.HTTPError("https://evc-zip-code-mapping.replit.app/api/v1/zips/radius", code, "x", h, io.BytesIO(payload))


class Fake:
    """Answers from a script: each item is a dict reply, an int status or an exception."""
    def __init__(self, *script):
        self.script, self.requests = list(script), []
    def open(self, req, timeout=None):
        self.requests.append((req, timeout))
        item = self.script.pop(0)
        if isinstance(item, int):
            raise http_error(item)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, tuple):   # (status, retry_after)
            raise http_error(item[0], item[1])
        return Resp(item)


def run(fake, center="90012", radius=20, method="boundary", **kw):
    sleeps = []
    try:
        res = Z.lookup(center, radius, method, key=kw.pop("key", KEY), opener=fake, sleep=sleeps.append,
                       use_cache=kw.pop("use_cache", False), **kw)
        return res, None, sleeps
    except Z.ZipRadiusError as e:
        return None, e, sleeps

# ---- success, both methods, the request itself
f = Fake(reply(256))
res, err, _ = run(f)
check("boundary: 256 ZIPs come back in the contract shape", err is None and res["count"] == 256 and len(res["zips"]) == 256, err)
z0 = res["zips"][0]
check("each ZIP has the contract fields", set(z0) == {"zip", "distance_mi", "centroid_in_radius", "county", "state", "dma", "source", "zip_type"}, z0)
check("the matched address is kept for the screen", res["location"]["matched_address"] == "Los Angeles, CA 90012")
check("notices and data version are kept", res["notices"] and res["data_version"] == "2026-10-16")
req, timeout = f.requests[0]
u = urllib.parse.urlsplit(req.full_url)
q = dict(urllib.parse.parse_qsl(u.query))
check("only the documented keyed route is called", u.scheme == "https" and u.hostname == "evc-zip-code-mapping.replit.app"
      and u.path == "/api/v1/zips/radius", req.full_url)
check("the key goes in the X-API-Key header", req.get_header("X-api-key") == KEY, req.header_items())
check("the key is never in the URL", KEY not in req.full_url)
check("the query carries address, radius, method, includePointZips false and full format",
      q == {"address": "90012", "radius": "20", "method": "boundary", "includePointZips": "false", "format": "full"}, q)
check("a GET with a 30 second timeout", req.get_method() == "GET" and timeout == 30, (req.get_method(), timeout))
res, err, _ = run(Fake(reply(235, "centroid")), method="centroid")
check("centroid: 235 ZIPs", res["count"] == 235 and res["method_applied"] == "centroid", err)
check("centroid rows say their center is inside", all(z["centroid_in_radius"] for z in res["zips"]))
f = Fake(reply(3))
run(f, center=(34.0614, -118.2385), radius=5)
q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(f.requests[0][0].full_url).query))
check("a point is sent as lat and lng", q.get("lat") == "34.0614" and q.get("lng") == "-118.2385" and "address" not in q, q)
f = Fake(reply(3))
run(f, center="  200 N Spring St,\n Los Angeles  ", radius=0.1)
q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(f.requests[0][0].full_url).query))
check("an address is sent with its spaces tidied", q.get("address") == "200 N Spring St, Los Angeles" and q["radius"] == "0.1", q)
dup = reply(2); dup["zips"].append(dict(dup["zips"][0]))
res, err, _ = run(Fake(dup))
check("a repeated ZIP is kept once", res["count"] == 2, res and res["count"])

# ---- input checks (nothing is sent)
for center, radius, method, why in (("90012", 0.05, "boundary", "radius below 0.1"), ("90012", 100.5, "boundary", "radius above 100"),
                                    ("90012", "x", "boundary", "radius not a number"), ("90012", float("nan"), "boundary", "radius NaN"),
                                    ("90012", True, "boundary", "radius true"), ("90012", 5, "polygon", "unknown method"),
                                    ("LA", 5, "boundary", "address too short"), ("x" * 201, 5, "boundary", "address too long"),
                                    ((91, 0), 5, "boundary", "latitude out of range"), ((0,), 5, "boundary", "a point with one number"),
                                    (12345, 5, "boundary", "a bare number as the center"), ("1 Main St\x00", 5, "boundary", "a control character")):
    f = Fake()
    _, err, _ = run(f, center=center, radius=radius, method=method)
    check(f"refused before sending: {why}", err is not None and err.code == "invalid_input" and not f.requests, err and err.code)
check("radius 100 is allowed", run(Fake(reply(1)), radius=100)[1] is None)

# ---- no key
f = Fake()
_, err, _ = run(f, key="")
check("no key: not_configured and nothing sent", err.code == "not_configured" and not f.requests)
saved = os.environ.pop(Z.ENV_KEY, None)
f = Fake()
try:
    Z.lookup("90012", 20, opener=f, use_cache=False)
    check("no ZIP_API_KEY in the environment: not_configured", False)
except Z.ZipRadiusError as e:
    check("no ZIP_API_KEY in the environment: not_configured", e.code == "not_configured" and not f.requests)
os.environ[Z.ENV_KEY] = KEY
f = Fake(reply(1))
Z.lookup("90012", 20, opener=f, use_cache=False)
check("the key is read from ZIP_API_KEY", f.requests[0][0].get_header("X-api-key") == KEY)
del os.environ[Z.ENV_KEY]
if saved is not None:
    os.environ[Z.ENV_KEY] = saved
_, err, _ = run(Fake(), key="bad key")
check("a key with a space is refused before sending", err.code == "not_configured")
for base in ("http://evc-zip-code-mapping.replit.app", "https://x.example/path", "https://x.example?a=1"):
    f = Fake()
    _, err, _ = run(f, base_url=base)
    check(f"a base address that is not plain https is refused: {base}", err.code == "not_configured" and not f.requests)

# ---- errors by status
for status, code in ((400, "invalid_input"), (401, "unauthorized"), (403, "unauthorized"), (404, "not_found")):
    f = Fake(status, reply(1))
    _, err, sleeps = run(f)
    check(f"{status} is {code} and never retried", err.code == code and len(f.requests) == 1 and not sleeps, (err.code, len(f.requests)))
for status in (500, 503):
    f = Fake(status, status, reply(4))
    res, err, sleeps = run(f)
    check(f"{status} is retried with 1 then 2 seconds and then succeeds", res and res["count"] == 4 and sleeps == [1, 2], (err, sleeps))
    f = Fake(status, status, status, reply(4))
    _, err, sleeps = run(f)
    check(f"{status} three times: unavailable after 3 tries", err.code == "unavailable" and len(f.requests) == 3 and sleeps == [1, 2])
f = Fake((429, 7), reply(2))
res, err, sleeps = run(f)
check("429 waits the Retry-After seconds", res and sleeps == [7], sleeps)
f = Fake((429, 3600), (429, "soon"), reply(2))
res, err, sleeps = run(f)
check("a long Retry-After is capped at 30 and a bad one falls back to the backoff", sleeps == [30, 2], sleeps)
f = Fake(502, reply(1))
_, err, sleeps = run(f)
check("another status (502) is unavailable and not retried", err.code == "unavailable" and len(f.requests) == 1)
f = Fake(TimeoutError("timed out reading from 90012"), reply(1))
_, err, sleeps = run(f)
check("a timeout is unavailable, not retried, with the plain message", err.code == "unavailable" and len(f.requests) == 1
      and "90012" not in str(err), str(err))
f = Fake(urllib.error.URLError("no route"))
check("a dropped connection is unavailable", run(f)[1].code == "unavailable")

class RedirectOpener:
    requests = []
    def open(self, req, timeout=None):
        RedirectOpener.requests.append(req)
        Z._NoRedirect().redirect_request(req, None, 302, "Found", {}, "https://elsewhere.example/steal")
_, err, _ = run(RedirectOpener())
check("a redirect is refused, so the key is never sent elsewhere", err is not None and err.code == "unavailable")

# ---- review B569-1, N569-2, N569-3, N569-5, N569-6
import http.client
for exc in (http.client.IncompleteRead(b"x"), http.client.BadStatusLine("x"), http.client.LineTooLong("header")):
    _, err, _ = run(Fake(exc))
    check(f"review B569-1: {type(exc).__name__} on open is unavailable", err is not None and err.code == "unavailable")
class ReadBreaks:
    def open(self, req, timeout=None):
        class R(Resp):
            def read(self, *a):
                raise http.client.IncompleteRead(b"partial")
        return R(b"{}")
_, err, _ = run(ReadBreaks())
check("review B569-1: a broken read is unavailable", err is not None and err.code == "unavailable")
op = Z._opener()
kinds = [type(h) for h in op.handlers]
check("review N569-2: the real opener refuses redirects and has no stock redirect handler",
      Z._NoRedirect in kinds and urllib.request.HTTPRedirectHandler not in kinds, kinds)
for base in ("https://evil.example", "https://evc-zip-code-mapping.replit.app@evil.example",
             "https://user:pw@evc-zip-code-mapping.replit.app", "https://evc-zip-code-mapping.replit.app:8443",
             "https://evc-zip-code-mapping.replit.app#x"):
    f = Fake()
    _, err, _ = run(f, base_url=base)
    check(f"review N569-3: the key never goes to another address: {base}", err.code == "not_configured" and not f.requests)
check("review N569-3: the service's own address with a slash is fine",
      run(Fake(reply(1)), base_url="https://evc-zip-code-mapping.replit.app/")[1] is None)
t = [0.0]
f = Fake((429, 30), (429, 30), reply(1))
try:
    Z.lookup("90012", 20, key=KEY, opener=f, use_cache=False, clock=lambda: t[0],
             sleep=lambda s: t.__setitem__(0, t[0] + s))
    check("review N569-5: no retry starts after 60 seconds", False)
except Z.ZipRadiusError as e:
    check("review N569-5: no retry starts after 60 seconds", e.code == "unavailable" and len(f.requests) == 2 and t[0] == 30, (len(f.requests), t))
odd = reply(2); odd["zips"][0]["centroidInRadius"] = "false"; odd["zips"][1]["centroidInRadius"] = 1
res, _, _ = run(Fake(odd))
check("review N569-6: only a real true is true", [z["centroid_in_radius"] for z in res["zips"]] == [False, False])

# ---- unreadable replies
for body, why in ((b"<html>oops</html>", "not JSON"), ({"zips": []}, "no location"), ({"location": {"lat": 1, "lng": 2}, "zips": [{"zip": "123"}]}, "a bad ZIP"),
                  ({"location": {"lat": "x", "lng": 2}, "zips": []}, "a bad latitude"), (b"\xff\xfe", "not text"),
                  (b"[" * 100000, "nested too deeply")):
    class One:
        def open(self, req, timeout=None, body=body):
            return Resp(body)
    _, err, _ = run(One())
    check(f"an unreadable reply is unavailable: {why}", err is not None and err.code == "unavailable", err and err.code)
class Big:
    def open(self, req, timeout=None):
        return Resp(json.dumps(reply(1)).encode() + b" " * Z.MAX_BODY)   # valid JSON, only too large
check("a reply over 5 MB is refused", run(Big())[1].code == "unavailable")
class Status202:
    def open(self, req, timeout=None):
        return Resp(reply(1), status=202)
check("a reply that is not 200 is not trusted", run(Status202())[1] is not None)

# ---- the key never appears in any output
outputs = []
for script in ((400,), (401,), (404,), (500, 500, 500), (TimeoutError("t"),)):
    _, err, _ = run(Fake(*script))
    outputs.append(str(err) + repr(err.args))
res, _, _ = run(Fake(reply(5)))
outputs.append(json.dumps(res))
check("the key never appears in a result or an error message", all(KEY not in o for o in outputs), [o for o in outputs if KEY in o])
check("error messages are the plain ones", all(not o.startswith("HTTP") for o in outputs))

# ---- cache
Z.clear_cache()
now = [1000.0]
f = Fake(reply(10), reply(11), reply(12))
a = Z.lookup("90012", 20, key=KEY, opener=f, sleep=lambda s: None, clock=lambda: now[0])
b = Z.lookup(" 90012 ", 20.0, "Boundary", key=KEY, opener=f, sleep=lambda s: None, clock=lambda: now[0])
check("the same center, radius and method is answered from the cache", len(f.requests) == 1 and b["count"] == 10, len(f.requests))
b["zips"].clear()
c = Z.lookup("90012", 20, key=KEY, opener=f, clock=lambda: now[0])
check("a cached result is a copy", c["count"] == 10 and len(c["zips"]) == 10)
Z.lookup("90012", 20, "centroid", key=KEY, opener=f, clock=lambda: now[0])
check("another method is another lookup", len(f.requests) == 2)
now[0] += Z.CACHE_TTL + 1
d = Z.lookup("90012", 20, key=KEY, opener=f, clock=lambda: now[0])
check("after a day the cache is not used", len(f.requests) == 3 and d["count"] == 12)
Z.clear_cache()
f = Fake(404, reply(3))
for _ in range(2):
    try:
        Z.lookup("90012", 20, key=KEY, opener=f, clock=lambda: now[0])
    except Z.ZipRadiusError:
        pass
check("a failure is never cached", len(f.requests) == 2)
Z.clear_cache()
f = Fake(*[reply(1)] * (Z.CACHE_SIZE + 5))
for i in range(Z.CACHE_SIZE + 5):
    Z.lookup((10 + i * 0.01, 10), 5, key=KEY, opener=f, clock=lambda: now[0])
check("the cache holds at most 256 lookups", len(Z._CACHE) == Z.CACHE_SIZE, len(Z._CACHE))
Z.clear_cache()
f = Fake(reply(1), reply(1))
Z.lookup("90012", 20, key=KEY, opener=f, clock=lambda: now[0])
try:
    Z.lookup("90012", 20, key="", opener=f, clock=lambda: now[0])
    check("a cached answer still works when the key is gone (no request)", len(f.requests) == 1)
except Z.ZipRadiusError:
    check("a cached answer still works when the key is gone (no request)", False)
Z.clear_cache()

# ---- package rules
src = open(os.path.join(ROOT, "zipradius.py"), encoding="utf-8").read()
check("never the keyless internal route", '"/api/zips/radius"' not in src and "/api/zips/radius?" not in src)
import re
check("no key literal in the module", "X-API-Key" in src and not re.search(r"[\"'][A-Za-z0-9_\-]{24,}[\"']", src),
      re.findall(r"[\"'][A-Za-z0-9_\-]{24,}[\"']", src))

print(f"\n{'ALL GREEN' if not fails else str(len(fails)) + ' FAILED'}")
sys.exit(1 if fails else 0)
